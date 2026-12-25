"""Models and rules. Standard library only."""
import hashlib
import json
import re
import unicodedata
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
from enum import StrEnum

LIKE, REPLY, POST = "like", "reply", "post"
# Starts every text of the local LLM stub. A text carrying it never goes to X.
STUB_MARK = "[STUB]"

# A dot between a letter, digit or hyphen and two letters of any script: X may make it a link.
_LINK = re.compile(r"(?i)(https?://|www\.|(?:[^\W_]|-)[.\u3002\uff0e\uff61][^\W\d_]{2,})")
_MENTION = re.compile(r"[@＠]\w")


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


def choose(scored: list[Scored], accounts: list[str], max_likes: int, max_replies: int) -> list[Action]:
    """Hand posts out best first, round robin; one post belongs to one account."""
    room = {account: {LIKE: max_likes, REPLY: max_replies} for account in accounts}
    actions, turn = [], 0
    for item in sorted(scored, key=lambda entry: -entry.score):
        wanted = [kind for kind, on in ((LIKE, item.like), (REPLY, item.reply)) if on]
        for step in range(len(accounts)):
            index = (turn + step) % len(accounts)
            account = accounts[index]
            kinds = [kind for kind in wanted if room[account][kind] > 0]
            if not kinds:
                continue
            post = item.post
            for kind in kinds:
                room[account][kind] -= 1
                actions.append(Action(0, account, kind, post.tweet_id, post.url, post.author,
                                      post.text, item.score, item.reason))
            turn = index + 1
            break
    return actions


def number(actions: list[Action], accounts: list[str]) -> tuple[Action, ...]:
    """Group by account in flow order and number from 1 across the whole batch."""
    ordered = sorted(actions, key=lambda item: accounts.index(item.account))
    return tuple(replace(item, n=n) for n, item in enumerate(ordered, 1))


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


def is_authorized(batch: Batch, decision: Decision | None, n: int, kind: str, account: str,
                  url: str, text: str, now: datetime, ttl: timedelta) -> bool:
    """A reaction to a foreign post runs only exactly as a person approved it."""
    if decision is None or decision.batch_id != batch.id or decision.digest != batch_digest(batch):
        return False
    action = batch.action(n)
    return (action is not None and n in decision.approved
            and (action.kind, action.account, action.url, action.text) == (kind, account, url, text)
            and not is_expired(decision.decided_at, now, ttl))


def is_due(at: datetime, now: datetime, max_late: timedelta) -> bool:
    return at <= now <= at + max_late


def is_post_authorized(schedule: list[ScheduledPost], saved: SavedText | None, post_id: str,
                       account: str, text: str, now: datetime, max_late: timedelta) -> bool:
    """An own post runs only while the schedule still asks for exactly this."""
    post = next((item for item in schedule if item.id == post_id), None)
    if post is None or post.account != account or not is_due(post.at, now, max_late):
        return False
    if post.text is not None:
        return text == post.text
    return saved is not None and saved.matches(post) and text == saved.text


def _is_hidden(char: str) -> bool:
    # A newline and the emoji joiner are the only invisible characters a text may carry.
    return unicodedata.category(char) in ("Cc", "Cf") and char not in "\n\u200d"


def _has_link(text: str) -> bool:
    # Fold compatibility forms; marks and the joiner must not split a domain apart.
    folded = unicodedata.normalize("NFKC", text)
    return bool(_LINK.search("".join(
        char for char in folded if char != "\u200d" and not unicodedata.category(char).startswith("M"))))


def clean(text: str) -> str:
    """Foreign text must not be able to draw on the terminal or forge log lines."""
    return "".join(char for char in text.replace("\t", " ") if not unicodedata.category(char).startswith("C"))


def is_stub(text: str) -> bool:
    return STUB_MARK.casefold() in text.casefold()


def check_text(text: str, max_chars: int, allow_links: bool) -> str | None:
    """Why a text cannot be published, or None. Texts are never trimmed."""
    if not text.strip():
        return "пустой текст"
    if len(text) > max_chars:
        return f"длиннее {max_chars} символов"
    if not allow_links and _has_link(text):
        return "содержит ссылку"
    if any(map(_is_hidden, text)):
        return "содержит невидимые управляющие символы"
    return None


def check_generated_post(text: str, post: ScheduledPost, recent: list[str]) -> str | None:
    """A generated post is published unread, so it is held to more than a reply."""
    def plain(value):
        return " ".join(value.split()).casefold()

    if problem := check_text(text, post.max_chars, post.allow_links):
        return problem
    if _MENTION.search(text):
        return "содержит @упоминание"
    if plain(text) in {plain(item) for item in recent}:
        return "дословно повторяет недавний пост"
    return None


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
