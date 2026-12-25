"""A suspension that X reports only in the answers to the page's own requests."""
import asyncio
import json
from contextlib import asynccontextmanager

import pytest

from xuse.browser.errors import BrowserBlocked
from xuse.mcp.browser_bridge import browser_call
from xuse.mcp.safety import PolicyError
from xuse.mcp.server import create_server
from test_messaging_dom import app, native_browser  # noqa: F401

pytestmark = pytest.mark.asyncio(loop_scope="module")
SUSPENDED = {"code": 64, "message": "Your account is suspended and is not permitted to access this feature."}


async def open_home(app, path, answer, *, status=200, method="GET", host="x.com"):
    """Show an ordinary home page whose own request gets the answer."""
    async def respond(route):
        await route.fulfill(status=status, content_type="application/json", body=json.dumps(answer),
                            headers={"access-control-allow-origin": "*"})

    url = f"https://{host}{path}"
    await app.page.route(url, respond)
    app.document("/home", f"<script>fetch({url!r},{{method:{method!r}}})</script>")
    async with app.page.expect_response(url) as answered:
        await app.adapter.navigate("https://x.com/home")
    await (await answered.value).finished()
    await asyncio.sleep(0.2)  # The adapter reads the same answer in its own task.


async def test_the_answer_from_the_api_host_is_noticed(app):
    """The observed live form: a cross-origin POST answered with HTTP 200."""
    path = "/1.1/session/update.json"
    try:
        await open_home(app, path, {"errors": [SUSPENDED]}, method="POST", host="api.x.com")
        with pytest.raises(BrowserBlocked, match="account_suspended"):
            await app.adapter.check_blocked()
    finally:
        app.requests[:] = [item for item in app.requests if item[0] != "api.x.com"]


@pytest.mark.parametrize("path,status,method,answer", [
    ("/i/api/1.1/session/update.json", 200, "GET", {"errors": [SUSPENDED]}),
    ("/i/api/1.1/account/settings.json", 403, "POST", {"errors": [SUSPENDED]}),
    ("/i/api/graphql/id/CreateTweet", 200, "POST", {"data": {}, "errors": [{**SUSPENDED, "path": ["x"]}]}),
])
async def test_suspended_account_stops_everything(app, path, status, method, answer):
    await open_home(app, path, answer, status=status, method=method)
    loaded = len(app.requests)
    for action in (app.adapter.check_blocked(), app.adapter.post("Reviewed post"), app.adapter.get_tweet("https://x.com/a/status/1")):
        with pytest.raises(BrowserBlocked, match="account_suspended") as failure:
            await action
        assert "code 64" in failure.value.detail
    with pytest.raises(BrowserBlocked, match="account_suspended"):
        app.adapter._before_write()
    assert len(app.requests) == loaded


@pytest.mark.parametrize("answer", [
    {"errors": [{"code": 63, "message": "User has been suspended."}]},  # Somebody else's account.
    {"errors": [{"code": 64, "message": "Unrelated"}]},
    {"text": json.dumps(SUSPENDED), "code": "64"},
    ["not an object"],
])
async def test_other_answers_do_not_stop_the_account(app, answer):
    await open_home(app, "/i/api/1.1/session/update.json", answer)
    await app.adapter.check_blocked()


async def test_suspension_pauses_the_account(app, make_config_loader):
    class Pool:
        backend = "playwright"
        idle_timeout_seconds = 600
        opened = 0

        def __init__(self, loader):
            self.loader = loader

        def find_account_dict(self, account):
            return self.loader.get_accounts_config()[0]

        @asynccontextmanager
        async def session(self, account):
            self.opened += 1
            yield app.adapter

    loader = make_config_loader(accounts=[{"account_id": "a"}])
    pool = Pool(loader)
    context = create_server(loader, session_pool=pool).xuse_ctx
    await open_home(app, "/i/api/1.1/session/update.json", {"errors": [SUSPENDED]})
    with pytest.raises(BrowserBlocked, match="account_suspended"):
        await browser_call(context, "a", "post", "Reviewed post", kind="post")
    assert context.safety_store.status("a")["pause"]["reason"] == "account_suspended"
    with pytest.raises(PolicyError, match="paused"):
        await browser_call(context, "a", "get_tweet", "https://x.com/a/status/1")
    assert pool.opened == 1
