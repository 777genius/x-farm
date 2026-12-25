"""Engagement writes are confirmed by X's answer to their request, not by the button."""
import asyncio
import json

import pytest

from xuse.browser.confirmation import ServerConfirmationMixin, follow_user_id
from xuse.browser.errors import BrowserActionError, BrowserBlocked
from xuse.mcp.browser_bridge import browser_call
from xuse.mcp.server import create_server
from test_messaging_dom import app, native_browser  # noqa: F401
from test_modern_follow_dom import profile
from test_modern_post_dom import focal, modern

pytestmark = pytest.mark.asyncio(loop_scope="module")

# Read at import, before the suite switches it off for the pages without requests.
PRODUCTION_DEFAULT = ServerConfirmationMixin.confirm_by_response
URL = "https://x.com/alice/status/123"
# The new client calls the API host; the older one stays on x.com.
GRAPHQL = "https://api.x.com/graphql/qid/"
FRIENDSHIPS = "https://api.x.com/1.1/friendships/"
CORS = {"access-control-allow-origin": "https://x.com", "access-control-allow-credentials": "true",
        "access-control-allow-headers": "content-type", "access-control-expose-headers": "x-tfe-auth-result-code"}
# method: (control before, control after, operation, id variable), as the new client names them.
POSTS = {
    "like": ("like", "unlike", "FavoriteTweet", "tweetId"),
    "unlike_tweet": ("unlike", "like", "likeButtonControlUnfavoriteMutation", "tweetId"),
    "retweet": ("retweet", "unretweet", "CreateRetweet", "tweetId"),
    "undo_retweet": ("unretweet", "retweet", "retweetButtonUnretweetMutation", "tweetId"),
    "bookmark_tweet": ("bookmark", "removeBookmark", "BookmarkAdd", "tweetId"),
    "remove_bookmark": ("removeBookmark", "bookmark", "BookmarkDelete", "tweetId"),
}
OLDER = {
    "like": ("FavoriteTweet", "tweet_id"), "unlike_tweet": ("UnfavoriteTweet", "tweet_id"),
    "retweet": ("CreateRetweet", "tweet_id"), "undo_retweet": ("DeleteRetweet", "source_tweet_id"),
    "bookmark_tweet": ("CreateBookmark", "tweet_id"), "remove_bookmark": ("DeleteBookmark", "tweet_id"),
}
PROFILES = {"follow": ("follow", "unfollow", "create"), "unfollow_profile": ("unfollow", "follow", "destroy")}
WRITES = [*POSTS, *PROFILES]


def send(path, body, content_type="application/json"):
    """The page's own request; a refusal in the answer puts the button back, as on X."""
    return (f"fetch({json.dumps(path)},{{method:'POST',credentials:'include',headers:{{'content-type':{json.dumps(content_type)}}},"
            f"body:{json.dumps(body)}}})")


def post_page(method, *, target="123", request=True, flips=True, shape=None, redraws=False):
    before, after, operation, field = POSTS[method]
    operation, field = shape or (operation, field)
    path = ("/i/api/graphql/qid/" if shape else GRAPHQL) + operation
    call = send(path, json.dumps({"queryId": "qid", "variables": {field: target}})) if request else ""
    flip = f"document.querySelector('article button').dataset.testid='{after if flips else before}';{call}"
    if redraws:
        flip = f"document.querySelector('article').remove();{call}"
    control = f'<button data-testid="{before}" onclick="{html_attribute(flip)}">Control</button>'
    menu = ""
    if method in ("retweet", "undo_retweet"):
        confirm = "retweetConfirm" if method == "retweet" else "unretweetConfirm"
        control = (f'<button data-testid="{before}" '
                   f'onclick="document.querySelector(\'#confirm\').hidden=false">Repost</button>')
        menu = f'<button hidden id="confirm" data-testid="{confirm}" onclick="{html_attribute(flip)}">Confirm</button>'
    return (f'<article data-testid="tweet"><a href="/alice/status/123"><time>Now</time></a>'
            f'<div data-testid="tweetText">Post</div>{control}</article>{menu}')


def profile_page(method, *, target="77", request=True, flips=True):
    before, after, operation = PROFILES[method]
    call = send(FRIENDSHIPS + operation + ".json", "user_id=" + target,
                "application/x-www-form-urlencoded") if request else ""
    flip = f"document.querySelector('[data-testid^=\"77-\"]').dataset.testid='77-{after if flips else before}';{call}"
    dialog = ""
    if method == "unfollow_profile":
        click = "document.querySelector('[role=dialog]').hidden=false"
        dialog = (f'<div role="dialog" hidden>Unfollow @alice?<button data-testid="confirmationSheetConfirm" '
                  f'onclick="{html_attribute(flip)};this.parentElement.hidden=true">Unfollow</button></div>')
    else:
        click = flip
    return (f'<div><div data-testid="UserName">@alice</div>'
            f'<button data-testid="77-{before}" onclick="{html_attribute(click)}">Button</button></div>{dialog}')


