"""Stage 3: what runs, what never runs, and what is never repeated."""
import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from farm_helpers import FLOW, SETTINGS, FakeLLM, make_app, write
from xuse.browser.errors import BrowserActionError, BrowserBlocked, SessionError
from xuse.farm.domain import Action, Batch, Decision, Outcome, batch_digest
from xuse.farm.ports import AccountStopped, BrowserStuck

pytestmark = pytest.mark.asyncio
MANUAL = {**FLOW, "run_at": []}


def now():
    return datetime.now(timezone.utc)


@pytest.fixture
def new_app(tmp_path, monkeypatch):
    """Each call is one more process working on the same data home."""
    def build(**options):
        return make_app(tmp_path, monkeypatch, **{"flow": MANUAL, **options})
    return build


def action(n, kind="like", account="main"):
    return Action(n, account, kind, str(n), f"https://x.com/stranger/status/{n}", "stranger", "post", 0.9, "why",
                  f"reply {n}" if kind == "reply" else "")


def propose(app, *actions, approve=None, decided=None):
    batch = Batch(f"daily-20300115T12000{len(app.batches.list())}Z", "daily", now(), actions)
    app.batches.create(batch)
    approve = [a.n for a in actions] if approve is None else approve
    app.batches.decide(Decision(batch.id, batch_digest(batch), tuple(approve), decided or now()))
    return batch


def queue_all(app, batch):
    for item in batch.actions:
        app.queue.add_approved(batch, item)


def writes(app):
    return app.pool.browser.done("like", "reply", "post", "delete_tweet")


def statuses(app):
    return [item.status for item in app.queue.store.list()]


async def test_approved_actions_run_once(new_app):
    app = new_app()
    propose(app, action(1), action(2, "reply"), action(3, account="second"), approve=[1, 2, 3])
    await app.service().tick()
    await new_app().service().tick()
    assert [call[:2] for call in writes(app)] == [("main", "like"), ("main", "reply"), ("second", "like")]
    assert statuses(app) == ["done"] * 3 and app.pool.opened == ["main", "second"] and not app.pool.open


@pytest.mark.parametrize("path", ["drain", "tick"])
@pytest.mark.parametrize("case", ["undecided", "struck", "queue_text", "batch_changed", "expired", "no_batch_id"])
async def test_nothing_unapproved_reaches_x(new_app, case, path):
    app = new_app()
    reply = action(1, "reply")
    if case == "no_batch_id":
        app.queue.store.add(account="main", action="like", dedup_key="like_main_1",
                            payload={"tweet_id": "1", "tweet_url": reply.url})
    elif case == "undecided":
        batch = Batch("daily-20300115T120000Z", "daily", now(), (reply,))
        app.batches.create(batch)
        queue_all(app, batch)
    else:
        batch = propose(app, reply, approve=[] if case == "struck" else None,
                        decided=now() - timedelta(hours=25) if case == "expired" else None)
        queue_all(app, batch)
        if case == "queue_text":
            app.queue.store.list()[0].payload["text"] = "something else"
        if case == "batch_changed":
            file = app.settings.home / "data" / "batches" / f"{batch.id}.json"
            file.write_text(file.read_text().replace("reply 1", "something else"))
    if path == "drain":
        await app.queue.drain("main")
        assert statuses(app) == ["failed"]
    else:
        await app.service().tick()
        assert statuses(app) == ["cancelled"] and not app.pool.opened
    assert writes(app) == []


async def test_unknown_outcome_is_never_repeated(new_app):
    app = new_app()
    propose(app, action(1, "reply"))
    app.pool.browser.fail["reply"] = BrowserActionError("outcome_unknown")
    await app.service().tick()
    assert [row.outcome for row in app.queue.report()] == [Outcome.UNKNOWN]
    second = new_app()
    await second.service().tick()
    [row] = second.queue.report()
    assert row.outcome == Outcome.UNKNOWN and writes(second) == []
    assert (await second.resolve("main", row.action_id, False))["ok"]
    third = new_app()
    await third.service().tick()
    assert [row.outcome for row in third.queue.report()] == [Outcome.NOT_SENT] and writes(third) == []


async def test_restart_never_queues_twice(new_app):
    post = {"id": "p1", "account": "main", "at": now().isoformat(), "text": "Own words"}
    app = new_app(posts=[post])
    batch = propose(app, action(1), action(2))
    app.queue.add_approved(batch, batch.actions[0])  # interrupted before the second
    app.queue.add_post(app.queue.load_posts()[0], "Own words")
    again = new_app()
    await again.service().tick()
    await new_app().service().tick()
    assert sorted(call[1] for call in writes(again)) == ["like", "like", "post"]
    assert len(new_app().queue.store.list()) == 3


@pytest.mark.parametrize("path", ["drain", "tick"])
@pytest.mark.parametrize("change", ["removed", "text", "account", "time", "late", "broken"])
async def test_a_changed_schedule_withdraws_the_queued_post(new_app, change, path):
    post = {"id": "p1", "account": "main", "at": now().isoformat(), "text": "Own words"}
    app = new_app(posts=[post])
    app.queue.add_post(app.queue.load_posts()[0], "Own words")
    changed = {"removed": [], "text": [{**post, "text": "New words"}], "account": [{**post, "account": "second"}],
               "time": [{**post, "at": (now() + timedelta(days=1)).isoformat()}],
               "late": [{**post, "at": (now() - timedelta(hours=3)).isoformat()}], "broken": "[{"}[change]
    write(app.settings.home / "config" / "posts.json", changed)
    if path == "drain":
        await app.queue.drain("main")
    else:
        await app.service().tick()
    assert writes(app) == []


