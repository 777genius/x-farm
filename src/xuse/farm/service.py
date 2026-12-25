"""One pass: scheduled posts, approved actions, the queue, due flows. And the loop."""
import asyncio
import logging
from contextlib import suppress
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from .domain import SavedText, check_generated_post, clean, is_due, is_expired
from .flow import batch_id
from .ports import AccountStopped, BrokenDecision, BrowserStuck, ConfigError, JournalBroken, SkipItem

logger = logging.getLogger(__name__)
_STOP_ALL = (JournalBroken, BrowserStuck)
_ACCOUNT_BACKOFF = timedelta(minutes=15)  # every try opens a browser and spends a read
_LLM_RETRY = timedelta(minutes=5)
_LLM_ATTEMPTS = 3
_RECENT_TEXTS = 10


def due_slots(flow, now: datetime, max_late: timedelta):
    """Scheduled times of a flow that have come and are not too old, in UTC."""
    zone = ZoneInfo(flow.timezone)
    today = now.astimezone(zone).date()
    for back in range(max_late.days + 1, -1, -1):
        for text in sorted(flow.run_at):
            local = datetime.combine(today - timedelta(days=back), time.fromisoformat(text), zone)
            slot = local.astimezone(timezone.utc)
            if is_due(slot, now, max_late):
                yield slot


class Service:
    def __init__(self, *, queue, batches, post_texts, writer, run_flow, load_project, farm, stop, now):
        self.queue, self.batches, self.post_texts, self.writer = queue, batches, post_texts, writer
        self.run_flow, self.load_project = run_flow, load_project
        self.farm, self.stop, self.now = farm, stop, now
        self.errors = 0
        self._said = set()
        self._config_error = None
        self._resting = {}  # account -> not before
        self._failed_slots = set()
        self._llm_failures = {}  # post id -> (count, not before)

    def _problem(self, message: str, *args, once=None, trace=False) -> None:
        if once is not None:
            if once in self._said:
                return
            self._said.add(once)
        self.errors += 1
        logger.error(message, *args, exc_info=trace)

    async def tick(self) -> None:
        try:
            project = self.load_project()
        except ConfigError as exc:
            if str(exc) != self._config_error:
                self._config_error = str(exc)
                self._problem("Конфиг испорчен, проходы пропускаются: %s", exc)
            return
        self._config_error = None
        self.queue.cancel_unauthorized()
        await self._scheduled_posts(project)
        self._approved_actions()
        await self._drain()
        await self._flows(project)

    async def _scheduled_posts(self, project) -> None:
        for post in project.posts:
            now = self.now()
            if now < post.at or self.stop.is_set():
                continue
            try:
                await self._schedule(post, project, now)
            except _STOP_ALL:
                raise
            except Exception as exc:
                self._problem("Пост %s не поставлен в очередь: %s", post.id, exc, once=("post", post.id, str(exc)))

    async def _schedule(self, post, project, now) -> None:
        if row := self.queue.queued_post(post.id):
            saved = None if post.text is not None else self.post_texts.get(post.id)
            if (row.account != post.account or (post.text is not None and row.text != post.text)
                    or (saved and not saved.matches(post))):
                self._need_new_id(post.id)
            return
        if not is_due(post.at, now, timedelta(hours=self.farm.max_late_hours)):
            self._problem("Пост %s опоздал и не будет опубликован.", post.id, once=("late", post.id))
            return
        text = post.text if post.text is not None else await self._generated(post, project)
        if text is not None:
            self.queue.add_post(post, text)

    def _need_new_id(self, post_id: str) -> None:
        self._problem("Пост %s изменен после постановки в очередь и не будет опубликован: нужен новый id.",
                      post_id, once=("new-id", post_id))

    async def _generated(self, post, project) -> str | None:
        """The one text for this id: saved before it is queued, never written twice."""
        if saved := self.post_texts.get(post.id):
            if saved.matches(post):
                return saved.text
            self._need_new_id(post.id)
            return None
        failures, not_before = self._llm_failures.get(post.id, (0, self.now()))
        if failures >= _LLM_ATTEMPTS or self.now() < not_before:
            return None
        recent = self.post_texts.recent(post.account, _RECENT_TEXTS)
        try:
            text = await self.writer.compose(project.prompts[post.prompt_file], post.topic, recent, post.max_chars)
            if problem := check_generated_post(text, post, recent):
                raise SkipItem(problem)
        except SkipItem as exc:
            self._llm_failures[post.id] = (failures + 1, self.now() + _LLM_RETRY)
            last = failures + 1 == _LLM_ATTEMPTS
            self._problem("Текст поста %s не получен (%s).%s", post.id, exc,
                          " Три попытки, пост пропущен." if last else "")
            return None
        self.post_texts.create(SavedText(post.id, post.account, post.prompt_file, post.topic, text, self.now()))
        return text

    def _approved_actions(self) -> None:
        ttl = timedelta(hours=self.farm.approval_ttl_hours)
        try:
            for batch in self.batches.list():
                try:
                    decision = self.batches.decision(batch.id)
                except BrokenDecision as exc:
                    self._problem("%s", exc, once=("decision", batch.id))
                    continue
                if decision is None or is_expired(decision.decided_at, self.now(), ttl):
                    continue
                for n in decision.approved:
                    if action := batch.action(n):
                        self.queue.add_approved(batch, action)
        except ValueError as exc:
            self._problem("Подтвержденное не поставлено в очередь: %s", exc, once=("batches", str(exc)))

    async def _drain(self) -> None:
        for account in self.queue.ready_accounts():
            if self.stop.is_set():
                return
            if account in self._resting and self.now() < self._resting[account]:
                continue
            try:
                await self.queue.drain(account)
            except _STOP_ALL:
                raise
            except AccountStopped as exc:
                self._resting[account] = self.now() + _ACCOUNT_BACKOFF
                self._problem("Аккаунт %s остановлен на 15 минут: %s", account, exc)
            except Exception:
                self._problem("Очередь аккаунта %s прервана.", account, trace=True)

    async def _flows(self, project) -> None:
        max_late = timedelta(hours=self.farm.max_late_hours)
        for name, flow in project.flows.items():
            for slot in due_slots(flow, self.now(), max_late):
                batch = batch_id(name, slot)
                if self.stop.is_set() or batch in self._failed_slots:
                    continue
                try:
                    if not self.batches.exists(batch):
                        for note in (await self.run_flow(name, slot, project)).notes:
                            logger.warning("Пачка %s: %s", batch, clean(note))
                        logger.info("Пачка %s ждет подтверждения: x-farm review %s", batch, batch)
                except _STOP_ALL:
                    raise
                except Exception as exc:
                    self._failed_slots.add(batch)
                    self._problem("Флоу %s не выполнен: %s", name, exc)

    async def serve(self) -> None:
        logger.info("Сервис запущен.")
        while not self.stop.is_set():
            await self.tick()
            with suppress(TimeoutError):
                await asyncio.wait_for(self.stop.wait(), self.farm.poll_seconds)
        logger.info("Сервис остановлен.")
