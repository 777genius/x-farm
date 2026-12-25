"""Reading, the queue and own actions on top of xuse.mcp."""
import asyncio
import json
import logging
import math
from contextlib import contextmanager
from datetime import timedelta, timezone
from urllib.parse import urlsplit

from xuse.browser.errors import BrowserActionError, SessionError
from xuse.mcp import executor as ex
from xuse.mcp.actions import exec_like, exec_post, exec_reply
from xuse.mcp.browser_bridge import browser_call
from xuse.mcp.queue_tools import build_executor
from xuse.mcp.safety import PolicyError
from xuse.models import ScrapedTweet
from xuse.queue import QueueRunner
from xuse.queue.store import QueueJournalError

from ..domain import (LIKE, POST, REPLY, STUB_MARK, Action, Batch, Post, QueueRow, ScheduledPost,
                      is_authorized, is_post_authorized, is_stub, outcome_of)
from ..ports import AccountStopped, BrowserStuck, JournalBroken, SkipItem, UnknownOutcome

logger = logging.getLogger(__name__)

_MAX_PACED_WAIT = 600
_STUB_REFUSAL = f"Текст-заглушка {STUB_MARK} в X не отправляется."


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


def _action_key(account: str, kind: str, tweet_id: str) -> str:
    return f"{kind}_{account}_{tweet_id}"  # the author's keys, so the done list is shared


def _post_key(account: str, post_id: str) -> str:
    return f"farm_post_{account}_{post_id}"


def _payload(batch: Batch, action: Action) -> dict:
    payload = {"tweet_id": action.tweet_id, "tweet_url": action.url, "batch_id": batch.id, "n": action.n}
    if action.kind == REPLY:
        payload["text"] = action.text
    return payload


