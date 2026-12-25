"""Models and rules. Standard library only."""
import hashlib
import json
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from enum import StrEnum

LIKE, REPLY, POST = "like", "reply", "post"


@dataclass(frozen=True)
class Post:
    tweet_id: str
    url: str
    author: str
    text: str
    created_at: datetime


@dataclass(frozen=True)
class Scored:
    post: Post
    score: float
    like: bool
    reply: bool
    reason: str


@dataclass(frozen=True)
class Action:
    n: int
    account: str
    kind: str
    tweet_id: str
    url: str
    author: str
    post_text: str
    score: float
    reason: str
    text: str = ""


@dataclass(frozen=True)
class Batch:
    id: str
    flow: str
    created_at: datetime
    actions: tuple[Action, ...]
    notes: tuple[str, ...] = ()

    def action(self, n: int) -> Action | None:
        return next((item for item in self.actions if item.n == n), None)


@dataclass(frozen=True)
class Decision:
    batch_id: str
    digest: str
    approved: tuple[int, ...]
    decided_at: datetime


@dataclass(frozen=True)
class ScheduledPost:
    """One entry of the owner's schedule: either `text` or a generation request."""

    id: str
    account: str
    at: datetime
    text: str | None = None
    prompt_file: str | None = None
    topic: str | None = None
    max_chars: int = 260
    allow_links: bool = False


@dataclass(frozen=True)
class SavedText:
    """A generated post text. Once saved, it is the only text for its id."""

    post_id: str
    account: str
    prompt_file: str
    topic: str | None
    text: str
    created_at: datetime

    def matches(self, post: ScheduledPost) -> bool:
        return (self.post_id, self.account, self.prompt_file, self.topic) == (
            post.id, post.account, post.prompt_file, post.topic)


class Outcome(StrEnum):
    WAITING = "waiting"
    DONE = "done"
    NOT_SENT = "not_sent"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class QueueRow:
    account: str
    kind: str
    status: str
    outcome: Outcome
    text: str = ""
    url: str = ""
    action_id: str | None = None
    error: str | None = None
    batch_id: str | None = None
    n: int | None = None
    schedule_id: str | None = None


def batch_digest(batch: Batch) -> str:
    canonical = json.dumps(asdict(batch), sort_keys=True, ensure_ascii=False,
                           separators=(",", ":"), default=datetime.isoformat)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def is_expired(since: datetime, now: datetime, ttl: timedelta) -> bool:
    return now - since > ttl


def review_refusal(batch: Batch, decided: bool, now: datetime, ttl: timedelta) -> str | None:
    """Why a batch can no longer be approved."""
    if decided:
        return "по ней уже принято решение"
    if not batch.actions:
        return "она пустая"
    if is_expired(batch.created_at, now, ttl):
        return "она устарела"
    return None


def is_due(at: datetime, now: datetime, max_late: timedelta) -> bool:
    return at <= now <= at + max_late


def outcome_of(queue_status: str, ledger_status: str | None) -> Outcome:
    if queue_status in ("pending", "processing"):
        return Outcome.WAITING
    if queue_status == "done":
        return Outcome.DONE
    if queue_status == "failed" and ledger_status == "succeeded":
        return Outcome.DONE
    if queue_status == "failed" and ledger_status in ("started", "uncertain"):
        return Outcome.UNKNOWN
    return Outcome.NOT_SENT
