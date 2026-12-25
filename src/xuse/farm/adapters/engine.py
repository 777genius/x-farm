"""Reading, the queue and own actions on top of xuse.mcp."""
import asyncio
import math
from contextlib import contextmanager
from datetime import timezone

from xuse.browser.errors import BrowserActionError, SessionError
from xuse.mcp import executor as ex
from xuse.mcp.browser_bridge import browser_call
from xuse.mcp.safety import PolicyError
from xuse.models import ScrapedTweet

from ..domain import Post
from ..ports import AccountStopped, BrowserStuck, SkipItem

_MAX_PACED_WAIT = 600


def stoppable_sleep(stop: asyncio.Event):
    """A sleep that the stop signal cuts short; False when it was cut."""
    async def sleep(seconds: float) -> bool:
        try:
            await asyncio.wait_for(stop.wait(), seconds)
        except TimeoutError:
            return True
        return False
    return sleep


class Paced:
    """The one place that waits: for spacing limits of actions that certainly did not start."""

    def __init__(self, sleep):
        self.sleep = sleep

    async def __call__(self, call):
        waited = 0
        while True:
            try:
                return await call()
            except PolicyError as exc:
                wait = exc.retry_after_seconds
                if (exc.reason not in ("cooldown", "minute_budget") or exc.action_id
                        or not isinstance(wait, (int, float)) or not math.isfinite(wait)
                        or waited + wait > _MAX_PACED_WAIT or not await self.sleep(wait)):
                    raise
                waited += wait


@contextmanager
def port_errors():
    """The author's failures of a browser read, as port failures."""
    try:
        yield
    except BrowserActionError as exc:
        raise SkipItem(exc.reason) from exc
    except SessionError as exc:
        raise AccountStopped(exc.reason) from exc
    except ex.ToolError as exc:
        if exc.reason == "tool_timeout":
            raise SkipItem(exc.reason) from exc
        raise AccountStopped(str(exc)) from exc


def _post(tweet: ScrapedTweet) -> Post | None:
    author = (tweet.user_handle or "").lstrip("@").lower()
    if not (tweet.tweet_url and author and tweet.created_at and tweet.text_content):
        return None
    created = tweet.created_at if tweet.created_at.tzinfo else tweet.created_at.replace(tzinfo=timezone.utc)
    return Post(tweet.tweet_id, str(tweet.tweet_url), author, tweet.text_content, created)


class Profiles:
    """Reading profiles and closing the browser after the work."""

    def __init__(self, ctx, paced: Paced, open_profiles):
        self.ctx, self.paced, self.open_profiles = ctx, paced, open_profiles

    async def recent_posts(self, account: str, handle: str, limit: int) -> list[Post]:
        with port_errors():
            result = await self.paced(lambda: browser_call(
                self.ctx, account, "get_profile_posts", handle, "posts", limit))
        return [post for tweet in result["posts"] if (post := _post(tweet))]

    async def release(self, account: str) -> None:
        await self.ctx.session_pool.close(account)
        if self.open_profiles():
            raise BrowserStuck("Профиль не подтвердил закрытие браузера.")


class Queue:
    """The farm's own queue: nothing else may put work into its file."""

    def __init__(self, settings, ctx):
        self.settings, self.ctx = settings, ctx
        self.store = ctx.queue_store

    def can_work(self, account: str) -> bool:
        """The only rule for "this account may act"."""
        try:
            _, raw, _ = ex.resolve_account(self.ctx, account)
        except (ex.ToolError, SessionError):
            return False
        status = self.ctx.safety_store.status(account)
        unresolved = sum(item["kind"] not in ("read", "unlock") for item in status["uncertain_actions"])
        return (bool(raw.get("is_active", True)) and not status["paused"]
                and unresolved < self.settings.farm.max_unknown_outcomes)

    def _queued(self, dedup_key: str) -> bool:
        return any(item.dedup_key == dedup_key for item in self.store.list())

    def was_used(self, account: str, kind: str, tweet_id: str) -> bool:
        key = f"{kind}_{account}_{tweet_id}"
        return self._queued(key) or ex.is_processed(self.ctx, key)
