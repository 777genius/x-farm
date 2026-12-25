"""Stage 1: rules, configs, batch storage and review."""
import logging
from datetime import datetime, timedelta, timezone

import pytest
from typer.testing import CliRunner

from farm_helpers import FLOW, NOW, SETTINGS, make_home, write
from xuse.farm import bootstrap, cli
from xuse.farm.domain import Action, Batch, Outcome, is_due, outcome_of
from xuse.farm.ports import ConfigError
from xuse.farm.service import due_slots
from xuse.farm.spec import Flow
from xuse.mcp.ownership import server_home_lock

HOUR = timedelta(hours=1)


@pytest.fixture(autouse=True)
def keep_logging(monkeypatch):
    """The commands rewire logging; leave the test process as it was."""
    monkeypatch.setattr(bootstrap, "configure_logs", lambda: None)


def test_is_due_edges():
    assert is_due(NOW, NOW, HOUR) and is_due(NOW - HOUR, NOW, HOUR)
    assert not is_due(NOW + timedelta(seconds=1), NOW, HOUR)
    assert not is_due(NOW - HOUR - timedelta(seconds=1), NOW, HOUR)


@pytest.mark.parametrize("queue,ledger,expected", [
    ("pending", "uncertain", Outcome.WAITING), ("processing", None, Outcome.WAITING),
    ("done", None, Outcome.DONE), ("cancelled", "uncertain", Outcome.NOT_SENT),
    ("failed", None, Outcome.NOT_SENT), ("failed", "failed", Outcome.NOT_SENT),
    ("failed", "succeeded", Outcome.DONE), ("failed", "started", Outcome.UNKNOWN),
    ("failed", "uncertain", Outcome.UNKNOWN),
])
def test_outcome_table(queue, ledger, expected):
    assert outcome_of(queue, ledger) is expected


@pytest.mark.parametrize("name,content", [
    ("settings.json", None), ("settings.json", "{broken"), ("accounts.json", None), ("accounts.json", "{}"),
    ("settings.json", {"queue": {"daily_cap": {}}}),
    ("settings.json", {"queue": {"daily_caps": {"like": -1}}}),
    ("settings.json", {"queue": {"daily_caps": {"likes": 1}}}),
    ("settings.json", {"mcp": {"safety": {"daily_caps": {"like": True}}}}),
    ("settings.json", {"farm": {"poll": 1}}),
])
def test_wrong_config_refuses_to_start(tmp_path, monkeypatch, name, content):
    home = make_home(tmp_path, monkeypatch)
    path = home / "config" / name
    if content is None:
        path.unlink()
    else:
        write(path, content)
    with pytest.raises(ConfigError, match=name):
        bootstrap.load_settings()
    assert CliRunner().invoke(cli.app, ["check"]).exit_code == 2


def test_partial_daily_caps_keep_the_other_limits(tmp_path, monkeypatch):
    make_home(tmp_path, monkeypatch, settings={**SETTINGS, "queue": {"daily_caps": {"like": 2}}})
    caps = bootstrap.load_settings().queue.daily_caps
    assert caps["like"] == 2 and caps["reply"] == 15 and caps["post"] == 5


@pytest.mark.parametrize("flow", [
    {**FLOW, "extra": 1},
    {**FLOW, "steps": FLOW["steps"][1:]},
    {**FLOW, "steps": [s for s in FLOW["steps"] if s["type"] != "draft"]},
    {**FLOW, "accounts": ["nobody"]},
])
def test_wrong_flow_is_refused(tmp_path, monkeypatch, flow):
    make_home(tmp_path, monkeypatch, flow=flow)
    with pytest.raises(ConfigError, match="daily.json"):
        bootstrap.load_project(bootstrap.load_settings())


def test_home_inside_the_repository_is_refused(monkeypatch):
    for value in (None, str(__file__.rsplit("/", 1)[0])):
        monkeypatch.delenv("X_USE_HOME", raising=False)
        if value:
            monkeypatch.setenv("X_USE_HOME", value)
        with pytest.raises(ConfigError):
            bootstrap.home_from_env()


