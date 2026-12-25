"""Files that are written once and never change."""
import json
import os
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from xuse.core.local_state import private_state_file


def write_once(path: Path, data: dict) -> None:
    """Appear complete or not at all; FileExistsError if the file is already there."""
    tmp = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    private_state_file(tmp)
    try:
        with tmp.open("w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2, default=datetime.isoformat)
            handle.flush()
            os.fsync(handle.fileno())
        os.link(tmp, path)
        folder = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(folder)
        finally:
            os.close(folder)
    finally:
        tmp.unlink(missing_ok=True)


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))
