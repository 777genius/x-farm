"""`post_texts/<id>.json`: a generated text, saved once before it is queued."""
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

from ..domain import SavedText
from .files import read_json, write_once


class FilePostTexts:
    def __init__(self, folder: Path):
        self.folder = folder

    def _load(self, path: Path) -> SavedText:
        data = read_json(path)
        return SavedText(**{**data, "created_at": datetime.fromisoformat(data["created_at"])})

    def get(self, post_id: str) -> SavedText | None:
        path = self.folder / f"{post_id}.json"
        return self._load(path) if path.exists() else None

    def create(self, saved: SavedText) -> None:
        write_once(self.folder / f"{saved.post_id}.json", asdict(saved))

    def recent(self, account: str, limit: int) -> list[str]:
        """The account's latest generated texts, oldest first."""
        saved = sorted((item for path in self.folder.glob("*.json")
                        if (item := self._load(path)).account == account), key=lambda item: item.created_at)
        return [item.text for item in saved[-limit:]]
