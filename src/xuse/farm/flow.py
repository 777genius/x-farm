"""The steps of a flow: collect, score, choose, draft, propose."""
import logging
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone

from .domain import LIKE, REPLY, Action, Batch, Post, Scored, check_text, choose, number
from .ports import ActionQueue, Batches, PostReader, SkipItem, Writer
from .spec import Flow, Targets

logger = logging.getLogger(__name__)

SCORE_CHUNK = 10
MAX_SKIPPED_PROFILES = 3


class FlowError(RuntimeError):
    """The flow ended without a batch."""


def batch_id(flow: str, slot: datetime) -> str:
    return f"{flow}-{slot.astimezone(timezone.utc):%Y%m%dT%H%M%SZ}"


@dataclass
class Run:
    """What the steps share: their inputs and the state handed from one to the next."""

    name: str
    flow: Flow
    targets: Targets
    prompts: dict[str, str]
    accounts: list[str]  # every configured account
    own_handles: set[str]
    reader: PostReader
    writer: Writer
    queue: ActionQueue
    batches: Batches
    now: datetime
    slot: datetime
    posts: list[Post] = field(default_factory=list)
    scored: list[Scored] = field(default_factory=list)
    actions: list[Action] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    batch: Batch | None = None


async def _collect(run: Run, step) -> None:
    account = next((item for item in run.flow.accounts if run.queue.can_work(item)), None)
    if account is None:
        raise FlowError("Ни один аккаунт флоу сейчас не может работать.")
    seen = {action.tweet_id for batch in run.batches.list() for action in batch.actions}
    oldest = run.now - timedelta(hours=step.max_age_hours)
    skipped, read, failures = 0, False, []
    try:
        for handle in run.targets.profiles:
            try:
                posts = await run.reader.recent_posts(account, handle, step.posts_per_profile)
            except SkipItem as exc:
                run.notes.append(f"Профиль {handle} пропущен: {exc}")
                failures.append(f"{handle}: {exc}")
                skipped += 1
                if skipped == MAX_SKIPPED_PROFILES:
                    raise FlowError("Три профиля подряд не прочитаны, возможно, изменилась верстка X.") from exc
                continue
            skipped, read = 0, True
            found = len(run.posts)
            for post in posts:
                if (post.created_at < oldest or post.author in run.own_handles or post.tweet_id in seen
                        or any(run.queue.was_used(who, kind, post.tweet_id)
                               for who in run.accounts for kind in (LIKE, REPLY))):
                    continue
                seen.add(post.tweet_id)
                run.posts.append(post)
            logger.info("Профиль %s: прочитано постов %d, новых и свежих %d.",
                        handle, len(posts), len(run.posts) - found)
    finally:
        await run.reader.release(account)
    if not read:
        raise FlowError("Не прочитан ни один профиль: " + "; ".join(failures))


async def _score(run: Run, step) -> None:
    for start in range(0, len(run.posts), SCORE_CHUNK):
        chunk = run.posts[start:start + SCORE_CHUNK]
        try:
            scores = await run.writer.score(run.prompts[step.prompt_file], run.targets.topics, chunk)
        except SkipItem as exc:
            run.notes.append(f"Оценка порции не удалась: {exc}")
            scores = {}
        for post in chunk:
            if post.tweet_id in scores:
                run.scored.append(scores[post.tweet_id])
            else:
                run.notes.append(f"Пост {post.url} без оценки, пропущен.")
    if run.posts and not run.scored:
        raise FlowError("Не оценен ни один пост: проверьте настройки и доступность LLM.")


async def _choose(run: Run, step) -> None:
    ready = [item for item in run.flow.accounts if run.queue.can_work(item)]
    run.notes += [f"Аккаунт {item} сейчас не может работать, ему ничего не назначено."
                  for item in run.flow.accounts if item not in ready]
    threshold = run.flow.step("score").min_score
    wanted = [item for item in run.scored if item.score >= threshold]
    run.actions = choose(wanted, ready, step.max_likes, step.max_replies)


async def _draft(run: Run, step) -> None:
    posts = {post.tweet_id: post for post in run.posts}
    drafted = []
    for action in run.actions:
        if action.kind == REPLY:
            try:
                text = await run.writer.draft(run.prompts[step.prompt_file], run.targets.topics,
                                              posts[action.tweet_id], step.max_chars)
                if problem := check_text(text, step.max_chars, step.allow_links):
                    raise SkipItem(problem)
            except SkipItem as exc:
                run.notes.append(f"Ответ на {action.url} выброшен: {exc}")
                continue
            action = replace(action, text=text)
        drafted.append(action)
    run.actions = drafted


async def _propose(run: Run, step) -> None:
    run.batch = Batch(batch_id(run.name, run.slot), run.name, run.now,
                      number(run.actions, run.flow.accounts), tuple(run.notes))
    run.batches.create(run.batch)


_STEPS = {"collect": _collect, "score": _score, "choose": _choose, "draft": _draft, "propose": _propose}


async def run_flow(run: Run) -> Batch:
    """Nothing is saved before the last step, so an interrupted flow is safe to start again."""
    for step in run.flow.steps:
        await _STEPS[step.type](run, step)
    return run.batch
