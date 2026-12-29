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
