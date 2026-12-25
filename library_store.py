"""Filename-keyed Library storage, bound to an already-authorized account."""

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
from tempfile import TemporaryDirectory
from threading import Lock, RLock
from weakref import WeakValueDictionary


_OWNER_LOCKS = WeakValueDictionary()
_OWNER_LOCKS_GUARD = Lock()
_NARRATION_METADATA = ("secs", "words", "voice")
_SIDECAR_SUFFIXES = (".md", ".title", ".meta")
_AUDIO_EXTENSIONS = (".mp3", ".m4a", ".aac")
_AUDIO_SUFFIX_RE = rf"\.({'|'.join(ext[1:] for ext in _AUDIO_EXTENSIONS)})"
_WEB_AUDIO_NAME_RE = r"[A-Za-z0-9._-]+" + _AUDIO_SUFFIX_RE
_STEM_LIMIT = 60
_JOB_PREFIX_LENGTH = 6
_SYNC_STEM_CHARS = r"[a-z0-9-]"
_SYNC_NAME_RE = rf"{_SYNC_STEM_CHARS}{{1,{_STEM_LIMIT}}}" + _AUDIO_SUFFIX_RE


def is_web_audio_name(name: str) -> bool:
    return re.fullmatch(_WEB_AUDIO_NAME_RE, name) is not None


@dataclass(frozen=True)
class Entry:
    name: str
    title: str
    size: int
    mtime: float
    metadata: dict
    duration_secs: int | float | None
    has_text: bool
    source_name: str
    source: str | None = None


@dataclass(frozen=True)
class UploadResult:
    created: bool
    size: int


def _sidecar(audio, suffix):
    # All supported audio extensions have four characters, including the dot.
    # Slicing also preserves the legacy convention for a bare '.mp3' filename.
    return audio.with_name(audio.name[:-4] + suffix)


def _source_sidecar(audio):
    path = _sidecar(audio, ".md")
    return path, path.is_file()


def _stage_details(audio, title, metadata):
    _sidecar(audio, ".title").write_text(title, encoding="utf-8")
    with _sidecar(audio, ".meta").open("w") as stream:
        json.dump(metadata, stream)


def _publish(staged, audio):
    """Publish an entry under its owner lock, with the audio move as commit."""
    previous = []
    try:
        for suffix in _SIDECAR_SUFFIXES:
            source = _sidecar(staged, suffix)
            if not source.is_file():
                continue
            destination = _sidecar(audio, suffix)
            if destination.is_dir():
                raise IsADirectoryError(destination)
            backup = None
            if os.path.lexists(destination):
                backup = staged.parent / (suffix + ".previous")
                destination.replace(backup)
            previous.append((destination, backup))
            source.replace(destination)
        staged.replace(audio)
    except OSError:
        for destination, backup in reversed(previous):
            try:
                if backup is None:
                    destination.unlink(missing_ok=True)
                else:
                    backup.replace(destination)
            except OSError:
                # Restore the other sidecars even if this one cannot be recovered.
                pass
        raise


def _metadata(path):
    try:
        with path.open() as stream:
            value = json.load(stream)
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _read_source(path):
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _mp3_duration(path):
    """Use the first frame's bitrate, as both narration backends produce CBR."""
    try:
        size = path.stat().st_size
        with path.open("rb") as stream:
            head = stream.read(10)
            off = 0
            if head[:3] == b"ID3":
                off = 10 + (((head[6] & 0x7f) << 21) | ((head[7] & 0x7f) << 14)
                            | ((head[8] & 0x7f) << 7) | (head[9] & 0x7f))
            stream.seek(off)
            hdr = stream.read(4)
        if len(hdr) < 4 or hdr[0] != 0xFF or (hdr[1] & 0xE0) != 0xE0:
            return None
        mpeg1 = ((hdr[1] >> 3) & 0x3) == 3
        br_i = (hdr[2] >> 4) & 0xF
        if br_i in (0, 0xF):
            return None
        table = ([0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320] if mpeg1
                 else [0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160])
        kbps = table[br_i]
        return int((size - off) * 8 / (kbps * 1000)) if kbps else None
    except (OSError, IndexError):
        return None


def _is_legacy_collision_name(name):
    if not name.endswith(".mp3"):
        return False
    base, _, prefix = name[:-4].rpartition("-")
    if not _STEM_LIMIT - _JOB_PREFIX_LENGTH <= len(base) <= _STEM_LIMIT:
        return False
    # Historical saves could truncate the slug immediately after a separator.
    if len(base) == _STEM_LIMIT:
        base = base.removesuffix("-")
    return (re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", base) is not None
            and re.fullmatch(rf"[0-9a-f]{{{_JOB_PREFIX_LENGTH}}}", prefix) is not None)