async def test_unresolved_outcomes_stop_the_account(new_app):
    app = new_app(settings={**SETTINGS, "farm": {"max_unknown_outcomes": 1}})
    ledger = app.ctx.safety_store
    ledger.reserve("main", "read")  # a read cut off by a crash does not count
    assert app.queue.can_work("main")
    propose(app, action(1, "reply"), action(2))
    app.pool.browser.fail["reply"] = BrowserActionError("outcome_unknown")
    await app.service().tick()
    assert statuses(app) == ["failed", "pending"] and not app.queue.can_work("main")
    second = new_app()
    assert second.queue.ready_accounts() == []
    await second.service().tick()
    assert not second.pool.opened and statuses(second) == ["failed", "pending"]


@pytest.mark.parametrize("error", [BrowserBlocked("challenge"), SessionError("vpn_required")])
async def test_a_stopped_account_keeps_the_rest_pending(new_app, error):
    app = new_app()
    propose(app, action(1), action(2, "reply"), action(3))
    app.pool.browser.fail["reply"] = error
    service = app.service()
    await service.tick()
    assert statuses(app) == ["done", "failed", "pending"]
    await service.tick()
    assert statuses(app) == ["done", "failed", "pending"]


async def test_failed_session_check_changes_nothing(new_app):
    app = new_app()
    batch = propose(app, action(1))
    queue_all(app, batch)
    app.pool.browser.fail["verify_session"] = SessionError("login_required")
    with pytest.raises(AccountStopped):
        await app.queue.drain("main")
    assert statuses(app) == ["pending"] and not app.pool.open


async def test_exhausted_ledger_budget_opens_no_browser(new_app):
    safety = {**SETTINGS["mcp"]["safety"], "daily_caps": {"like": 0}}
    app = new_app(settings={**SETTINGS, "mcp": {"safety": safety}})
    propose(app, action(1))
    await app.service().tick()
    assert statuses(app) == ["pending"] and not app.pool.opened


async def test_a_stuck_profile_stops_before_the_next_account(new_app):
    app = new_app()
    propose(app, action(1), action(2, account="second"))
    app.pool.stuck = True
    with pytest.raises(BrowserStuck):
        await app.service().tick()
    assert app.pool.opened == ["main"]


async def test_stop_signal_leaves_the_rest_pending(new_app):
    app = new_app()
    propose(app, action(1), action(2))
    original = app.pool.browser.like

    async def like_then_stop(url):
        app.stop.set()
        return await original(url)

    app.pool.browser.like = like_then_stop
    await asyncio.wait_for(app.service().serve(), 30)
    assert statuses(app) == ["done", "pending"]


GENERATE = {"id": "g1", "account": "main", "generate": {"prompt_file": "post.md", "topic": "t"}}


async def test_a_generated_text_is_written_once(new_app, monkeypatch):
    app = new_app(posts=[{**GENERATE, "at": now().isoformat()}])
    monkeypatch.setattr(app.queue, "add_post", lambda *_: (_ for _ in ()).throw(OSError("crash")))
    await app.service().tick()
    saved = app.post_texts.get("g1")
    assert saved and len(app.llm.calls) == 1 and statuses(app) == []
    app = new_app()
    app.pool.browser.fail["post"] = BrowserActionError("outcome_unknown")
    await app.service().tick()
    await new_app().service().tick()
    assert app.llm.calls == [] and [item.payload["text"] for item in app.queue.store.list()] == [saved.text]
    assert writes(app) == [("main", "post", saved.text)]


@pytest.mark.parametrize("bad", ["", "x" * 261, "read example.com", "hello @someone", "  earlier   WORDS "])
async def test_a_bad_generated_post_is_dropped_after_three_tries(new_app, bad):
    llm = FakeLLM()
    llm.texts = [bad] * 5
    app = new_app(llm=llm, posts=[{**GENERATE, "at": now().isoformat()}])
    write(app.settings.home / "data" / "post_texts" / "old.json", json.dumps({
        "post_id": "old", "account": "main", "prompt_file": "post.md", "topic": None,
        "text": "Earlier words", "created_at": now().isoformat()}))
    service, start = app.service(), now()
    for minutes in (0, 1, 6, 12, 18, 24):
        service.now = lambda: start + timedelta(minutes=minutes)
        await service.tick()
    assert len(llm.calls) == 3 and app.post_texts.get("g1") is None and statuses(app) == []


async def test_a_due_slot_makes_one_batch(new_app):
    app = new_app(flow={**FLOW, "run_at": [f"{now():%H:%M}"]})
    service = app.service()
    await service.tick()
    await service.tick()
    await new_app().service().tick()
    assert len(app.batches.list()) == 1


async def test_resume_probes_the_account_and_closes_its_profile(new_app):
    app = new_app()
    app.ctx.safety_store.pause("main", "challenge")
    assert not app.queue.can_work("main")
    assert (await app.resume("main"))["ok"]
    assert app.queue.can_work("main") and not app.pool.open


async def test_a_partial_daily_caps_block_keeps_every_limit(new_app):
    """The engine must use the completed limits, not the author's tolerant reading of the block."""
    app = new_app(settings={**SETTINGS, "queue": {**SETTINGS["queue"], "daily_caps": {"like": 1}}})
    propose(app, action(1), action(2), action(3, "reply"))
    await app.service().tick()
    assert statuses(app) == ["done", "pending", "done"]
    assert app.queue._runner_config("main").daily_caps["post"] == 5


async def test_a_refusal_by_x_leaves_the_rest_pending(new_app):
    app = new_app()
    propose(app, action(1), action(2), action(3))
    app.pool.browser.fail["like"] = BrowserActionError("rejected_by_x")
    service = app.service()
    await service.tick()
    await service.tick()  # the account rests before the next try
    assert statuses(app) == ["failed", "pending", "pending"] and len(writes(app)) == 1