class Queue:
    """The farm's own queue: nothing else may put work into its file."""

    def __init__(self, settings, ctx, *, batches, post_texts, load_posts, paced, profiles, stop, now):
        self.settings, self.ctx, self.store = settings, ctx, ctx.queue_store
        self.batches, self.post_texts, self.load_posts = batches, post_texts, load_posts
        self.paced, self.profiles, self.stop, self.now = paced, profiles, stop, now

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
        key = _action_key(account, kind, tweet_id)
        return self._queued(key) or ex.is_processed(self.ctx, key)

    def add_approved(self, batch: Batch, action: Action) -> bool:
        key = _action_key(action.account, action.kind, action.tweet_id)
        if self._queued(key):
            return False
        self._add(action.account, action.kind, _payload(batch, action), key)
        return True

    def add_post(self, post: ScheduledPost, text: str) -> bool:
        if self.queued_post(post.id):
            return False
        self._add(post.account, POST, {"schedule_id": post.id, "text": text}, _post_key(post.account, post.id))
        return True

    def _add(self, account: str, kind: str, payload: dict, key: str) -> None:
        item = self.store.add(account=account, action=kind, payload=payload, dedup_key=key)
        if is_stub(payload.get("text", "")):  # recorded for `status`, never pending, opens no browser
            self.store.set_status(item.queue_id, "cancelled", last_error=_STUB_REFUSAL)
            logger.warning("Запись %s (%s, %s) отменена: %s", item.queue_id, account, kind, _STUB_REFUSAL)

    def queued_post(self, post_id: str) -> QueueRow | None:
        return next((self._row(item) for item in self.store.list()
                     if item.payload.get("schedule_id") == post_id), None)

    def authorize(self, item) -> bool:
        """The only check of an item's right to run. Anything unreadable is a refusal."""
        try:
            payload, now = item.payload, self.now()
            if is_stub(payload.get("text", "")):
                return False
            if item.action == POST:
                post_id, text = payload["schedule_id"], payload["text"]
                return (payload == {"schedule_id": post_id, "text": text}
                        and item.dedup_key == _post_key(item.account, post_id)
                        and is_post_authorized(self.load_posts(), self.post_texts.get(post_id), post_id,
                                               item.account, text, now,
                                               timedelta(hours=self.settings.farm.max_late_hours)))
            if item.action not in (LIKE, REPLY):
                return False
            batch = self.batches.get(payload["batch_id"])
            action = batch.action(payload["n"])
            return (action is not None and payload == _payload(batch, action)
                    and item.dedup_key == _action_key(action.account, action.kind, action.tweet_id)
                    and is_authorized(batch, self.batches.decision(batch.id), action.n, item.action,
                                      item.account, payload["tweet_url"], payload.get("text", ""), now,
                                      timedelta(hours=self.settings.farm.approval_ttl_hours)))
        except Exception as exc:
            logger.error("Право записи %s не проверено, отказ: %s", item.queue_id, exc)
            return False

    def cancel_unauthorized(self) -> None:
        for item in self.store.list(status="pending"):
            if not self.authorize(item):
                self.store.set_status(item.queue_id, "cancelled",
                                      last_error="Больше не подтверждено: убрано, изменено или просрочено.")
                logger.warning("Запись %s (%s, %s) отменена.", item.queue_id, item.account, item.action)

    def ready_accounts(self) -> list[str]:
        """Accounts with due work within today's limits. Opens no browser."""
        now, ready = self.now(), []
        for account in self.store.due_accounts(now):
            if not self.can_work(account):
                continue
            remaining = self.ctx.safety_store.status(account)["daily_remaining"]
            if any(self.store.count_done_today(account, item.action, now) < self.settings.queue.daily_caps[item.action]
                   and remaining[item.action] > 0 for item in self.store.due_items(account, now)):
                ready.append(account)
        return ready

    def _runner_config(self, account: str):
        base, now = self.settings.queue, self.now()
        remaining = self.ctx.safety_store.status(account)["daily_remaining"]
        # The queue counts successes, the ledger counts attempts: take the stricter of both.
        caps = {kind: min(cap, self.store.count_done_today(account, kind, now) + remaining.get(kind, 0))
                for kind, cap in base.daily_caps.items()}
        return base.model_copy(update={"max_delay_seconds": base.min_delay_seconds, "daily_caps": caps,
                                       "max_attempts": 100})  # only actions that never started are retried

    async def drain(self, account: str) -> None:
        stopped = []
        run_item = build_executor(self.ctx)

        async def execute(item):
            async def attempt():
                if not self.authorize(item):  # checked again after every wait
                    raise ex.ToolError("Действие не подтверждено.")
                return await run_item(item)

            try:
                return await self.paced(attempt)
            except BrowserActionError as exc:
                if exc.reason == "rejected_by_x":  # X is refusing this account: do not try the next one
                    stopped.append(exc.reason)
                raise
            except SessionError as exc:  # the session is unusable: keep the rest pending
                stopped.append(exc.reason)
                raise

        try:
            try:
                await self.paced(lambda: browser_call(self.ctx, account, "verify_session"))
            except Exception as exc:
                raise AccountStopped(f"проверка сессии не прошла: {exc}") from exc
            runner = QueueRunner(
                self.store, self._runner_config(account), execute,
                already_done=lambda key: ex.is_processed(self.ctx, key),
                account_filter=lambda who: not stopped and not self.stop.is_set() and self.can_work(who),
                sleep_fn=self.paced.sleep, jitter_fn=lambda low, high: low, now_fn=self.now)
            try:
                await runner.drain(account, max_actions=len(self.store.due_items(account, self.now())))
            except QueueJournalError as exc:
                raise JournalBroken(str(exc)) from exc
        finally:
            await self.profiles.release(account)
        if stopped:
            raise AccountStopped(f"очередь прервана: {stopped[0]}")

    def _row(self, item) -> QueueRow:
        ledger = self.ctx.safety_store
        entry = ledger.latest_queue_action(item.account, item.queue_id)
        if entry is None and item.action_id:
            entry = ledger.reference(item.account, item.action_id)
        return QueueRow(
            item.account, item.action, item.status, outcome_of(item.status, entry and entry["status"]),
            item.payload.get("text", ""), item.payload.get("tweet_url", ""),
            (entry or {}).get("action_id") or item.action_id, item.last_error,
            item.payload.get("batch_id"), item.payload.get("n"), item.payload.get("schedule_id"))

    def report(self) -> list[QueueRow]:
        return [self._row(item) for item in self.store.list()]

    def account_state(self, account: str) -> tuple[str | None, list[dict]]:
        """The pause reason and the write actions whose outcome nobody has confirmed."""
        status = self.ctx.safety_store.status(account)
        return ((status["pause"] or {}).get("reason"),
                [item for item in status["uncertain_actions"] if item["kind"] not in ("read", "unlock")])


