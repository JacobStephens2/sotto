"""Account credentials, sign-in sessions, and password links."""

from dataclasses import dataclass
from datetime import date
from enum import Enum, auto
import json
from pathlib import Path
import re
import secrets
from threading import Lock
import time

from werkzeug.security import check_password_hash, generate_password_hash


_EMAIL_RE = re.compile(r"^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$")
_STARTING_GENERATION = 0
MIN_PASSWORD_LENGTH = 8
_RESET_LIFETIME = 3600
_INVITE_LIFETIME = 7 * 24 * 3600


@dataclass(frozen=True)
class SignInSession:
    email: str
    generation: int


class PasswordChangeError(Enum):
    INCORRECT_PASSWORD = auto()
    PASSWORD_TOO_SHORT = auto()


@dataclass(frozen=True)
class PasswordLink:
    email: str
    kind: str


class PasswordLinkOutcome(Enum):
    PASSWORD_TOO_SHORT = auto()
    ACCEPTED = auto()


@dataclass(frozen=True)
class PasswordLinkRedemption:
    link: PasswordLink
    outcome: PasswordLinkOutcome


@dataclass(frozen=True)
class AccountSummary:
    admin: bool


class AccountCreation(Enum):
    CREATED = auto()
    INVALID_EMAIL = auto()
    ALREADY_EXISTS = auto()
    UNAVAILABLE = auto()


class AccountDeletion(Enum):
    DELETED = auto()
    OWN_ACCOUNT = auto()
    MISSING = auto()


