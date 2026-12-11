"""Revocable links to an owner's filename-keyed Library entries."""

from dataclasses import dataclass
from datetime import datetime
import json
from pathlib import Path
import secrets
from threading import Lock

from library_store import Library, is_web_audio_name


@dataclass(frozen=True)
class ShareLink:
    token: str
    includes_source: bool


@dataclass(frozen=True)
class SharedEntry:
    title: str
    source: str | None


class LibraryShares:
    def __init__(self, registry_path: str | Path, library_root: str | Path):
        self._registry = Path(registry_path)
        self._library_root = library_root
        # Lifecycle operations take this lock before calling into an owner's Library.
        self._lock = Lock()

    def _load(self) -> dict[str, dict]:
        try:
            with self._registry.open() as stream:
                shares = json.load(stream)
            return shares if isinstance(shares, dict) else {}
        except (OSError, ValueError, RecursionError):
            return {}

    def _save(self, shares: dict[str, dict]) -> None:
        staged = self._registry.with_name(self._registry.name + ".tmp")
        with staged.open("w") as stream:
            json.dump(shares, stream, indent=2)
        staged.replace(self._registry)

    @staticmethod
    def _entry_tokens(shares: dict[str, dict], owner: str, name: str) -> list[str]:
        return [token for token, record in shares.items()
                if record.get("owner") == owner and record.get("name") == name]

    def links_for(self, owner: str) -> dict[str, ShareLink]:
        with self._lock:
            return {name: ShareLink(token, bool(record.get("text")))
                    for token, record in self._load().items()
                    if record.get("owner") == owner and isinstance(name := record.get("name"), str)}

    def grant(self, owner: str, name: str, *, include_source: bool) -> bool | None:
        with self._lock:
            if not is_web_audio_name(name):
                return None
            library = Library(self._library_root, owner)
            if library.audio_file(name) is None:
                return None

            includes_source = include_source and library.source_file(name) is not None
            shares = self._load()
            tokens = self._entry_tokens(shares, owner, name)
            token = tokens[0] if tokens else secrets.token_urlsafe(24)
            shares[token] = {"owner": owner, "name": name, "text": includes_source,
                             "created": datetime.now().isoformat(timespec="seconds")}
            self._save(shares)
            return includes_source

    def _revoke_entry(self, owner: str, name: str) -> int:
        shares = self._load()
        tokens = self._entry_tokens(shares, owner, name)
        for token in tokens:
            del shares[token]
        if tokens:
            self._save(shares)
        return len(tokens)

    def revoke(self, owner: str, name: str) -> int:
        with self._lock:
            return self._revoke_entry(owner, name)

    def delete_sync_entry(self, owner: str, name: str) -> int | None:
        with self._lock:
            library = Library(self._library_root, owner)
            if library.sync_audio_file(name) is None:
                return None
            revoked = self._revoke_entry(owner, name)
            library.delete(name)
            return revoked

    def _target(self, token: str) -> tuple[Library, str, bool] | None:
        record = self._load().get(token)
        if not record or not is_web_audio_name(record.get("name", "")):
            return None
        return Library(self._library_root, record["owner"]), record["name"], bool(record.get("text"))

    def public_entry(self, token: str) -> SharedEntry | None:
        with self._lock:
            target = self._target(token)
            if target is None:
                return None
            library, name, includes_source = target
            entry = library.lookup(name)
            if entry is None:
                return None
            return SharedEntry(entry.title, library.read_source(name) if includes_source else None)

    def public_audio(self, token: str) -> Path | None:
        with self._lock:
            target = self._target(token)
            if target is None:
                return None
            library, name, _ = target
            return library.audio_file(name)

    def public_source(self, token: str) -> Path | None:
        with self._lock:
            target = self._target(token)
            if target is None:
                return None
            library, name, includes_source = target
            return library.source_file(name) if includes_source else None