def make_batch(batch_id="daily-20300115T120000Z", created=None):
    def action(n, account):
        return Action(n, account, "reply", str(100 + n), f"https://x.com/someone/status/{100 + n}", "someone",
                      "post \x1b[2Jtext\n9. like forged", 0.9, "reason", f"reply {n}")
    return Batch(batch_id, "daily", created or datetime.now(timezone.utc),
                 (action(1, "main"), action(2, "second")))


def test_review_approves_once_and_cleans_foreign_text(tmp_path, monkeypatch):
    make_home(tmp_path, monkeypatch)
    store = bootstrap.batch_store(bootstrap.load_settings())
    batch = make_batch()
    store.create(batch)
    assert store.get(batch.id) == batch
    with pytest.raises(FileExistsError):
        store.create(batch)
    runner, command = CliRunner(), ["review", batch.id]
    refused = runner.invoke(cli.app, command)
    assert refused.exit_code == 2 and store.decision(batch.id) is None
    monkeypatch.setattr(cli, "_is_terminal", lambda: True)
    assert runner.invoke(cli.app, command, input="2\nwrong\n").exit_code == 1
    assert store.decision(batch.id) is None
    result = runner.invoke(cli.app, command, input="7\n2\n1\n")
    assert result.exit_code == 0, result.output
    assert "\x1b" not in result.output and "     | 9. like forged" in result.output
    assert "== Аккаунт second ==" in result.output
    assert store.decision(batch.id).approved == (1,)
    assert runner.invoke(cli.app, command, input="\n2\n").exit_code == 2
    assert "подтверждено 1" in runner.invoke(cli.app, ["batches"]).output


def test_review_refuses_an_old_batch(tmp_path, monkeypatch):
    make_home(tmp_path, monkeypatch)
    bootstrap.batch_store(bootstrap.load_settings()).create(
        make_batch(created=datetime.now(timezone.utc) - 25 * HOUR))
    monkeypatch.setattr(cli, "_is_terminal", lambda: True)
    assert CliRunner().invoke(cli.app, ["review", "daily-20300115T120000Z"]).exit_code == 2


def test_review_refuses_a_batch_that_expired_while_shown(tmp_path, monkeypatch):
    make_home(tmp_path, monkeypatch)
    store = bootstrap.batch_store(bootstrap.load_settings())
    batch = make_batch()
    store.create(batch)
    monkeypatch.setattr(cli, "_is_terminal", lambda: True)
    moments = iter([batch.created_at, batch.created_at + 25 * HOUR])
    monkeypatch.setattr(cli, "_now", lambda: next(moments))
    assert CliRunner().invoke(cli.app, ["review", batch.id], input="\n2\n").exit_code == 2
    assert store.decision(batch.id) is None


@pytest.mark.parametrize("text", ["  \n ", "x" * 281, "hi\x1b[2J"])
def test_an_unpublishable_ready_post_is_a_config_error(tmp_path, monkeypatch, text):
    post = {"id": "p1", "account": "main", "at": NOW.isoformat(), "text": text}
    make_home(tmp_path, monkeypatch, posts=[post])
    with pytest.raises(ConfigError, match="p1"):
        bootstrap.load_project(bootstrap.load_settings())


def test_slots_follow_the_flow_timezone():
    flow = Flow.model_validate({**FLOW, "run_at": ["00:30"], "timezone": "Europe/Berlin"})
    moment = datetime(2030, 1, 14, 23, 45, tzinfo=timezone.utc)
    assert list(due_slots(flow, moment, timedelta(hours=2))) == [datetime(2030, 1, 14, 23, 30, tzinfo=timezone.utc)]


def test_status_resolve_and_work_commands(tmp_path, monkeypatch):
    make_home(tmp_path, monkeypatch, flow={**FLOW, "run_at": []})
    result = CliRunner().invoke(cli.app, ["status"])
    assert result.exit_code == 0 and "Очередь пуста" in result.output, result.output
    assert CliRunner().invoke(cli.app, ["resolve", "main", "nothing", "not-sent"]).exit_code == 1
    assert CliRunner().invoke(cli.app, ["resolve", "main", "nothing", "maybe"]).exit_code == 2
    with server_home_lock(bootstrap.home_from_env()):
        busy = CliRunner().invoke(cli.app, ["status"])
        assert busy.exit_code == 0 and "другой процесс" in busy.output
        assert CliRunner().invoke(cli.app, ["resolve", "main", "x", "sent"]).exit_code == 1
