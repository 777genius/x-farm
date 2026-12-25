"""What the use cases need from the outside world, and how it can fail."""
from typing import Protocol

from .domain import Batch, Decision, Post, Scored


class ConfigError(Exception):
    """A config file is missing or wrong."""


class SkipItem(Exception):
    """One profile or one draft failed."""


class AccountStopped(Exception):
    """This account cannot go on."""


class BrowserStuck(Exception):
    """A profile did not confirm its exit: the whole service stops."""


class BrokenDecision(ValueError):
    """A decision file is unreadable or belongs to another batch content."""


class PostReader(Protocol):
    async def recent_posts(self, account: str, handle: str, limit: int) -> list[Post]: ...
    async def release(self, account: str) -> None: ...


class Writer(Protocol):
    async def score(self, instructions: str, topics: list[str], posts: list[Post]) -> dict[str, Scored]: ...
    async def draft(self, instructions: str, topics: list[str], post: Post, max_chars: int) -> str: ...


class Batches(Protocol):
    def create(self, batch: Batch) -> None: ...
    def get(self, batch_id: str) -> Batch: ...
    def list(self) -> list[Batch]: ...
    def decide(self, decision: Decision) -> None: ...
    def decision(self, batch_id: str) -> Decision | None: ...


class ActionQueue(Protocol):
    def was_used(self, account: str, kind: str, tweet_id: str) -> bool: ...
    def can_work(self, account: str) -> bool: ...
