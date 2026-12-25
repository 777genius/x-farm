"""The whole flow against the local stub over HTTP; its texts never reach X."""
import threading
from datetime import datetime, timezone

import pytest

from xuse.farm import domain, stub_llm
from xuse.farm.ports import AccountStopped

from farm_helpers import SETTINGS, make_app, tweet


def now():
    return datetime.now(timezone.utc)


@pytest.fixture
def stub():
    server = stub_llm.server(0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


@pytest.fixture
def farm(tmp_path, monkeypatch, stub):
    for name in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_MODEL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    llm = {"base_url": f"http://127.0.0.1:{stub.server_address[1]}/v1", "api_key": "stub", "model": "stub"}
    posts = [{"id": "p1", "account": "main", "at": now().isoformat(),
              "generate": {"prompt_file": "post.md", "topic": "testing"}}]
    app = make_app(tmp_path, monkeypatch, settings={**SETTINGS, "llm": llm}, posts=posts)
    app.ctx.llm_service = None  # the real client, talking to the stub over HTTP
    app.pool.browser.feeds = {"example_one": [tweet(1)]}
    return app, app.pool.browser


def test_the_stub_listens_locally_only(stub):
    assert stub.server_address[0] == "127.0.0.1"


@pytest.mark.asyncio
async def test_the_flow_runs_on_the_stub_and_its_texts_stay_here(farm):
    app, browser = farm
    batch = await app.run_flow("daily")
    replies = [action for action in batch.actions if action.kind == domain.REPLY]
    assert replies and all(action.text.startswith(domain.STUB_MARK) for action in replies)
    app.batches.decide(domain.Decision(batch.id, domain.batch_digest(batch),
                                       tuple(action.n for action in batch.actions), now()))

    await app.service().tick()

    assert browser.done("like")
    assert not browser.done("reply", "post")
    refused = [row for row in app.queue.report() if domain.is_stub(row.text)]
    assert {row.kind for row in refused} == {domain.REPLY, domain.POST}
    assert all(row.status == "cancelled" and row.outcome == domain.Outcome.NOT_SENT for row in refused)


@pytest.mark.asyncio
async def test_a_stub_text_queued_by_other_means_is_not_authorized(farm):
    app, browser = farm
    post = domain.ScheduledPost("p2", "main", now(), "[stub] by hand")
    item = app.ctx.queue_store.add(account="main", action="post",
                                   payload={"schedule_id": "p2", "text": post.text}, dedup_key="farm_post_main_p2")
    app.queue.load_posts = lambda: [post]
    assert not app.queue.authorize(item)


@pytest.mark.asyncio
async def test_own_actions_refuse_a_stub_text(farm):
    app, browser = farm
    from xuse.farm.adapters.engine import OwnActions
    own = OwnActions(app.ctx, app.queue, app.reader, app.queue.paced, app.settings.handles)
    with pytest.raises(AccountStopped):
        await own.post("main", "[STUB] text")
    with pytest.raises(AccountStopped):
        await own.reply("main", "https://x.com/example_main/status/1", "[STUB] text")
    assert not browser.calls
