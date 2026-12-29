"""Write per-run updates without exposing partial documents to readers."""

import json
import os
from pathlib import Path
from uuid import uuid4


def write_text_atomic(path: Path, body: str) -> None:
    # Keep the normal creation umask for new exports. Existing private files
    # must remain private, even while another process is reading the old inode.
    try:
        mode = path.stat().st_mode & 0o777
    except FileNotFoundError:
        mode = None
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666 if mode is None else 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(body)
        if mode is not None:
            temporary.chmod(mode)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def write_json(path: Path, data: dict) -> None:
    write_text_atomic(path, json.dumps(data, ensure_ascii=False, indent=2))


def read_object(path: Path) -> dict:
    try:
        value = json.loads(path.read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def jsonl_objects(path: Path, *, complete_lines=False):
    """Skip damaged rows without losing later records, even after a partial UTF-8 write."""
    if not path.is_file():
        return
    with path.open("rb") as stream:
        for line in stream:
            if complete_lines and not line.endswith(b"\n"):
                break
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict):
                yield record