def html_attribute(script):
    return script.replace("&", "&amp;").replace('"', "&quot;")


async def serve(app, *answers):
    """Answer the page's API requests in turn, the last answer repeating; returns what arrived."""
    seen = []

    async def respond(route):
        if route.request.method == "OPTIONS":
            await route.fulfill(status=204, headers=CORS)
            return
        answer = answers[min(len(seen), len(answers) - 1)]
        seen.append(route.request.url)
        if answer is None:
            return  # Never answered.
        if answer == "abort":
            await route.abort()
            return
        status, body, *extra = answer
        await route.fulfill(status=status, content_type="application/json", body=json.dumps(body),
                            headers={**CORS, **(extra[0] if extra else {})})

    await app.page.route("https://x.com/i/api/**", respond)
    await app.page.route("https://api.x.com/**", respond)
    return seen


def success(method):
    return 200, ({"data": {"done": "Done"}} if method in POSTS else {"screen_name": "Alice", "id_str": "77"})


def prepare(app, method, **options):
    app.adapter.confirm_by_response = True
    app.adapter.action_confirmation_timeout_ms = 1500
    if method in POSTS:
        app.document("/alice/status/123", post_page(method, **options))
    else:
        app.document("/alice", profile_page(method, **options))
    argument = URL if method in POSTS else "alice"
    return lambda: getattr(app.adapter, method)(argument)


async def test_confirmation_by_response_is_the_default():
    assert PRODUCTION_DEFAULT is True
    assert follow_user_id("123-unfollow") == "123" and follow_user_id("follow") is None


@pytest.mark.parametrize("method", WRITES)
async def test_a_successful_answer_confirms(app, method):
    seen = await serve(app, success(method))
    result = await prepare(app, method)()
    assert result["status"] == "confirmed" and len(seen) == 1


@pytest.mark.parametrize("method", POSTS)
async def test_a_card_which_x_redraws_does_not_undo_the_answer(app, method):
    seen = await serve(app, success(method))
    action = prepare(app, method, redraws=True)
    app.adapter.action_confirmation_timeout_ms = 30000
    result = await asyncio.wait_for(action(), 8)  # No wait for a button.
    assert result["status"] == "confirmed" and result["evidence"]["observed"] == "server_answer"
    assert len(seen) == 1


async def test_a_redrawn_card_without_an_answer_stays_unknown(app):
    seen = await serve(app, "abort")
    with pytest.raises(BrowserActionError, match="outcome_unknown") as failure:
        await prepare(app, "like", redraws=True)()
    assert "was sent" in failure.value.detail and len(seen) == 1


@pytest.mark.parametrize("method", POSTS)
async def test_the_older_clients_requests_confirm_too(app, method):
    seen = await serve(app, success(method))
    result = await prepare(app, method, shape=OLDER[method])()
    assert result["status"] == "confirmed" and len(seen) == 1


@pytest.mark.parametrize("first", [
    (403, {"errors": [{"code": 353}]}),
    (401, {}, {"x-tfe-auth-result-code": "3071"}),
], ids=["csrf", "session-binding"])
async def test_the_answer_to_the_clients_resend_decides(app, first):
    seen = await serve(app, first, success("like"))
    action = prepare(app, "like")
    app.documents["/alice/status/123"] += (
        "<script>const real = fetch; window.fetch = (...a) => real(...a).then(r => r.ok ? r : real(...a))</script>")
    assert (await action())["status"] == "confirmed"
    assert len(seen) == 2


@pytest.mark.parametrize("method", WRITES)
async def test_an_error_in_the_answer_is_a_refusal(app, method):
    seen = await serve(app, (200, {"errors": [{"code": 139, "message": "private words"}]}))
    with pytest.raises(BrowserActionError) as failure:
        await prepare(app, method)()
    assert failure.value.reason == "rejected_by_x" and "139" in failure.value.detail
    assert "private words" not in failure.value.detail + str(failure.value)
    assert len(seen) == 1


@pytest.mark.parametrize("method", WRITES)
async def test_a_cancelled_request_is_unknown_and_not_repeated(app, method):
    seen = await serve(app, "abort")
    with pytest.raises(BrowserActionError, match="outcome_unknown") as failure:
        await prepare(app, method)()
    assert "was sent" in failure.value.detail and len(seen) == 1


