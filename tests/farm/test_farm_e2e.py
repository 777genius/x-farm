"""Stage 4: the self-check touches only our own content and cleans up after itself."""
import pytest
from typer.testing import CliRunner

from farm_helpers import FLOW, make_app, make_home
from xuse.browser.errors import BrowserActionError, BrowserBlocked
from xuse.farm import bootstrap, cli
from xuse.farm.adapters.engine import OwnActions


@pytest.fixture
def app(tmp_path, monkeypatch):
    return make_app(tmp_path, monkeypatch, flow={**FLOW, "run_at": []})


async def run(app):
    said = []
    ok = await app.e2e("main", said.append)
    assert not app.pool.open
    return ok, "\n".join(said), [call[1] for call in app.pool.browser.done("post", "like", "reply", "delete_tweet")]


@pytest.mark.asyncio
async def test_full_run_deletes_the_reply_then_the_post(app):
    ok, _, calls = await run(app)
    assert ok and calls == ["post", "like", "reply", "delete_tweet", "delete_tweet"]
    assert app.pool.browser.done("delete_tweet")[0][2].endswith("/status/9002")


@pytest.mark.asyncio
async def test_a_failed_like_still_deletes_the_post(app):
    app.pool.browser.fail["like"] = BrowserActionError("outcome_unknown")
    ok, said, calls = await run(app)
    assert not ok and calls == ["post", "like", "delete_tweet"] and "x-farm resolve main" in said


@pytest.mark.asyncio
async def test_an_unknown_post_deletes_nothing(app):
    app.pool.browser.fail["post"] = BrowserActionError("outcome_unknown")
    ok, said, calls = await run(app)
    assert not ok and calls == ["post"] and "x-farm resolve main" in said


@pytest.mark.asyncio
async def test_a_blocked_account_is_left_alone(app):
    app.pool.browser.fail["like"] = BrowserBlocked("challenge")
    ok, said, calls = await run(app)
    assert not ok and calls == ["post", "like"] and "/status/9001" in said


@pytest.mark.asyncio
async def test_a_foreign_link_is_refused(app):
    own = OwnActions(app.ctx, app.queue, app.reader, app.queue.paced, app.settings.handles)
    for url in ("https://x.com/stranger/status/1", "https://evil.example/example_main/status/1"):
        for call in (own.like("main", url), own.reply("main", url, "hi"), own.delete("main", url, "hi")):
            with pytest.raises(ValueError):
                await call
    assert app.pool.browser.calls == []


def test_without_live_nothing_is_opened(tmp_path, monkeypatch):
    make_home(tmp_path, monkeypatch)
    monkeypatch.setattr(bootstrap, "open_app", lambda **_: pytest.fail("the app must not be assembled"))
    result = CliRunner().invoke(cli.app, ["e2e", "--account", "main"])
    assert result.exit_code == 0 and "--live" in result.output