class Accounts:
    def __init__(self, state_dir: str | Path):
        root = Path(state_dir)
        self._users = root / "users.json"
        self._generations = root / "session_generations.json"
        self._links = root / "tokens.json"
        self._lock = Lock()

    def verify_credentials(self, email: str, password: str) -> bool:
        users = self._read_available(self._users) or {}
        return self._password_matches(users.get(email), password)

    def sign_in(self, email: str, password: str) -> SignInSession | None:
        users = self._read_available(self._users) or {}
        record = users.get(email)
        if not self._password_matches(record, password):
            return None
        generation = self._generation(record)
        if generation is None:
            return None
        return SignInSession(email, generation)

    def resolve_session(self, email: str | None, generation: int | None) -> str | None:
        if not email or type(generation) is not int:
            return None
        users = self._read_available(self._users)
        if users is None:
            return None
        if email in users:
            current = self._generation(users[email])
        else:
            # Deleting the record leaves sessions at the remembered generation current.
            remembered = self._read_available(self._generations)
            current = None if remembered is None else remembered.get(email, _STARTING_GENERATION)
        if type(current) is int and generation == current:
            return email
        return None

    def sign_out_all(self, email: str) -> None:
        with self._lock:
            users = self._read_available(self._users) or {}
            if email in users:
                self._advance_generation(users, email)

    def change_password(
        self, email: str | None, current: str, replacement: str
    ) -> SignInSession | PasswordChangeError:
        if email is None:
            return PasswordChangeError.INCORRECT_PASSWORD
        with self._lock:
            users = self._read_available(self._users) or {}
            if not self._password_matches(users.get(email), current):
                return PasswordChangeError.INCORRECT_PASSWORD
            if len(replacement) < MIN_PASSWORD_LENGTH:
                return PasswordChangeError.PASSWORD_TOO_SHORT
            generation = self._replace_password(users, email, replacement)
            return SignInSession(email, generation)

    def issue_reset_link(self, email: str) -> str | None:
        with self._lock:
            users = self._read_available(self._users) or {}
            if email not in users:
                return None
            return self._issue_link(email, "reset", _RESET_LIFETIME)

    def issue_invite_link(self, email: str) -> str:
        with self._lock:
            return self._issue_link(email, "invite", _INVITE_LIFETIME)

    def inspect_password_link(self, token: str) -> PasswordLink | None:
        links = self._read_available(self._links) or {}
        entry = links.get(token)
        if self._link_is_active(entry, time.time()):
            return PasswordLink(entry["email"], entry["kind"])
        return None

    def redeem_password_link(self, token: str, replacement: str) -> PasswordLinkRedemption | None:
        with self._lock:
            links = self._read_available(self._links) or {}
            entry = links.get(token)
            if not self._link_is_active(entry, time.time()):
                return None
            del links[token]
            self._write_records(self._links, links)
            # A link can expire during consumption. The password still requires an active link.
            if not self._link_is_active(entry, time.time()):
                return None
            link = PasswordLink(entry["email"], entry["kind"])
            if len(replacement) < MIN_PASSWORD_LENGTH:
                return PasswordLinkRedemption(link, PasswordLinkOutcome.PASSWORD_TOO_SHORT)
            users = self._read_available(self._users) or {}
            if link.email in users:
                self._replace_password(users, link.email, replacement)
            return PasswordLinkRedemption(link, PasswordLinkOutcome.ACCEPTED)

    def list_accounts(self) -> dict[str, AccountSummary]:
        users = self._read_available(self._users) or {}
        return {email: AccountSummary(bool(record.get("admin"))) for email, record in users.items()}

    def is_admin(self, email: str | None) -> bool:
        users = self._read_available(self._users) or {}
        return bool(users.get(email, {}).get("admin"))

    def create_account(self, email: str, *, admin: bool) -> AccountCreation:
        if not _EMAIL_RE.fullmatch(email):
            return AccountCreation.INVALID_EMAIL
        with self._lock:
            users = self._read_available(self._users)
            if users is None:
                return AccountCreation.UNAVAILABLE
            if email in users:
                return AccountCreation.ALREADY_EXISTS
            users[email] = {"pw": generate_password_hash(secrets.token_urlsafe(24)),
                            "admin": admin, "created": date.today().isoformat()}
            self._write_records(self._users, users, indent=2)
            # Clear stored links before the generation write. A failure there must
            # not leave this account settable by a link from before it existed.
            self._clear_password_links(email)
            self._remember_generation(email, _STARTING_GENERATION)
            return AccountCreation.CREATED

    def delete_account(self, email: str, *, actor: str) -> AccountDeletion:
        if email == actor:
            return AccountDeletion.OWN_ACCOUNT
        with self._lock:
            users = self._read_available(self._users) or {}
            if email not in users:
                return AccountDeletion.MISSING
            del users[email]
            self._write_records(self._users, users, indent=2)
            return AccountDeletion.DELETED

    def last_voice(self, email: str) -> str | None:
        users = self._read_available(self._users) or {}
        return users.get(email, {}).get("last_voice")

    def remember_voice(self, email: str, voice: str) -> None:
        with self._lock:
            users = self._read_available(self._users) or {}
            record = users.get(email)
            if record is not None and record.get("last_voice") != voice:
                record["last_voice"] = voice
                self._write_records(self._users, users, indent=2)

    @staticmethod
    def _password_matches(record, password: str) -> bool:
        password_hash = record.get("pw") if isinstance(record, dict) else None
        return bool(password_hash and check_password_hash(password_hash, password))

    @staticmethod
    def _generation(record) -> int | None:
        if not isinstance(record, dict):
            return None
        generation = record.get("session_generation", _STARTING_GENERATION)
        return generation if type(generation) is int else None

    def _replace_password(self, users: dict, email: str, replacement: str) -> int:
        # Clear stored links before the password write. A failure there must
        # not leave this account settable by a link for the replaced password.
        self._clear_password_links(email)
        users[email]["pw"] = generate_password_hash(replacement)
        return self._advance_generation(users, email)

    def _advance_generation(self, users: dict, email: str) -> int:
        record = users[email]
        generation = self._generation(record) + 1
        record["session_generation"] = generation
        # Preserve the deployed write order for credential changes and logout.
        self._remember_generation(email, generation)
        self._write_records(self._users, users, indent=2)
        return generation

    def _remember_generation(self, email: str, generation: int) -> None:
        remembered = self._read_records(self._generations) or {}
        remembered[email] = generation
        self._write_records(self._generations, remembered)

    @staticmethod
    def _link_is_active(entry, now: float) -> bool:
        return bool(entry and entry.get("exp", 0) > now)

    def _clear_password_links(self, email: str) -> None:
        links = self._read_available(self._links) or {}
        remaining = {
            token: entry
            for token, entry in links.items()
            if entry.get("email") != email
        }
        if len(remaining) != len(links):
            self._write_records(self._links, remaining)

    def _issue_link(self, email: str, kind: str, lifetime: int) -> str:
        token = secrets.token_urlsafe(32)
        now = time.time()
        links = self._read_available(self._links) or {}
        links = {key: entry for key, entry in links.items() if self._link_is_active(entry, now)}
        links[token] = {"email": email, "kind": kind, "exp": now + lifetime}
        self._write_records(self._links, links)
        return token

    @staticmethod
    def _read_records(path: Path) -> dict | None:
        """Return empty state for a missing file and propagate read or parse failures."""
        try:
            with path.open() as stream:
                records = json.load(stream)
        except FileNotFoundError:
            return {}
        return records if isinstance(records, dict) else None

    @classmethod
    def _read_available(cls, path: Path) -> dict | None:
        try:
            return cls._read_records(path)
        except (OSError, ValueError, RecursionError):
            return None

    @staticmethod
    def _write_records(path: Path, records: dict, *, indent: int | None = None) -> None:
        staged = path.with_suffix(path.suffix + ".tmp")
        with staged.open("w") as stream:
            json.dump(records, stream, indent=indent)
        staged.replace(path)
