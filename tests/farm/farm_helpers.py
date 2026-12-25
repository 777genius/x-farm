"""A temporary data home with fictional accounts, prompts and a flow."""
import json
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

from xuse.models import ScrapedTweet

NOW = datetime(2030, 1, 15, 12, 0, tzinfo=timezone.utc)
ACCOUNTS = [
    {"account_id": "main", "profile_id": "profile-main", "self_handles": ["example_main"]},
    {"account_id": "second", "profile_id": "profile-second", "self_handles": ["example_second"]},
]
SETTINGS = {
    "queue": {"min_delay_seconds": 0, "max_delay_seconds": 0},
    "mcp": {"safety": {"read_interval_seconds": 0, "write_interval_seconds": 0, "max_actions_per_minute": 1000}},
}
FLOW = {
    "accounts": ["main", "second"],
    "run_at": ["12:00"],
    "timezone": "UTC",
    "steps": [
        {"type": "collect", "posts_per_profile": 5, "max_age_hours": 48},
        {"type": "score", "prompt_file": "score.md", "min_score": 0.6},
        {"type": "choose", "max_likes": 2, "max_replies": 1},
        {"type": "draft", "prompt_file": "reply.md", "max_chars": 260},
        {"type": "propose"},
    ],
}


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
    return path


def make_home(tmp_path, monkeypatch, *, settings=SETTINGS, accounts=ACCOUNTS, flow=FLOW, posts=None):
    from xuse.core import config_loader
    home = tmp_path.resolve() / "farm-home"
    config = home / "config"
    write(config / "settings.json", settings)
    write(config / "accounts.json", accounts)
    write(config / "targets.json", {"topics": ["first topic"], "profiles": ["example_one", "@Example_Two"]})
    write(config / "flows" / "daily.json", flow)
    for name in ("score.md", "reply.md", "post.md"):
        write(config / "prompts" / name, f"Instructions from {name}")
    if posts is not None:
        write(config / "posts.json", posts)
    monkeypatch.setenv("X_USE_HOME", str(home))
    monkeypatch.setattr(config_loader, "PROJECT_ROOT", home)
    return home


def hours(value):
    return timedelta(hours=value)


class FakeBrowser:
    """The signed-in page of whichever account is open. `fail` maps an operation to an error."""

    def __init__(self):
        self.calls, self.fail, self.feeds = [], {}, {}
        self.account = None
        self.action_validator = None
        self.sent = 0

    def _run(self, *call):
        self.calls.append((self.account, *call))
        error = self.fail.get(call[0])
        if error:
            raise error

    async def verify_session(self):
        self._run("verify_session")
        return {"success": True}

    async def get_profile_posts(self, handle, feed, limit):
        self._run("get_profile_posts", handle)
        return {"handle": handle, "posts": self.feeds.get(handle, [])[:limit]}

    async def like(self, url):
        self._run("like", url)
        return {"success": True, "evidence": {}}

    async def reply(self, url, text, **_):
        self._run("reply", url, text)
        return self._created()

    async def post(self, text, **_):
        self._run("post", text)
        return self._created()

    async def delete_tweet(self, url, text):
        self._run("delete_tweet", url, text)
        return {"success": True, "evidence": {}}

    def _created(self):
        self.sent += 1
        own = next(item["self_handles"][0] for item in ACCOUNTS if item["account_id"] == self.account)
        return {"success": True, "evidence": {"tweet_url": f"https://x.com/{own}/status/{9000 + self.sent}"}}

    def done(self, *operations):
        return [call for call in self.calls if call[1] in operations]


class FakePool:
    backend = "playwright"
    idle_timeout_seconds = 600
    active_accounts = ()

    def __init__(self):
        self.browser = FakeBrowser()
        self.open, self.opened, self.stuck = set(), [], False

    def find_account_dict(self, account):
        return next(raw for raw in self.loader.get_accounts_config() if raw["account_id"] == account)

    def entry_for(self, account):
        return None

    @asynccontextmanager
    async def session(self, account):
        assert not self.open - {account}, "two profiles are open at once"
        if account not in self.open:
            self.open.add(account)
            self.opened.append(account)
        self.browser.account = account
        yield self.browser

    async def close(self, account):
        if not self.stuck:
            self.open.discard(account)

    async def close_all(self):
        self.open.clear()


class FakeLLM:
    """Scores every post as worth a like and a reply unless told otherwise."""

    client = object()

    def __init__(self):
        self.calls, self.scores, self.texts = [], {}, []

    async def generate_structured(self, task, schema, **options):
        data = json.loads(task.rsplit("\n", 1)[1])
        kind = "scores" if "scores" in schema else "text"
        self.calls.append((kind, data))
        if kind == "text":
            return {"text": self.texts.pop(0) if self.texts else f"Fresh thought {len(self.calls)}"}, None
        default = {"score": 0.9, "like": True, "reply": True, "reason": "on topic"}
        return {"scores": [{"id": post["id"], **default, **self.scores.get(post["id"], {})}
                           for post in data["posts"]]}, None


class FakeMetrics:
    def __init__(self, account):
        pass

    def log_event(self, *args):
        pass

    increment = log_event


def tweet(tweet_id, handle="example_one", *, age_hours=1, text=None):
    return ScrapedTweet(tweet_id=str(tweet_id), tweet_url=f"https://x.com/{handle}/status/{tweet_id}",
                        user_handle="@" + handle, text_content=text or f"Post {tweet_id}",
                        created_at=datetime.now(timezone.utc) - timedelta(hours=age_hours))


def make_app(tmp_path, monkeypatch, *, pool=None, llm=None, **home):
    """The real farm, queue, ledger and server around a fake browser pool and a fake LLM."""
    from xuse.farm import bootstrap
    from xuse.farm.adapters.config_files import load_settings
    from xuse.utils.file_handler import FileHandler

    root = tmp_path.resolve() / "farm-home"
    if not root.exists():
        make_home(tmp_path, monkeypatch, **home)
    pool = pool or FakePool()
    waits = []

    async def sleep(seconds):
        waits.append(seconds)
        return True

    settings = load_settings(root)
    pool.loader = settings.loader
    app = bootstrap.build_app(settings, pool, lambda: len(pool.open), sleep=sleep)
    app.ctx.llm_service = llm or FakeLLM()
    app.ctx.metrics_factory = FakeMetrics
    app.ctx.file_handler = FileHandler(app.settings.loader)
    app.ctx.file_handler.processed_tweets_file_path = root / "processed.csv"
    app.pool, app.llm, app.waits = pool, app.ctx.llm_service, waits
    return app
