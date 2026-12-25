from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import json
from pathlib import Path
import tempfile
from threading import Event
import unittest
from unittest.mock import patch

from library_shares import LibraryShares
from library_store import Library


OWNER = "reader@example.com"
OTHER = "other@example.com"
NAME = "chapter.mp3"


class LibrarySharesTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.registry = self.root / "shares.json"
        self.library_root = self.root / "library"
        self.library = Library(self.library_root, OWNER)
        self.shares = LibraryShares(self.registry, self.library_root)

    def upload(self, *, audio=b"original audio", source=None, title="Original title"):
        self.library.upload(NAME, BytesIO(audio), source=BytesIO(source) if source is not None else None,
                            metadata={"title": title})

    def test_persisted_link_keeps_token_through_regrant_rename_and_replacement(self):
        self.upload(source=b"original source")
        self.registry.write_text(json.dumps({"legacy-token": {
            "owner": OWNER, "name": NAME, "created": "2026-06-10T14:27:05",
        }}))
        link = self.shares.links_for(OWNER)[NAME]
        self.assertEqual(link.token, "legacy-token")
        self.assertFalse(link.includes_source)
        self.assertEqual(self.shares.public_audio(link.token).read_bytes(), b"original audio")
        self.assertIsNone(self.shares.public_source(link.token))
        self.assertIsNone(self.shares.public_entry(link.token).source)

        self.assertIs(self.shares.grant(OWNER, NAME, include_source=True), True)
        restarted = LibraryShares(self.registry, self.library_root)
        restarted_link = restarted.links_for(OWNER)[NAME]
        self.assertEqual(restarted_link.token, link.token)
        self.assertTrue(restarted_link.includes_source)
        self.assertTrue(self.library.set_title(NAME, "Renamed"))
        self.assertEqual(restarted.public_entry(link.token).title, "Renamed")

        self.upload(audio=b"replacement audio", title="Replacement title")
        self.assertEqual(restarted.public_audio(link.token).read_bytes(), b"replacement audio")
        entry = restarted.public_entry(link.token)
        self.assertEqual((entry.title, entry.source), ("Replacement title", "original source"))
        self.assertEqual(restarted.public_source(link.token).read_bytes(), b"original source")

        self.assertIs(restarted.grant(OWNER, NAME, include_source=False), False)
        self.assertEqual(restarted.links_for(OWNER)[NAME].token, link.token)
        self.assertIsNone(restarted.public_entry(link.token).source)
        self.assertIsNone(restarted.public_source(link.token))

    def test_source_permission_requires_a_sidecar_and_a_grant(self):
        self.upload()
        self.assertIs(self.shares.grant(OWNER, NAME, include_source=True), False)
        link = self.shares.links_for(OWNER)[NAME]
        self.upload(source=b"added later")
        self.assertIsNone(self.shares.public_source(link.token))
        self.assertIs(self.shares.grant(OWNER, NAME, include_source=True), True)
        self.library.source_file(NAME).unlink()
        self.assertIsNone(self.shares.public_entry(link.token).source)
        self.assertIsNone(self.shares.public_source(link.token))
        self.assertEqual(self.shares.public_audio(link.token).read_bytes(), b"original audio")

    def test_owner_isolation_and_revocation_of_a_missing_entry(self):
        self.upload()
        self.assertIsNone(self.shares.grant(OTHER, NAME, include_source=False))
        self.assertIs(self.shares.grant(OWNER, NAME, include_source=False), False)
        link = self.shares.links_for(OWNER)[NAME]
        detached = self.shares.links_for(OWNER)
        detached.clear()
        self.assertEqual(self.shares.links_for(OWNER), {NAME: link})
        self.assertEqual(self.shares.links_for(OTHER), {})
        self.assertEqual(self.shares.revoke(OTHER, NAME), 0)
        self.assertIsNone(self.shares.delete_sync_entry(OTHER, NAME))

        other_library = Library(self.library_root, OTHER)
        other_library.upload(NAME, BytesIO(b"other audio"))
        self.shares.grant(OTHER, NAME, include_source=False)
        self.assertTrue(self.library.delete(NAME))
        self.assertIsNone(self.shares.delete_sync_entry(OWNER, NAME))
        self.assertEqual(self.shares.revoke(OWNER, NAME), 1)
        self.assertEqual(self.shares.revoke(OWNER, NAME), 0)
        self.assertIsNone(self.shares.public_audio(link.token))
        other_link = self.shares.links_for(OTHER)[NAME]
        self.assertEqual(self.shares.public_audio(other_link.token).read_bytes(), b"other audio")

    def test_missing_and_invalid_registry_read_as_empty(self):
        self.upload()
        self.assertEqual(self.shares.links_for(OWNER), {})
        for damaged in ("{invalid JSON", '{"damaged":' + "[" * 20000):
            self.registry.write_text(damaged)
            self.assertEqual(self.shares.links_for(OWNER), {})
            self.assertIsNone(self.shares.public_entry("missing-token"))
        self.assertIs(self.shares.grant(OWNER, NAME, include_source=False), False)
        self.assertIsNotNone(self.shares.public_entry(self.shares.links_for(OWNER)[NAME].token))

    def test_failed_registry_replace_does_not_delete_the_entry_or_revoke_the_link(self):
        self.upload(source=b"original source")
        self.shares.grant(OWNER, NAME, include_source=True)
        link = self.shares.links_for(OWNER)[NAME]
        replace = Path.replace

        def fail_registry_replace(path, destination):
            if destination == self.registry:
                raise PermissionError("test registry write failure")
            return replace(path, destination)

        with patch.object(Path, "replace", fail_registry_replace):
            with self.assertRaisesRegex(PermissionError, "test registry write failure"):
                self.shares.delete_sync_entry(OWNER, NAME)

        self.assertEqual(self.library.audio_file(NAME).read_bytes(), b"original audio")
        self.assertEqual(self.library.lookup(NAME, include_source=True).source, "original source")
        self.assertEqual(self.shares.links_for(OWNER)[NAME], link)
        self.assertEqual(self.shares.public_source(link.token).read_bytes(), b"original source")
        self.assertEqual(self.shares.delete_sync_entry(OWNER, NAME), 1)
        self.assertIsNone(self.library.audio_file(NAME))

    def test_delete_waits_for_grant_and_revokes_the_result(self):
        self.upload(source=b"original source")
        checking_source = Event()
        release_grant = Event()
        deleting = Event()
        source_file = Library.source_file

        def paused_source_file(library, name):
            checking_source.set()
            if not release_grant.wait(5):
                raise TimeoutError("test did not release grant")
            return source_file(library, name)

        def delete():
            deleting.set()
            return self.shares.delete_sync_entry(OWNER, NAME)

        with patch.object(Library, "source_file", paused_source_file), ThreadPoolExecutor(2) as pool:
            grant_result = pool.submit(self.shares.grant, OWNER, NAME, include_source=True)
            try:
                self.assertTrue(checking_source.wait(5))
                delete_result = pool.submit(delete)
                self.assertTrue(deleting.wait(5))
                with self.assertRaises(TimeoutError):
                    delete_result.result(timeout=0.1)
            finally:
                release_grant.set()
            self.assertIs(grant_result.result(timeout=5), True)
            self.assertEqual(delete_result.result(timeout=5), 1)

        self.assertIsNone(self.library.audio_file(NAME))
        self.upload()
        self.assertEqual(self.shares.links_for(OWNER), {})
        self.assertEqual(self.shares.delete_sync_entry(OWNER, NAME), 0)

    def test_grant_lookup_and_revoke_wait_for_sync_delete(self):
        self.upload()
        self.shares.grant(OWNER, NAME, include_source=False)
        token = self.shares.links_for(OWNER)[NAME].token
        deleting_entry = Event()
        release_delete = Event()
        delete = Library.delete

        def paused_delete(library, name):
            deleting_entry.set()
            if not release_delete.wait(5):
                raise TimeoutError("test did not release deletion")
            return delete(library, name)

        def start(operation, *args, **kwargs):
            started = Event()

            def run():
                started.set()
                return operation(*args, **kwargs)

            future = pool.submit(run)
            self.assertTrue(started.wait(5))
            return future

        with patch.object(Library, "delete", paused_delete), ThreadPoolExecutor(4) as pool:
            delete_result = pool.submit(self.shares.delete_sync_entry, OWNER, NAME)
            try:
                self.assertTrue(deleting_entry.wait(5))
                grant = start(self.shares.grant, OWNER, NAME, include_source=False)
                lookup = start(self.shares.public_audio, token)
                revoke = start(self.shares.revoke, OWNER, NAME)
                for result in (grant, lookup, revoke):
                    with self.assertRaises(TimeoutError):
                        result.result(timeout=0.1)
            finally:
                release_delete.set()
            self.assertEqual(delete_result.result(timeout=5), 1)
            self.assertIsNone(grant.result(timeout=5))
            self.assertIsNone(lookup.result(timeout=5))
            self.assertEqual(revoke.result(timeout=5), 0)

        self.upload()
        self.assertIsNone(self.shares.public_audio(token))
        self.assertEqual(self.shares.links_for(OWNER), {})
