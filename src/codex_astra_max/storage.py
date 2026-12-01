"""Plan, apply and restore local Codex configuration changes."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .merge import merge_config, merge_instructions


_CONFIG = "config.toml"
_BASE = "AGENTS.md"
_OVERRIDE = "AGENTS.override.md"
_TARGETS = {_CONFIG, _BASE, _OVERRIDE}
_BACKUP_ID = re.compile(r"[0-9]{8}T[0-9]{6}Z-[0-9a-f]{12}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_MANIFEST = "manifest.json"
_PENDING = "pending"
_LOCK = "transaction.lock"
_BINARY = getattr(os, "O_BINARY", 0)
_SAFE_OPEN = _BINARY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)


class StorageError(ValueError):
    """A transaction cannot safely continue."""


class _Conflict(StorageError):
    """Detected before the destination mutation."""


@dataclass(frozen=True)
class Change:
    name: str
    before: bytes | None
    after: bytes

    @property
    def changed(self) -> bool:
        return self.before != self.after


@dataclass(frozen=True)
class _Write:
    path: Path
    before: bytes | None
    after: bytes | None


def _home_path(home: Path) -> Path:
    path = Path(home)
    if ".." in path.parts:
        raise StorageError("Use the direct Codex home path without '..' components.")
    path = path.absolute()
    # The OS may redirect its user or temporary directory. Resolve only that
    # trusted prefix. Every component below it, including Codex home, is checked.
    anchors = [Path.home()]
    for key in ("TMPDIR", "TEMP", "TMP"):
        if os.environ.get(key):
            anchors.append(Path(os.environ[key]))
    for anchor in sorted(anchors, key=lambda p: len(p.parts), reverse=True):
        if anchor.is_absolute() and anchor in path.parents:
            return anchor.resolve() / path.relative_to(anchor)
    return path


def _disk(path: Path) -> Path:
    """Allow long Windows paths, including staging names below a long home."""
    if os.name != "nt":
        return path
    name = str(path)
    prefix = "\\\\?\\"
    if name.startswith(prefix):
        return path
    if name.startswith("\\\\"):
        return Path(prefix + "UNC\\" + name[2:])
    return Path(prefix + name)


def _stat(path: Path, *, directory: bool = False) -> os.stat_result | None:
    try:
        info = _disk(path).lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode) or (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise StorageError(f"Linked or redirected path {path}. Use its physical location.")
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if not expected(info.st_mode):
        kind = "directory" if directory else "regular file"
        raise StorageError(f"Expected a {kind} at {path}.")
    return info


def _directory(path: Path, *, create: bool = False) -> bool:
    for part in (*reversed(path.parents), path):
        if _stat(part, directory=True) is None:
            if not create:
                return False
            _disk(part).mkdir(mode=0o700, exist_ok=True)
            if _stat(part, directory=True) is None:
                raise StorageError(f"The directory disappeared while opening {part}.")
            _sync_directory(part.parent)
    return True


def _require_directory(path: Path) -> None:
    if not _directory(path):
        raise StorageError(f"Expected a directory at {path}.")


def _check_open_file(path: Path, fd: int) -> os.stat_result:
    opened = os.fstat(fd)
    named = _stat(path)
    if named is None or not stat.S_ISREG(opened.st_mode) or not os.path.samestat(opened, named):
        raise StorageError(f"The file changed while opening {path}. Run the command again.")
    return opened


def _read(path: Path, *, limit: int | None = None) -> bytes | None:
    if not _directory(path.parent) or _stat(path) is None:
        return None
    with os.fdopen(os.open(_disk(path), os.O_RDONLY | _SAFE_OPEN), "rb") as stream:
        first = _check_open_file(path, stream.fileno())
        if limit is not None and first.st_size > limit:
            raise StorageError(f"File exceeds the expected size at {path}.")
        data = stream.read() if limit is None else stream.read(limit + 1)
        last = _check_open_file(path, stream.fileno())
        if limit is not None and len(data) > limit:
            raise StorageError(f"File exceeds the expected size at {path}.")
        if (
            len(data) != last.st_size
            or first.st_size != last.st_size
            or first.st_mtime_ns != last.st_mtime_ns
        ):
            raise StorageError(f"The file changed while reading {path}. Run the command again.")
        return data


def _instructions(home: Path) -> tuple[str, bytes | None]:
    override = _read(home / _OVERRIDE)
    if override is not None:
        text = override.decode("utf-8", errors="replace")
        # Codex trims Unicode White_Space. Python additionally strips U+001C..001F.
        if text.strip() or any(char in text for char in "\x1c\x1d\x1e\x1f"):
            return _OVERRIDE, override
    return _BASE, _read(home / _BASE)


def _merged_instructions(name: str, current: bytes | None, policy: str) -> bytes:
    try:
        return merge_instructions(current, policy)
    except UnicodeDecodeError as exc:
        raise StorageError(f"{name} contains invalid UTF-8. Convert it to UTF-8 and preview again.") from exc


def inspect_guidance(home: Path, policy: str) -> tuple[str, bool]:
    """Read the selected global guidance and check its managed block on disk."""
    name, current = _instructions(_home_path(home))
    return name, _merged_instructions(name, current, policy) == current


def build_plan(home: Path, config_template: str, policy: str) -> list[Change]:
    """Preview the effective global inputs. This operation creates no files."""
    home = _home_path(home)
    config = _read(home / _CONFIG)
    name, instructions = _instructions(home)
    return [
        Change(_CONFIG, config, merge_config(config, config_template)),
        Change(name, instructions, _merged_instructions(name, instructions, policy)),
    ]


def _sync_directory(path: Path) -> None:
    if os.name == "nt":
        return
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | _SAFE_OPEN)
    try:
        try:
            os.fsync(fd)
        except OSError as exc:
            if exc.errno not in (errno.EINVAL, errno.ENOTSUP):
                raise
    finally:
        os.close(fd)


@contextmanager
def _locked(root: Path) -> Iterator[None]:
    _require_directory(root)
    path = root / _LOCK
    _stat(path)
    fd = os.open(_disk(path), os.O_RDWR | os.O_CREAT | _SAFE_OPEN, 0o600)
    try:
        _check_open_file(path, fd)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise StorageError("Another transaction is active. Retry after it finishes.") from exc
            raise
        _check_open_file(path, fd)
        yield
    finally:
        # Closing the descriptor also releases the lock after process termination.
        os.close(fd)


def _replace_existing(staged: Path, target: Path, expected: bytes) -> None:
    if os.name != "nt":
        os.replace(staged, target)
        return

    # ReplaceFileW retains the destination file's Windows security descriptor.
    import ctypes
    from ctypes import wintypes

    replace = ctypes.WinDLL("kernel32", use_last_error=True).ReplaceFileW
    replace.argtypes = [
        wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR,
        wintypes.DWORD, wintypes.LPVOID, wintypes.LPVOID,
    ]
    replace.restype = wintypes.BOOL
    target_name, staged_name = str(_disk(target)), str(_disk(staged))
    if replace(target_name, staged_name, None, 0, None, None):
        return
    error = ctypes.get_last_error()
    if error == 87:  # Some virtual filesystems reject the metadata merge.
        security = ctypes.WinDLL("advapi32", use_last_error=True).GetFileSecurityW
        security.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        ]
        security.restype = wintypes.BOOL

        def access_descriptor(name: str) -> bytes:
            size = wintypes.DWORD()
            # OWNER_SECURITY_INFORMATION | GROUP_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION
            security(name, 7, None, 0, ctypes.byref(size))
            if ctypes.get_last_error() != 122:  # ERROR_INSUFFICIENT_BUFFER
                raise ctypes.WinError(ctypes.get_last_error())
            buffer = ctypes.create_string_buffer(size.value)
            if not security(name, 7, buffer, len(buffer), ctypes.byref(size)):
                raise ctypes.WinError(ctypes.get_last_error())
            return buffer.raw[:size.value]

        if access_descriptor(target_name) == access_descriptor(staged_name):
            if _read(target) != expected:
                raise _conflict(target)
            if replace(target_name, staged_name, None, 2, None, None):  # IGNORE_MERGE_ERRORS
                return
            error = ctypes.get_last_error()
    raise ctypes.WinError(error)


def _conflict(path: Path) -> _Conflict:
    return _Conflict(
        f"{path.name} has different contents than expected. Save your current edits "
        "separately and reconcile the file before retrying."
    )


def _write_checked(write: _Write) -> None:
    """Recheck the destination just before publishing or removing a single file."""
    path, expected, wanted = write.path, write.before, write.after
    if _read(path) != expected:
        raise _conflict(path)
    if wanted == expected:
        return
    if wanted is None:
        _disk(path).unlink()
    else:
        fd, name = tempfile.mkstemp(prefix=".codex-astra-max-", dir=_disk(path.parent))
        staged = Path(name)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(wanted)
                stream.flush()
                if expected is not None and os.name != "nt":
                    info = _stat(path)
                    if info is None:
                        raise _conflict(path)
                    new = os.fstat(stream.fileno())
                    if (new.st_uid, new.st_gid) != (info.st_uid, info.st_gid):
                        os.fchown(stream.fileno(), info.st_uid, info.st_gid)
                    shutil.copystat(path, staged, follow_symlinks=False)
                    os.utime(staged)
                os.fsync(stream.fileno())
            if _read(path) != expected:
                raise _conflict(path)
            if expected is not None:
                _replace_existing(staged, path, expected)
            elif os.name == "nt":
                os.rename(staged, _disk(path))  # Windows refuses an existing destination.
            else:
                os.link(staged, path)  # Publish without clobbering a newly created file.
        finally:
            staged.unlink(missing_ok=True)
    _sync_directory(path.parent)


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _home_id(home: Path) -> str:
    return _digest(os.fsencode(os.path.normcase(_disk(home))))


def _private_file(path: Path, data: bytes) -> None:
    _require_directory(path.parent)
    fd = os.open(_disk(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | _SAFE_OPEN, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
    except Exception:
        if _directory(path.parent):
            _disk(path).unlink(missing_ok=True)
        raise


def _save_backup(home: Path, root: Path, plan: list[Change]) -> Path:
    _require_directory(root)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup_id = f"{timestamp}-{uuid.uuid4().hex[:12]}"
    backup = root / backup_id
    staging = root / f".stage-{backup_id}"
    _disk(staging).mkdir(mode=0o700)
    created: list[Path] = []
    try:
        files = {}
        for change in plan:
            if not change.changed:
                continue
            before = change.before
            files[change.name] = {
                "before": _digest(before) if before is not None else None,
                "after": _digest(change.after),
            }
            if before is not None:
                original = staging / change.name
                _private_file(original, before)
                created.append(original)
        manifest = {"version": 1, "id": backup_id, "home": _home_id(home), "files": files}
        manifest_file = staging / _MANIFEST
        _private_file(manifest_file, (json.dumps(manifest, indent=2) + "\n").encode("ascii"))
        created.append(manifest_file)
        _require_directory(staging)
        _sync_directory(staging)
        _disk(staging).rename(_disk(backup))
    except Exception:
        if _directory(staging):
            for path in created:
                _disk(path).unlink(missing_ok=True)
            _disk(staging).rmdir()
        raise
    _sync_directory(root)
    return backup


def _valid_id(value: str) -> str:
    if not isinstance(value, str) or not _BACKUP_ID.fullmatch(value):
        raise StorageError("Invalid backup ID. Use the exact ID printed by apply.")
    return value


def _pending(root: Path) -> str | None:
    data = _read(root / _PENDING, limit=128)
    if data is None:
        return None
    return _valid_id(data.decode("ascii"))


def _recover_first(backup_id: str) -> StorageError:
    return StorageError(
        f"An interrupted transaction needs recovery. Run restore {backup_id} "
        "for this Codex home before starting another transaction."
    )


def _decode_manifest(raw: bytes, backup: Path, home: Path) -> dict:
    def unique(pairs: list[tuple[str, object]]) -> dict:
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("Duplicate key")
            result[key] = value
        return result

    try:
        manifest = json.loads(raw, object_pairs_hook=unique)
    except (ValueError, RecursionError) as exc:
        raise StorageError(f"Invalid manifest for backup {backup.name}.") from exc
    if (
        not isinstance(manifest, dict)
        or set(manifest) != {"version", "id", "home", "files"}
        or type(manifest["version"]) is not int
        or manifest["version"] != 1
        or manifest["id"] != backup.name
    ):
        raise StorageError(f"Invalid manifest for backup {backup.name}.")
    if manifest["home"] != _home_id(home):
        raise StorageError(f"Backup {backup.name} belongs to a different Codex home.")
    files = manifest["files"]
    if (
        not isinstance(files, dict) or not files or not set(files) <= _TARGETS
        or {_BASE, _OVERRIDE} <= files.keys()
    ):
        raise StorageError(f"Invalid target names in backup {backup.name}.")
    for record in files.values():
        if not isinstance(record, dict) or set(record) != {"before", "after"}:
            raise StorageError(f"Invalid file record in backup {backup.name}.")
        before, after = record["before"], record["after"]
        if (
            not isinstance(after, str) or not _SHA256.fullmatch(after)
            or (before is not None and (not isinstance(before, str) or not _SHA256.fullmatch(before)))
            or before == after
        ):
            raise StorageError(f"Invalid file digest in backup {backup.name}.")
    return files


def _restore_writes(home: Path, backup: Path) -> list[_Write]:
    raw = _read(backup / _MANIFEST, limit=8192)
    if raw is None:
        raise StorageError(f"No complete backup with ID {backup.name} in this Codex home.")
    files = _decode_manifest(raw, backup, home)
    writes = []
    for name, record in files.items():
        original = _read(backup / name)
        digest = _digest(original) if original is not None else None
        if digest != record["before"]:
            raise StorageError(f"Original {name} failed integrity verification in backup {backup.name}.")
        path = home / name
        current = _read(path)
        if current != original and (current is None or _digest(current) != record["after"]):
            reconcile = (
                f"Copy the original {name} from backup {backup.name} into the Codex home"
                if original is not None else f"Move {name} out of the Codex home"
            )
            raise StorageError(
                f"{name} has different contents than expected. Save your current edits separately. "
                f"{reconcile}, then retry restore {backup.name}."
            )
        writes.append(_Write(path, current, original))
    return writes


def _transaction(
    backup: Path,
    writes: list[_Write],
    pending: str | None,
    check_selection: Callable[[], None] | None = None,
) -> None:
    marker = backup.parent / _PENDING
    token = backup.name.encode("ascii")
    if check_selection is not None:
        check_selection()
    for write in writes:
        if _read(write.path) != write.before:
            raise _conflict(write.path)
    if pending is None:
        _write_checked(_Write(marker, None, token))

    attempted = []
    try:
        for write in writes:
            if write.before != write.after:
                attempted.append(write)
                try:
                    _write_checked(write)
                except _Conflict:
                    attempted.pop()  # The pre-write guard left this destination alone.
                    raise
        if check_selection is not None:
            check_selection()
        for write in writes:
            if _read(write.path) != write.after:
                raise _conflict(write.path)
    except Exception as exc:
        # A kill leaves the durable marker. Ordinary failures also attempt an
        # immediate rollback, only while each destination still has known bytes.
        rollback_errors = []
        for write in reversed(attempted):
            try:
                if _read(write.path) != write.before:
                    _write_checked(_Write(write.path, write.after, write.before))
            except (ValueError, OSError) as rollback_error:
                rollback_errors.append(str(rollback_error))
        if not rollback_errors and pending is None:
            try:
                _write_checked(_Write(marker, token, None))
            except (ValueError, OSError) as rollback_error:
                rollback_errors.append(str(rollback_error))
        if rollback_errors:
            raise StorageError(
                f"{exc} Rollback needs attention: {' '.join(rollback_errors)} "
                f"Use restore {backup.name} to recover."
            ) from exc
        raise StorageError(f"{exc} Backup {backup.name} is available for recovery.") from exc
    try:
        _write_checked(_Write(marker, token, None))
    except (ValueError, OSError) as exc:
        raise StorageError(
            "The files were written, but the transaction could not be finalized. "
            f"Use restore {backup.name} to recover. {exc}"
        ) from exc


def apply_plan(home: Path, config_template: str, policy: str) -> Path | None:
    """Return a completed backup directory, or None when the profile already matches."""
    home = _home_path(home)
    root = home / "backups" / "codex-astra-max"
    root_exists = _directory(root)
    if not root_exists or (_stat(root / _LOCK) is None and _pending(root) is None):
        if not any(c.changed for c in build_plan(home, config_template, policy)):
            return None
        if not root_exists:
            _directory(root, create=True)
    with _locked(root):
        pending = _pending(root)
        if pending is not None:
            raise _recover_first(pending)
        plan = build_plan(home, config_template, policy)
        if not any(c.changed for c in plan):
            return None
        backup = _save_backup(home, root, plan)
        writes = [_Write(home / c.name, c.before, c.after) for c in plan]
        instruction_name = next(c.name for c in plan if c.name != _CONFIG)

        def check_selection() -> None:
            if _instructions(home)[0] != instruction_name:
                raise StorageError("The active global instructions file changed. Review a new preview.")

        _transaction(backup, writes, pending, check_selection)
        return backup


def restore_backup(home: Path, backup_id: str) -> None:
    """Restore changed targets if each still contains its original or installed bytes."""
    home = _home_path(home)
    backup_id = _valid_id(backup_id)
    root = home / "backups" / "codex-astra-max"
    backup = root / backup_id
    if not _directory(backup):
        raise StorageError(f"No backup with ID {backup_id} in this Codex home.")
    with _locked(root):
        pending = _pending(root)
        if pending is not None and pending != backup_id:
            raise _recover_first(pending)
        writes = _restore_writes(home, backup)
        if pending is not None or any(w.before != w.after for w in writes):
            _transaction(backup, writes, pending)
