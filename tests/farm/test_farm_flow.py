"""Stage 2: a flow over fake pages and a fake LLM produces one batch."""
import pytest

from farm_helpers import FakePool, make_app, tweet
from xuse.browser.errors import BrowserActionError
from xuse.farm.flow import FlowError
from xuse.farm.ports import BrowserStuck
from xuse.mcp.safety import PolicyError
from xuse.farm.adapters.engine import Paced

pytestmark = pytest.mark.asyncio


def feeds(pool):
    pool.browser.feeds = {
        "example_one": [tweet(1), tweet(2), tweet(3, age_hours=100), tweet(4, "example_second")],
        "example_two": [tweet(5, "example_two"), tweet(1)],
    }


async def test_one_batch_for_both_accounts_and_no_post_twice(tmp_path, monkeypatch):
    app = make_app(tmp_path, monkeypatch)
    feeds(app.pool)
    batch = await app.run_flow("daily")
    assert [a.n for a in batch.actions] == list(range(1, len(batch.actions) + 1))
    owners = {}
    for action in batch.actions:
        owners.setdefault(action.tweet_id, set()).add(action.account)
        assert (action.text != "") == (action.kind == "reply")
    assert set(owners) == {"1", "2", "5"}  # not the old post, not our own
    assert all(len(accounts) == 1 for accounts in owners.values())
    assert app.pool.opened == ["main"] and not app.pool.open
    assert app.batches.get(batch.id) == batch
    again = await app.run_flow("daily", slot=app.now().replace(year=2040))
    assert again.actions == ()


async def test_bad_llm_answers_do_not_reach_the_batch(tmp_path, monkeypatch):
    app = make_app(tmp_path, monkeypatch)
    feeds(app.pool)
    app.llm.scores = {"1": {"score": 5}, "2": {"id": "999"}, "5": {"like": False}}
    app.llm.texts = ["x" * 261]
    batch = await app.run_flow("daily")
    assert batch.actions == ()
    assert any("выброшен" in note for note in batch.notes)


@pytest.mark.parametrize("text", ["see https://example.com", "go to example.dev now", "hi\x1b[2J", "  ",
                                  "пример.рф", "evil.comпривет", "site.xn--p1ai", "evil\u3002com", "evil\uff61com"])
async def test_unpublishable_drafts_are_dropped(tmp_path, monkeypatch, text):
    app = make_app(tmp_path, monkeypatch)
    feeds(app.pool)
    app.llm.texts = [text] * 3
    batch = await app.run_flow("daily")
    assert {a.kind for a in batch.actions} == {"like"}


async def test_three_unreadable_profiles_stop_the_flow_and_close_the_profile(tmp_path, monkeypatch):
    app = make_app(tmp_path, monkeypatch)
    app.pool.browser.fail["get_profile_posts"] = BrowserActionError("unsupported_dom")
    path = app.settings.home / "config" / "targets.json"
    path.write_text('{"topics": ["t"], "profiles": ["a", "b", "c", "d"]}')
    with pytest.raises(FlowError):
        await app.run_flow("daily")
    assert len(app.pool.browser.calls) == 3 and not app.pool.open and app.batches.list() == []


async def test_a_flow_that_read_nothing_makes_no_batch(tmp_path, monkeypatch):
    app = make_app(tmp_path, monkeypatch)  # two profiles: below the three-in-a-row limit
    app.pool.browser.fail["get_profile_posts"] = BrowserActionError("unsupported_dom")
    with pytest.raises(FlowError, match="ни один профиль"):
        await app.run_flow("daily")
    assert not app.pool.open and app.batches.list() == []


async def test_a_profile_that_stays_open_stops_everything(tmp_path, monkeypatch):
    pool = FakePool()
    pool.stuck = True
    app = make_app(tmp_path, monkeypatch, pool=pool)
    with pytest.raises(BrowserStuck):
        await app.run_flow("daily")
    assert app.batches.list() == []


async def test_paced_waits_for_spacing_but_never_repeats_a_started_action():
    waits, attempts = [], []

    async def sleep(seconds):
        waits.append(seconds)
        return True

    def refuse(**details):
        async def call():
            attempts.append(1)
            if len(attempts) == 1:
                raise PolicyError("wait", **details)
            return "done"
        return call

    assert await Paced(sleep)(refuse(reason="minute_budget", retry_after_seconds=30)) == "done"
    assert waits == [30]
    for details in ({"reason": "cooldown", "retry_after_seconds": 5, "action_id": "a1"},
                    {"reason": "daily_budget", "retry_after_seconds": 5},
                    {"reason": "cooldown", "retry_after_seconds": 601}):
        attempts.clear()
        with pytest.raises(PolicyError):
            await Paced(sleep)(refuse(**details))
    assert waits == [30]