class Library:
    def __init__(self, root, owner):
        self._directory = Path(root) / owner
        self._directory.mkdir(parents=True, exist_ok=True)
        directory = self._directory.resolve()
        with _OWNER_LOCKS_GUARD:
            lock = _OWNER_LOCKS.get(directory)
            if lock is None:
                lock = _OWNER_LOCKS[directory] = RLock()
        self._lock = lock

    def _audio_path(self, name):
        if Path(name).name != name or not name.endswith(_AUDIO_EXTENSIONS):
            return None
        return self._directory / name

    def audio_file(self, name):
        with self._lock:
            path = self._audio_path(name)
            return path if path is not None and path.is_file() else None

    @staticmethod
    def validate_sync_upload_name(name):
        if not re.fullmatch(_SYNC_NAME_RE, name):
            return "name must match " + _SYNC_NAME_RE
        return None

    def sync_audio_file(self, name):
        if not (re.fullmatch(_SYNC_NAME_RE, name) or _is_legacy_collision_name(name)):
            return None
        return self.audio_file(name)

    def source_file(self, name):
        with self._lock:
            audio = self.audio_file(name)
            if audio is None:
                return None
            path, has_text = _source_sidecar(audio)
            return path if has_text else None

    def download_file(self, name):
        """Web downloads also accept an existing standalone source file."""
        if Path(name).name != name:
            return None
        if name.endswith(".md"):
            with self._lock:
                path = self._directory / name
                return path if path.is_file() else None
        return self.audio_file(name)

    def lookup(self, name, *, include_source=False):
        with self._lock:
            path = self.audio_file(name)
            if path is None:
                return None
            title = ""
            try:
                title = _sidecar(path, ".title").read_text(encoding="utf-8").strip()
            except (OSError, UnicodeError):
                pass
            metadata = _metadata(_sidecar(path, ".meta"))
            stat = path.stat()
            source, has_text = _source_sidecar(path)
            return Entry(name=name,
                         title=title or re.sub(r"[-_]+", " ", name[:-4]).strip().capitalize(),
                         size=stat.st_size, mtime=stat.st_mtime, metadata=metadata,
                         duration_secs=(_mp3_duration(path) if name.endswith(".mp3")
                                        else metadata.get("duration_secs")),
                         has_text=has_text, source_name=source.name,
                         source=_read_source(source) if include_source and has_text else None)

    def entries(self, *, include_source=False):
        with self._lock:
            return [entry for name in os.listdir(self._directory)
                    if (entry := self.lookup(name, include_source=include_source)) is not None]

    def metadata_history(self):
        """Calibration includes provenance even after its audio has gone missing."""
        with self._lock:
            try:
                names = os.listdir(self._directory)
            except OSError:
                return []
            return [record for name in names
                    if name.endswith(".meta") and (record := _metadata(self._directory / name))]

    def delete(self, name):
        with self._lock:
            path = self.audio_file(name)
            if path is None:
                return False
            targets = [path] + [_sidecar(path, suffix) for suffix in _SIDECAR_SUFFIXES]
            for target in targets:
                try:
                    target.unlink()
                except OSError:
                    pass
            return True

    def save_narration(self, audio, *, title, source, metadata, job_id):
        slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:_STEM_LIMIT] or "narration"
        with TemporaryDirectory(dir=self._directory, ignore_cleanup_errors=True) as directory:
            staged = Path(directory) / (slug + ".mp3")
            shutil.copy2(audio, staged)
            if source:
                _sidecar(staged, ".md").write_text(source, encoding="utf-8")
            _stage_details(staged, title, {key: metadata.get(key) for key in _NARRATION_METADATA})
            with self._lock:
                path = self._directory / staged.name
                if os.path.lexists(path):
                    prefix = job_id[:_JOB_PREFIX_LENGTH]
                    if not re.fullmatch(_SYNC_STEM_CHARS + "+", prefix):
                        prefix = "job"
                    suffix = f"-{prefix}"
                    index = 2
                    while os.path.lexists(path):
                        path = self._directory / f"{slug[:_STEM_LIMIT - len(suffix)]}{suffix}.mp3"
                        suffix = f"-{prefix}-{index}"
                        index += 1
                _publish(staged, path)
        return path.name

    def upload(self, name, audio, *, source=None, metadata=None, if_absent=False):
        path = self._audio_path(name)
        if path is None:
            raise ValueError("unsupported audio filename")
        if if_absent:
            with self._lock:
                if path.exists():
                    raise FileExistsError(name)

        metadata = metadata or {}
        with TemporaryDirectory(dir=self._directory, ignore_cleanup_errors=True) as directory:
            staged = Path(directory) / name
            with staged.open("wb") as stream:
                shutil.copyfileobj(audio, stream)
            if source is not None:
                with _sidecar(staged, ".md").open("wb") as stream:
                    shutil.copyfileobj(source, stream)
            title = str(metadata.get("title") or "")[:120] or name[:-4]
            _stage_details(staged, title,
                           {key: metadata.get(key) for key in (*_NARRATION_METADATA, "duration_secs")})
            size = staged.stat().st_size
            with self._lock:
                existed = path.exists()
                if existed and if_absent:
                    raise FileExistsError(name)
                os.utime(staged, None)
                _publish(staged, path)
        return UploadResult(created=not existed, size=size)

    def set_title(self, name, title):
        """Change a title and its sync revision; None clears to filename fallback.

        A missing audio file stays deleted, including its optional sidecars.
        """
        with self._lock:
            audio = self.audio_file(name)
            if audio is None:
                return False
            sidecar = _sidecar(audio, ".title")
            if title is None:
                try:
                    sidecar.unlink()
                except OSError:
                    pass
            else:
                sidecar.write_text(title.strip()[:120], encoding="utf-8")
            os.utime(audio, None)
            return True
