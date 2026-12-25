"""`<id>.json` and `<id>.decision.json`, each created once."""
import re
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

from ..domain import Action, Batch, Decision, batch_digest
from ..ports import BrokenDecision
from ..spec import NAME_PATTERN
from .files import read_json, write_once

_DECISION = ".decision.json"


class FileBatches:
    def __init__(self, folder: Path):
        self.folder = folder

    def _path(self, batch_id: str, suffix: str = ".json") -> Path:
        if not re.fullmatch(NAME_PATTERN[1:-1] + r"(-\d{8}T\d{6}Z)?", batch_id):
            raise ValueError(f"Неверный номер пачки: {batch_id!r}")
        return self.folder / (batch_id + suffix)

    def create(self, batch: Batch) -> None:
        write_once(self._path(batch.id), asdict(batch))

    def exists(self, batch_id: str) -> bool:
        return self._path(batch_id).exists()

    def get(self, batch_id: str) -> Batch:
        path = self._path(batch_id)
        try:
            data = read_json(path)
            batch = Batch(data["id"], data["flow"], datetime.fromisoformat(data["created_at"]),
                          tuple(Action(**item) for item in data["actions"]), tuple(data["notes"]))
        except FileNotFoundError:
            raise ValueError(f"Нет пачки {batch_id}") from None
        except (ValueError, KeyError, TypeError) as exc:
            raise ValueError(f"Испорчен файл пачки {path.name}") from exc
        if batch.id != batch_id:
            raise ValueError(f"Испорчен файл пачки {path.name}")
        return batch

    def list(self) -> list[Batch]:
        """Every batch. A broken one raises: skipping it would offer its posts again."""
        names = sorted(path.name for path in self.folder.glob("*.json") if not path.name.endswith(_DECISION))
        return [self.get(name.removesuffix(".json")) for name in names]

    def decide(self, decision: Decision) -> None:
        write_once(self._path(decision.batch_id, _DECISION), asdict(decision))

    def decision(self, batch_id: str) -> Decision | None:
        path = self._path(batch_id, _DECISION)
        if not path.exists():
            return None
        try:
            data = read_json(path)
            decision = Decision(data["batch_id"], data["digest"], tuple(data["approved"]),
                                datetime.fromisoformat(data["decided_at"]))
            valid = (decision.batch_id == batch_id and decision.decided_at.tzinfo is not None
                     and decision.digest == batch_digest(self.get(batch_id)))
        except (ValueError, KeyError, TypeError, OSError):
            valid = False
        if not valid:
            raise BrokenDecision(f"Решение по пачке {batch_id} испорчено или не совпадает с пачкой")
        return decision
