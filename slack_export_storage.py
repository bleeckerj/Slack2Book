from contextlib import contextmanager
import json
import os
from pathlib import Path
import tempfile


@contextmanager
def lock_export_root(root_dir):
    """Serialize read-modify-write operations for an export directory."""
    root_dir.mkdir(parents=True, exist_ok=True)
    with (root_dir / ".slack-export.lock").open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt

                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise OSError(f"Could not lock export directory {root_dir}: {exc}") from exc
        yield


@contextmanager
def atomic_output(path, mode):
    """Replace the destination only after the replacement has been written."""
    path = Path(path)
    options = {} if "b" in mode else {"encoding": "utf-8"}
    handle = tempfile.NamedTemporaryFile(
        mode=mode, dir=path.parent, prefix=".slack-export-", delete=False, **options
    )
    temporary_path = Path(handle.name)
    try:
        with handle:
            yield handle
        os.replace(temporary_path, path)
    finally:
        temporary_path.unlink(missing_ok=True)


def read_json(path, default):
    try:
        with path.open(encoding="utf-8") as handle:
            return json.load(handle)
    except FileNotFoundError:
        return default


def write_json(path, data):
    with atomic_output(path, "w") as handle:
        json.dump(data, handle, indent=2)


def load_checkpoints(path):
    data = read_json(path, {})
    if isinstance(data, list):
        return {channel_id: {"complete": True} for channel_id in data}
    if not isinstance(data, dict):
        raise ValueError(f"Invalid channel checkpoint file: {path}")
    return {
        channel_id: value if isinstance(value, dict) else {"complete": bool(value)}
        for channel_id, value in data.items()
    }
