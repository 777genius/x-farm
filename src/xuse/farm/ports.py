"""What the use cases need from the outside world, and how it can fail."""
from typing import Protocol

from .domain import Batch, Decision


class ConfigError(Exception):
    """A config file is missing or wrong."""


class BrokenDecision(ValueError):
    """A decision file is unreadable or belongs to another batch content."""


class Batches(Protocol):
    def create(self, batch: Batch) -> None: ...
    def get(self, batch_id: str) -> Batch: ...
    def list(self) -> list[Batch]: ...
    def decide(self, decision: Decision) -> None: ...
    def decision(self, batch_id: str) -> Decision | None: ...