_E2E_NEEDS = {POST: 3, REPLY: 1, LIKE: 1}  # the post and two deletions count as posts


class OwnActions:
    """OwnContent: immediate writes, and only ever to the account's own posts."""

    def __init__(self, ctx, queue: Queue, profiles: Profiles, paced: Paced, handles):
        self.ctx, self.queue, self.profiles, self.paced, self.handles = ctx, queue, profiles, paced, handles

    def check_ready(self, account: str) -> None:
        if not self.queue.can_work(account):
            raise AccountStopped("аккаунт выключен, на паузе или ждет разбора исходов")
        if self.queue.account_state(account)[1]:
            raise AccountStopped("есть действия с неизвестным исходом, сначала разберите их (x-farm status)")
        remaining = self.ctx.safety_store.status(account)["daily_remaining"]
        if short := [kind for kind, count in _E2E_NEEDS.items() if remaining[kind] < count]:
            raise AccountStopped("на сегодня не хватает лимита: " + ", ".join(short))

    async def _write(self, account: str, call):
        try:
            return await self.paced(call)
        except Exception as exc:
            action_id = getattr(exc, "action_id", None)
            entry = action_id and self.ctx.safety_store.reference(account, action_id)
            if entry and entry["status"] in ("started", "uncertain"):
                raise UnknownOutcome(action_id) from exc
            with port_errors():
                raise

    @staticmethod
    def _url(result: dict) -> str:
        url = result.get("evidence", {}).get("tweet_url")
        if not url:  # sent, but there is nothing to check or delete it by
            raise UnknownOutcome(result.get("action_id"))
        return url

    def _own(self, account: str, url: str) -> str:
        parts = urlsplit(url)
        path = parts.path.split("/")
        if (parts.hostname not in ("x.com", "twitter.com") or len(path) < 4 or path[2] != "status"
                or path[1].lower() not in self.handles[account]):
            raise ValueError(f"Это не свой пост аккаунта {account}: {url}")
        return url

    @staticmethod
    def _refuse_stub(text: str) -> None:
        if is_stub(text):
            raise AccountStopped(_STUB_REFUSAL)

    async def post(self, account: str, text: str) -> str:
        self._refuse_stub(text)
        return self._url(await self._write(account, lambda: exec_post(self.ctx, account, text)))

    async def like(self, account: str, url: str) -> None:
        self._own(account, url)
        await self._write(account, lambda: exec_like(self.ctx, account, ex.tweet_id_from_url(url), url))

    async def reply(self, account: str, url: str, text: str) -> str:
        self._own(account, url)
        self._refuse_stub(text)
        return self._url(await self._write(account, lambda: exec_reply(self.ctx, account, url, text)))

    async def delete(self, account: str, url: str, text: str) -> None:
        self._own(account, url)
        await self._write(account, lambda: browser_call(self.ctx, account, "delete_tweet", url, text, kind=POST))

    async def release(self, account: str) -> None:
        await self.profiles.release(account)


async def call_tool(server, name: str, arguments: dict) -> dict:
    """The recovery logic lives inside the author's tools: call them, do not copy them."""
    result = await server.call_tool(name, arguments)
    return json.loads(result.content[0].text)