@pytest.mark.parametrize("method", WRITES)
async def test_a_request_for_another_target_proves_nothing(app, method):
    seen = await serve(app, success(method))
    with pytest.raises(BrowserActionError, match="outcome_unknown") as failure:
        await prepare(app, method, target="999")()
    assert "No request" in failure.value.detail and len(seen) == 1


@pytest.mark.parametrize("method", WRITES)
async def test_a_changed_button_without_a_request_is_not_confirmed(app, method):
    seen = await serve(app, success(method))
    with pytest.raises(BrowserActionError, match="outcome_unknown"):
        await prepare(app, method, request=False)()
    assert not seen


@pytest.mark.parametrize("answer", [None, (503, {}), (200, {"data": {}}),
                                    (200, {"data": {"done": "Done"}, "errors": [{"code": 1}]})],
                         ids=["silent", "server-error", "empty", "partial"])
async def test_an_undecided_answer_is_unknown(app, answer):
    seen = await serve(app, answer)
    with pytest.raises(BrowserActionError, match="outcome_unknown"):
        await prepare(app, "like")()
    assert len(seen) == 1


async def test_a_follow_answer_about_another_account_is_unknown(app):
    await serve(app, (200, {"screen_name": "bob"}))
    with pytest.raises(BrowserActionError, match="outcome_unknown"):
        await prepare(app, "follow")()


@pytest.mark.parametrize("answer,reason", [
    ((429, {}), "rate_limited"),
    ((200, {"errors": [{"code": 226}]}), "challenge"),
])
async def test_an_answer_about_the_account_stops_it(app, answer, reason):
    await serve(app, answer)
    with pytest.raises(BrowserBlocked, match=reason):
        await prepare(app, "like")()


@pytest.mark.parametrize("method", ["like", "follow"])
async def test_a_button_that_never_changes_reports_the_refusal(app, method):
    """The old button checks fail first; the refusal still wins over "unknown"."""
    await serve(app, (403, {"errors": [{"code": 1}]}))
    action = prepare(app, method, flips=False)
    with pytest.raises(BrowserActionError, match="rejected_by_x"):
        await asyncio.wait_for(action(), 30)


async def test_the_new_layout_like_waits_for_the_answer(app):
    app.adapter.confirm_by_response = True
    app.adapter.action_confirmation_timeout_ms = 1500
    seen = await serve(app, "abort")
    request = send(GRAPHQL + "FavoriteTweet", json.dumps({"variables": {"tweetId": "123"}}))
    modern(app, "/alice/status/123", focal("123", "alice").replace(
        "this.setAttribute(", html_attribute(request) + ";this.setAttribute("))
    with pytest.raises(BrowserActionError, match="outcome_unknown"):
        await app.adapter.like(URL)
    assert len(seen) == 1


@pytest.mark.parametrize("following", [False, True])
async def test_the_new_layout_follow_is_confirmed_by_the_answer(app, following):
    app.adapter.confirm_by_response = True
    operation = "destroy" if following else "create"
    seen = await serve(app, (200, {"screen_name": "Target"}))
    profile(app, following=following)
    request = send(FRIENDSHIPS + operation + ".json", "user_id=5", "application/x-www-form-urlencoded")
    app.documents["/target"] = app.documents["/target"].replace(
        "function draw(following) {", f"function draw(following) {{ if (root.dataset.sendClicks) {request};")
    action = app.adapter.unfollow_profile if following else app.adapter.follow
    assert (await action("target"))["status"] == "confirmed"
    assert len(seen) == 1


async def test_a_refused_like_is_recorded_as_failed(app, make_config_loader):
    class Pool:
        backend = "playwright"
        idle_timeout_seconds = 600

        def __init__(self, loader):
            self.loader = loader

        def find_account_dict(self, account):
            return self.loader.get_accounts_config()[0]

        def session(self, account):
            class Session:
                async def __aenter__(_):
                    return app.adapter

                async def __aexit__(*_):
                    return False

            return Session()

    loader = make_config_loader(accounts=[{"account_id": "a"}])
    context = create_server(loader, session_pool=Pool(loader)).xuse_ctx
    await serve(app, (200, {"errors": [{"code": 139}]}))
    prepare(app, "like")
    with pytest.raises(BrowserActionError, match="rejected_by_x"):
        await browser_call(context, "a", "like", URL, kind="like")
    assert not context.safety_store.status("a")["uncertain_actions"]
