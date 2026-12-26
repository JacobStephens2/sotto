"""Sign-in sessions stay signed in only while they carry the account's generation."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import tempfile
from threading import Barrier
import time
import unittest
from unittest.mock import patch

from werkzeug.security import generate_password_hash

import app as sotto
from accounts import Accounts
from library_shares import LibraryShares


class SessionGenerationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = self.tmp.name
        self.users_path = Path(root) / "users.json"
        self.links_path = Path(root) / "tokens.json"
        self._old = {}
        for name, value in {
            "accounts": Accounts(root),
            "API_TOKENS_PATH": os.path.join(root, "api_tokens.json"),
            "LOG_PATH": os.path.join(root, "lector.log"),
            "LIBRARY_DIR": os.path.join(root, "library"),
            "library_shares": LibraryShares(os.path.join(root, "shares.json"), os.path.join(root, "library")),
        }.items():
            self._old[name] = getattr(sotto, name)
            setattr(sotto, name, value)
        os.makedirs(sotto.LIBRARY_DIR, exist_ok=True)
        sotto._api_rate.clear()
        self.addCleanup(self._restore)
        self.addCleanup(self.tmp.cleanup)

    def _restore(self):
        for name, value in self._old.items():
            setattr(sotto, name, value)

    def write_user(self, email, password, **extra):
        users = json.loads(self.users_path.read_text()) if self.users_path.exists() else {}
        record = {"pw": generate_password_hash(password)}
        record.update(extra)
        users[email] = record
        self.users_path.write_text(json.dumps(users))

    def write_password_link(self, kind, email):
        token = f"{kind}-fixture"
        self.links_path.write_text(json.dumps({token: {"email": email, "kind": kind, "exp": time.time() + 3600}}))
        return "/reset/" + token

    def client(self):
        return sotto.app.test_client()

    def csrf_of(self, client):
        with client.session_transaction() as sess:
            token = sess.get("csrf")
        if token:
            return token
        client.get("/login")
        with client.session_transaction() as sess:
            return sess["csrf"]

    def sign_in(self, client, email, password):
        token = self.csrf_of(client)
        return client.post(
            "/login",
            data={"username": email, "password": password, "_csrf": token},
            follow_redirects=False,
        )

    def log_out(self, client):
        return client.post(
            "/logout",
            data={"_csrf": self.csrf_of(client)},
            follow_redirects=False,
        )

    def account(self, client):
        return client.get("/account", follow_redirects=False)

    def test_sign_in_is_accepted_only_while_the_session_carries_the_account_generation(self):
        self.write_user("ada@example.com", "correct-horse", session_generation=2)
        client = self.client()
        self.sign_in(client, "ada@example.com", "correct-horse")
        with client.session_transaction() as sess:
            self.assertEqual(sess.get("session_generation"), 2)
        self.assertEqual(self.account(client).status_code, 200)
        with client.session_transaction() as sess:
            sess["session_generation"] = 1
        rejected = self.account(client)
        self.assertEqual(rejected.status_code, 302)
        self.assertTrue(rejected.headers["Location"].startswith("/login"))

    def test_an_account_with_no_generation_yet_is_at_the_starting_generation(self):
        self.write_user("ada@example.com", "correct-horse")
        client = self.client()
        self.sign_in(client, "ada@example.com", "correct-horse")
        with client.session_transaction() as sess:
            self.assertEqual(sess.get("session_generation"), 0)
        carried = self.client()
        with carried.session_transaction() as sess:
            sess["user"] = "ada@example.com"
            sess["session_generation"] = 0
        self.assertEqual(self.account(carried).status_code, 200)
        bare = self.client()
        with bare.session_transaction() as sess:
            sess["user"] = "ada@example.com"
        rejected = self.account(bare)
        self.assertEqual(rejected.status_code, 302)
        self.assertTrue(rejected.headers["Location"].startswith("/login"))

    def test_a_cross_site_get_logout_does_not_sign_out_other_sessions(self):
        # SameSite=Lax still attaches the session cookie to a top-level
        # cross-site GET. That request must not advance the account generation.
        self.write_user("ada@example.com", "correct-horse")
        ada = self.client()
        other = self.client()
        self.sign_in(ada, "ada@example.com", "correct-horse")
        self.sign_in(other, "ada@example.com", "correct-horse")
        crossed = ada.get(
            "/logout",
            headers={
                "Sec-Fetch-Site": "cross-site",
                "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Dest": "document",
            },
            follow_redirects=False,
        )
        self.assertEqual(crossed.status_code, 302)
        self.assertEqual(self.account(other).status_code, 200)
        with other.session_transaction() as sess:
            self.assertEqual(sess["session_generation"], 0)

    def test_log_out_signs_out_every_session_for_that_account(self):
        self.write_user("ada@example.com", "correct-horse")
        self.write_user("bea@example.com", "correct-horse")
        ada = self.client()
        other = self.client()
        bea = self.client()
        self.sign_in(ada, "ada@example.com", "correct-horse")
        self.sign_in(other, "ada@example.com", "correct-horse")
        self.sign_in(bea, "bea@example.com", "correct-horse")
        home = ada.get("/", follow_redirects=False)
        self.assertEqual(home.status_code, 200)
        self.assertIn(b'method=post action="/logout"', home.data)
        self.assertIn(self.csrf_of(ada).encode(), home.data)
        self.assertNotIn(b'href="/logout"', home.data)
        self.assertEqual(self.log_out(ada).status_code, 302)
        self.assertEqual(self.account(ada).status_code, 302)
        self.assertEqual(self.account(other).status_code, 302)
        self.assertEqual(self.account(bea).status_code, 200)
        self.sign_in(ada, "ada@example.com", "correct-horse")
        self.assertEqual(self.account(ada).status_code, 200)
        self.assertEqual(self.account(other).status_code, 302)

    def change_password(self, client, current, new):
        return client.post(
            "/account",
            data={"current": current, "new": new, "_csrf": self.csrf_of(client)},
            follow_redirects=False,
        )

    def test_password_change_keeps_this_browser_and_signs_out_the_others(self):
        self.write_user("ada@example.com", "correct-horse")
        self.write_user("bea@example.com", "correct-horse")
        here = self.client()
        there = self.client()
        bea = self.client()
        self.sign_in(here, "ada@example.com", "correct-horse")
        self.sign_in(there, "ada@example.com", "correct-horse")
        self.sign_in(bea, "bea@example.com", "correct-horse")
        changed = self.change_password(here, "correct-horse", "new-password-1")
        self.assertEqual(changed.status_code, 200)
        self.assertIn(b"Password changed.", changed.data)
        self.assertIn(b"log out", changed.data)
        self.assertEqual(self.account(here).status_code, 200)
        self.assertEqual(self.account(there).status_code, 302)
        self.assertEqual(self.account(bea).status_code, 200)
        again = self.client()
        self.sign_in(again, "ada@example.com", "new-password-1")
        self.assertEqual(self.account(again).status_code, 200)
        stale = self.client()
        self.sign_in(stale, "ada@example.com", "correct-horse")
        self.assertEqual(self.account(stale).status_code, 302)

    def test_rejected_password_change_does_not_sign_anyone_out(self):
        self.write_user("ada@example.com", "correct-horse")
        here = self.client()
        there = self.client()
        self.sign_in(here, "ada@example.com", "correct-horse")
        self.sign_in(there, "ada@example.com", "correct-horse")
        wrong = self.change_password(here, "wrong-password", "short")
        self.assertEqual(wrong.status_code, 200)
        self.assertIn(b"Current password is incorrect.", wrong.data)
        short = self.change_password(here, "correct-horse", "short")
        self.assertEqual(short.status_code, 200)
        self.assertIn(b"New password must be at least 8 characters.", short.data)
        self.assertEqual(self.account(here).status_code, 200)
        self.assertEqual(self.account(there).status_code, 200)

    def test_only_one_concurrent_change_can_replace_the_current_password(self):
        email = "ada@example.com"
        self.write_user(email, "correct-horse")
        attempts = [(self.client(), "new-password-1"), (self.client(), "new-password-2")]
        for browser, _ in attempts:
            self.sign_in(browser, email, "correct-horse")
        start = Barrier(len(attempts))

        def submit(attempt):
            browser, password = attempt
            start.wait(timeout=5)
            return self.change_password(browser, "correct-horse", password)

        with ThreadPoolExecutor(max_workers=len(attempts)) as pool:
            responses = list(pool.map(submit, attempts))

        accepted = [b"Password changed." in response.data for response in responses]
        self.assertEqual(sum(accepted), 1)
        for (browser, password), won in zip(attempts, accepted):
            expected_status = 200 if won else 302
            self.assertEqual(self.account(browser).status_code, expected_status)
            fresh = self.client()
            self.sign_in(fresh, email, password)
            self.assertEqual(self.account(fresh).status_code, expected_status)
        fresh = self.client()
        self.sign_in(fresh, email, "correct-horse")
        self.assertEqual(self.account(fresh).status_code, 302)

    def redeem_password_link(self, client, path, new):
        return client.post(
            path,
            data={"new": new, "_csrf": self.csrf_of(client)},
            follow_redirects=False,
        )

    def test_saving_a_password_from_a_reset_link_signs_out_existing_sessions(self):
        self.write_user("ada@example.com", "correct-horse")
        self.write_user("bea@example.com", "correct-horse")
        ada = self.client()
        bea = self.client()
        self.sign_in(ada, "ada@example.com", "correct-horse")
        self.sign_in(bea, "bea@example.com", "correct-horse")
        link = self.write_password_link("reset", "ada@example.com")
        saved = self.redeem_password_link(self.client(), link, "new-password-1")
        self.assertEqual(saved.status_code, 200)
        self.assertIn(b"Your password is set.", saved.data)
        self.assertNotIn(b"log out", saved.data)
        self.assertEqual(self.account(ada).status_code, 302)
        self.assertEqual(self.account(bea).status_code, 200)
        again = self.client()
        self.sign_in(again, "ada@example.com", "new-password-1")
        self.assertEqual(self.account(again).status_code, 200)
        stale = self.client()
        self.sign_in(stale, "ada@example.com", "correct-horse")
        self.assertEqual(self.account(stale).status_code, 302)

    def test_a_rejected_reset_does_not_sign_out_existing_sessions(self):
        self.write_user("ada@example.com", "correct-horse")
        ada = self.client()
        self.sign_in(ada, "ada@example.com", "correct-horse")
        link = self.write_password_link("reset", "ada@example.com")
        visitor = self.client()
        self.assertIn(b"Choose a new password", visitor.get(link).data)
        saved = self.redeem_password_link(visitor, link, "short")
        self.assertEqual(saved.status_code, 200)
        self.assertIn(b"Password must be at least 8 characters.", saved.data)
        self.assertIn(b"This link is invalid or has expired.", visitor.get(link).data)
        reused = self.redeem_password_link(visitor, link, "new-password-1")
        self.assertIn(b"This link is invalid or has expired.", reused.data)
        self.assertEqual(self.account(ada).status_code, 200)
        fresh = self.client()
        self.sign_in(fresh, "ada@example.com", "correct-horse")
        self.assertEqual(self.account(fresh).status_code, 200)

    def test_saving_a_password_from_an_invite_link_signs_out_existing_sessions(self):
        self.write_user("ada@example.com", "correct-horse")
        ada = self.client()
        self.sign_in(ada, "ada@example.com", "correct-horse")
        link = self.write_password_link("invite", "ada@example.com")
        saved = self.redeem_password_link(self.client(), link, "new-password-1")
        self.assertEqual(saved.status_code, 200)
        self.assertIn(b"Your password is set.", saved.data)
        self.assertEqual(self.account(ada).status_code, 302)
        again = self.client()
        self.sign_in(again, "ada@example.com", "new-password-1")
        self.assertEqual(self.account(again).status_code, 200)

    def test_requesting_a_reset_does_not_sign_out(self):
        self.write_user("ada@example.com", "correct-horse")
        ada = self.client()
        self.sign_in(ada, "ada@example.com", "correct-horse")
        sent = ada.post(
            "/forgot",
            data={"email": "ada@example.com", "_csrf": self.csrf_of(ada)},
            follow_redirects=False,
        )
        self.assertEqual(sent.status_code, 200)
        self.assertEqual(self.account(ada).status_code, 200)
        unknown = ada.post(
            "/forgot",
            data={"email": "unknown@example.com", "_csrf": self.csrf_of(ada)},
            follow_redirects=False,
        )
        self.assertEqual(unknown.status_code, 200)
        self.assertEqual(sent.data.replace(b"ada@example.com</b>", b"unknown@example.com</b>"), unknown.data)

    def test_issued_reset_and_invite_links_expire_at_their_respective_deadlines(self):
        admin_email = "admin@example.com"
        self.write_user(admin_email, "admin-password-1", admin=True)
        admin = self.client()
        self.sign_in(admin, admin_email, "admin-password-1")
        issued_at = int(time.time())
        with patch("time.time", return_value=issued_at), patch.object(sotto, "send_email") as send:
            admin.post("/forgot", data={"email": admin_email, "_csrf": self.csrf_of(admin)})
            reset = re.search(r"/reset/[\w-]+", send.call_args.args[2]).group()
            admin.post("/admin/add", data={"username": "ada@example.com", "_csrf": self.csrf_of(admin)})
            invite = re.search(r"/reset/[\w-]+", send.call_args.args[2]).group()

        for path, lifetime, title in ((reset, 3600, b"Choose a new password"),
                                      (invite, 7 * 24 * 3600, b"Set your password")):
            with self.subTest(path=path):
                visitor = self.client()
                with patch("time.time", return_value=issued_at + lifetime - 1):
                    self.assertIn(title, visitor.get(path).data)
                with patch("time.time", return_value=issued_at + lifetime):
                    self.assertIn(b"This link is invalid or has expired.", visitor.get(path).data)
                    expired = self.redeem_password_link(visitor, path, "new-password-1")
                    self.assertIn(b"This link is invalid or has expired.", expired.data)

    def test_redeeming_a_link_for_a_deleted_account_does_not_recreate_it(self):
        email = "ada@example.com"
        self.write_user(email, "correct-horse")
        self.write_user("admin@example.com", "admin-password-1", admin=True)
        link = self.write_password_link("reset", email)
        admin = self.client()
        self.sign_in(admin, "admin@example.com", "admin-password-1")
        deleted = admin.post("/admin/delete", data={"username": email, "_csrf": self.csrf_of(admin)})
        self.assertIn(b"Deleted account", deleted.data)

        browser = self.client()
        self.assertIn(b"Choose a new password", browser.get(link).data)
        self.assertIn(b"Your password is set.", self.redeem_password_link(browser, link, "new-password-1").data)
        self.assertIn(b"This link is invalid or has expired.", browser.get(link).data)
        self.sign_in(browser, email, "new-password-1")
        self.assertEqual(self.account(browser).status_code, 302)

    def test_creating_an_account_clears_password_links_already_stored_for_that_email(self):
        self.write_user("admin@example.com", "admin-password-1", admin=True)
        expires = time.time() + 3600
        self.links_path.write_text(json.dumps({
            "reset-ada": {"email": "ada@example.com", "kind": "reset", "exp": expires},
            "invite-ada": {"email": "ada@example.com", "kind": "invite", "exp": expires},
            "reset-bea": {"email": "bea@example.com", "kind": "reset", "exp": expires},
        }))
        admin = self.client()
        self.sign_in(admin, "admin@example.com", "admin-password-1")
        with patch.object(sotto, "send_email") as send:
            created = admin.post(
                "/admin/add",
                data={"username": "ada@example.com", "_csrf": self.csrf_of(admin)},
                follow_redirects=False,
            )
        self.assertIn(b"Created ada@example.com", created.data)
        invite = re.search(r"/reset/[\w-]+", send.call_args.args[2]).group()

        visitor = self.client()
        for token in ("reset-ada", "invite-ada"):
            self.assertIn(b"This link is invalid or has expired.", visitor.get("/reset/" + token).data)
            redeemed = self.redeem_password_link(visitor, "/reset/" + token, "taken-password-1")
            self.assertIn(b"This link is invalid or has expired.", redeemed.data)
        self.sign_in(visitor, "ada@example.com", "taken-password-1")
        self.assertEqual(self.account(visitor).status_code, 302)
        self.assertIn(b"Choose a new password", visitor.get("/reset/reset-bea").data)

        saved = self.redeem_password_link(visitor, invite, "chosen-password-1")
        self.assertIn(b"Your password is set.", saved.data)
        self.sign_in(visitor, "ada@example.com", "chosen-password-1")
        self.assertEqual(self.account(visitor).status_code, 200)

    def test_creating_an_account_clears_password_links_when_generation_persistence_fails(self):
        email = "ada@example.com"
        self.write_user("admin@example.com", "admin-password-1", admin=True)
        self.links_path.write_text(json.dumps({
            "reset-ada": {"email": email, "kind": "reset", "exp": time.time() + 3600},
        }))
        admin = self.client()
        self.sign_in(admin, "admin@example.com", "admin-password-1")
        (Path(self.tmp.name) / "session_generations.json").write_text("{")
        previous = sotto.app.config["PROPAGATE_EXCEPTIONS"]
        sotto.app.config["PROPAGATE_EXCEPTIONS"] = False
        try:
            for _ in range(2):
                try:
                    admin.post(
                        "/admin/add",
                        data={"username": email, "_csrf": self.csrf_of(admin)},
                        follow_redirects=False,
                    )
                except Exception:
                    pass
        finally:
            sotto.app.config["PROPAGATE_EXCEPTIONS"] = previous
        self.assertIn(email.encode(), admin.get("/admin").data)
        visitor = self.client()
        redeemed = self.redeem_password_link(visitor, "/reset/reset-ada", "taken-password-1")
        self.assertIn(b"This link is invalid or has expired.", redeemed.data)
        self.sign_in(visitor, email, "taken-password-1")
        self.assertEqual(self.account(visitor).status_code, 302)

    def test_changing_a_password_retires_outstanding_password_links_for_that_account(self):
        self.write_user("ada@example.com", "correct-horse")
        self.write_user("bea@example.com", "correct-horse")
        expires = time.time() + 3600
        self.links_path.write_text(json.dumps({
            "reset-ada": {"email": "ada@example.com", "kind": "reset", "exp": expires},
            "invite-ada": {"email": "ada@example.com", "kind": "invite", "exp": expires},
            "reset-bea": {"email": "bea@example.com", "kind": "reset", "exp": expires},
        }))
        ada = self.client()
        self.sign_in(ada, "ada@example.com", "correct-horse")
        changed = self.change_password(ada, "correct-horse", "new-password-1")
        self.assertIn(b"Password changed.", changed.data)

        visitor = self.client()
        for token in ("reset-ada", "invite-ada"):
            self.assertIn(b"This link is invalid or has expired.", visitor.get("/reset/" + token).data)
            redeemed = self.redeem_password_link(visitor, "/reset/" + token, "taken-password-1")
            self.assertIn(b"This link is invalid or has expired.", redeemed.data)
        self.sign_in(visitor, "ada@example.com", "taken-password-1")
        self.assertEqual(self.account(visitor).status_code, 302)
        self.assertIn(b"Choose a new password", visitor.get("/reset/reset-bea").data)
        self.sign_in(visitor, "ada@example.com", "new-password-1")
        self.assertEqual(self.account(visitor).status_code, 200)

    def test_redeeming_a_password_link_retires_other_outstanding_links_for_that_account(self):
        self.write_user("ada@example.com", "correct-horse")
        self.write_user("bea@example.com", "correct-horse")
        expires = time.time() + 3600
        self.links_path.write_text(json.dumps({
            "reset-ada": {"email": "ada@example.com", "kind": "reset", "exp": expires},
            "invite-ada": {"email": "ada@example.com", "kind": "invite", "exp": expires},
            "reset-bea": {"email": "bea@example.com", "kind": "reset", "exp": expires},
        }))
        visitor = self.client()
        saved = self.redeem_password_link(visitor, "/reset/reset-ada", "new-password-1")
        self.assertIn(b"Your password is set.", saved.data)
        self.assertIn(b"This link is invalid or has expired.", visitor.get("/reset/invite-ada").data)
        redeemed = self.redeem_password_link(visitor, "/reset/invite-ada", "taken-password-1")
        self.assertIn(b"This link is invalid or has expired.", redeemed.data)
        self.sign_in(visitor, "ada@example.com", "taken-password-1")
        self.assertEqual(self.account(visitor).status_code, 302)
        self.assertIn(b"Choose a new password", visitor.get("/reset/reset-bea").data)
        self.sign_in(visitor, "ada@example.com", "new-password-1")
        self.assertEqual(self.account(visitor).status_code, 200)

    def test_replacing_a_password_clears_password_links_when_generation_persistence_fails(self):
        email = "ada@example.com"
        self.write_user(email, "correct-horse")
        self.links_path.write_text(json.dumps({
            "reset-ada": {"email": email, "kind": "reset", "exp": time.time() + 3600},
        }))
        ada = self.client()
        self.sign_in(ada, email, "correct-horse")
        (Path(self.tmp.name) / "session_generations.json").write_text("{")
        previous = sotto.app.config["PROPAGATE_EXCEPTIONS"]
        sotto.app.config["PROPAGATE_EXCEPTIONS"] = False
        try:
            try:
                self.change_password(ada, "correct-horse", "new-password-1")
            except Exception:
                pass
        finally:
            sotto.app.config["PROPAGATE_EXCEPTIONS"] = previous
        visitor = self.client()
        redeemed = self.redeem_password_link(visitor, "/reset/reset-ada", "taken-password-1")
        self.assertIn(b"This link is invalid or has expired.", redeemed.data)
        self.sign_in(visitor, email, "taken-password-1")
        self.assertEqual(self.account(visitor).status_code, 302)
        self.sign_in(visitor, email, "correct-horse")
        self.assertEqual(self.account(visitor).status_code, 200)
        fresh = self.client()
        self.sign_in(fresh, email, "new-password-1")
        self.assertEqual(self.account(fresh).status_code, 302)

    def test_a_rejected_password_change_does_not_retire_password_links(self):
        self.write_user("ada@example.com", "correct-horse")
        expires = time.time() + 3600
        self.links_path.write_text(json.dumps({
            "reset-ada": {"email": "ada@example.com", "kind": "reset", "exp": expires},
        }))
        ada = self.client()
        self.sign_in(ada, "ada@example.com", "correct-horse")
        wrong = self.change_password(ada, "wrong-password", "new-password-1")
        self.assertIn(b"Current password is incorrect.", wrong.data)
        short = self.change_password(ada, "correct-horse", "short")
        self.assertIn(b"New password must be at least 8 characters.", short.data)
        self.assertIn(b"Choose a new password", ada.get("/reset/reset-ada").data)

    def test_a_too_short_reset_does_not_retire_other_password_links(self):
        self.write_user("ada@example.com", "correct-horse")
        expires = time.time() + 3600
        self.links_path.write_text(json.dumps({
            "reset-ada": {"email": "ada@example.com", "kind": "reset", "exp": expires},
            "invite-ada": {"email": "ada@example.com", "kind": "invite", "exp": expires},
        }))
        visitor = self.client()
        saved = self.redeem_password_link(visitor, "/reset/reset-ada", "short")
        self.assertIn(b"Password must be at least 8 characters.", saved.data)
        self.assertIn(b"Set your password", visitor.get("/reset/invite-ada").data)

    def test_signing_out_does_not_retire_password_links(self):
        self.write_user("ada@example.com", "correct-horse")
        expires = time.time() + 3600
        self.links_path.write_text(json.dumps({
            "reset-ada": {"email": "ada@example.com", "kind": "reset", "exp": expires},
        }))
        ada = self.client()
        self.sign_in(ada, "ada@example.com", "correct-horse")
        self.assertEqual(self.log_out(ada).status_code, 302)
        self.assertIn(b"Choose a new password", self.client().get("/reset/reset-ada").data)

    def test_redeeming_a_password_link_for_an_email_with_no_account_is_accepted(self):
        email = "ghost@example.com"
        self.write_user("admin@example.com", "admin-password-1", admin=True)
        link = self.write_password_link("reset", email)
        visitor = self.client()
        self.assertIn(b"Choose a new password", visitor.get(link).data)
        saved = self.redeem_password_link(visitor, link, "new-password-1")
        self.assertIn(b"Your password is set.", saved.data)
        self.assertIn(b"This link is invalid or has expired.", visitor.get(link).data)
        self.sign_in(visitor, email, "new-password-1")
        self.assertEqual(self.account(visitor).status_code, 302)
        admin = self.client()
        self.sign_in(admin, "admin@example.com", "admin-password-1")
        self.assertNotIn(email.encode(), admin.get("/admin").data)

    def test_a_reset_from_the_signed_in_browser_does_not_keep_it_signed_in(self):
        self.write_user("ada@example.com", "correct-horse")
        ada = self.client()
        self.sign_in(ada, "ada@example.com", "correct-horse")
        link = self.write_password_link("reset", "ada@example.com")
        saved = self.redeem_password_link(ada, link, "new-password-1")
        self.assertEqual(saved.status_code, 200)
        self.assertIn(b"Your password is set.", saved.data)
        self.assertNotIn(b"log out", saved.data)
        self.assertEqual(self.account(ada).status_code, 302)

    def api_token(self, email, password):
        created = self.client().post(
            "/api/v1/token",
            json={"email": email, "password": password, "label": "phone"},
        )
        self.assertEqual(created.status_code, 201)
        return created.get_json()["token"]

    def api_me(self, token):
        return self.client().get(
            "/api/v1/me",
            headers={"Authorization": "Bearer " + token},
        )

    def test_log_out_and_password_change_leave_api_tokens_valid(self):
        self.write_user("ada@example.com", "correct-horse")
        token = self.api_token("ada@example.com", "correct-horse")
        self.assertEqual(self.api_me(token).status_code, 200)
        web = self.client()
        self.sign_in(web, "ada@example.com", "correct-horse")
        self.assertEqual(self.log_out(web).status_code, 302)
        self.assertEqual(self.api_me(token).status_code, 200)
        self.sign_in(web, "ada@example.com", "correct-horse")
        changed = self.change_password(web, "correct-horse", "new-password-1")
        self.assertIn(b"Password changed.", changed.data)
        self.assertEqual(self.api_me(token).status_code, 200)
        self.assertEqual(self.api_me(token).get_json()["email"], "ada@example.com")

    def test_deleting_an_account_does_not_change_its_session_or_api_token(self):
        self.write_user("ada@example.com", "correct-horse")
        self.write_user("admin@example.com", "admin-password-1", admin=True)
        ada = self.client()
        self.sign_in(ada, "ada@example.com", "correct-horse")
        token = self.api_token("ada@example.com", "correct-horse")
        admin = self.client()
        self.sign_in(admin, "admin@example.com", "admin-password-1")
        deleted = admin.post(
            "/admin/delete",
            data={"username": "ada@example.com", "_csrf": self.csrf_of(admin)},
            follow_redirects=False,
        )
        self.assertEqual(deleted.status_code, 200)
        self.assertIn(b"Deleted account", deleted.data)
        home = ada.get("/", follow_redirects=False)
        self.assertEqual(home.status_code, 200)
        self.assertIn(b"log out", home.data)
        self.assertEqual(self.api_me(token).status_code, 200)
        self.assertEqual(admin.get("/admin", follow_redirects=False).status_code, 200)

    def test_deleting_an_account_must_not_revive_a_session_logout_already_rejected(self):
        self.write_user("ada@example.com", "correct-horse")
        self.write_user("admin@example.com", "admin-password-1", admin=True)
        ada = self.client()
        stale = self.client()
        self.sign_in(ada, "ada@example.com", "correct-horse")
        self.sign_in(stale, "ada@example.com", "correct-horse")
        self.assertEqual(self.log_out(ada).status_code, 302)
        rejected = stale.get("/", follow_redirects=False)
        self.assertEqual(rejected.status_code, 302)
        self.assertTrue(rejected.headers["Location"].startswith("/login"))
        admin = self.client()
        self.sign_in(admin, "admin@example.com", "admin-password-1")
        deleted = admin.post(
            "/admin/delete",
            data={"username": "ada@example.com", "_csrf": self.csrf_of(admin)},
            follow_redirects=False,
        )
        self.assertEqual(deleted.status_code, 200)
        revived = stale.get("/", follow_redirects=False)
        self.assertNotEqual(revived.status_code, 200)
        self.assertNotIn(b"log out", revived.data)

    def test_unreadable_users_file_rejects_a_session_with_a_matching_remembered_generation(self):
        self.write_user("ada@example.com", "correct-horse", session_generation=4)
        remembered = self.users_path.with_name("session_generations.json")
        remembered.write_text(json.dumps({"ada@example.com": 4}))
        client = self.client()
        self.sign_in(client, "ada@example.com", "correct-horse")
        self.assertEqual(self.account(client).status_code, 200)
        self.users_path.write_text("{not-json")
        rejected = self.account(client)
        self.assertEqual(rejected.status_code, 302)
        self.users_path.unlink()
        self.assertEqual(self.account(client).status_code, 200)

    def test_recreating_an_account_returns_it_to_the_starting_generation(self):
        self.write_user("ada@example.com", "correct-horse")
        self.write_user("admin@example.com", "admin-password-1", admin=True)
        first = self.client()
        starting = self.client()
        self.sign_in(first, "ada@example.com", "correct-horse")
        self.sign_in(starting, "ada@example.com", "correct-horse")
        self.assertEqual(self.log_out(first).status_code, 302)
        admin = self.client()
        self.sign_in(admin, "admin@example.com", "admin-password-1")
        deleted = admin.post(
            "/admin/delete",
            data={"username": "ada@example.com", "_csrf": self.csrf_of(admin)},
            follow_redirects=False,
        )
        self.assertIn(b"Deleted account", deleted.data)
        self.assertEqual(self.account(starting).status_code, 302)
        created = admin.post(
            "/admin/add",
            data={"username": "ada@example.com", "_csrf": self.csrf_of(admin)},
            follow_redirects=False,
        )
        self.assertIn(b"Created ada@example.com", created.data)
        self.assertEqual(self.account(starting).status_code, 200)
        admin.post(
            "/admin/delete",
            data={"username": "ada@example.com", "_csrf": self.csrf_of(admin)},
            follow_redirects=False,
        )
        home = starting.get("/", follow_redirects=False)
        self.assertEqual(home.status_code, 200)
        self.assertIn(b"log out", home.data)


if __name__ == "__main__":
    unittest.main()
