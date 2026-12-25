"""Signed-in views of X's modern web app that have no primaryColumn hook.

Markup mirrors live signed-in captures of December 2026 with names, ids and
text replaced. Rows of the notifications tab were not available to capture.
"""
import pytest

from xuse.browser.errors import BrowserActionError
from test_messaging_dom import app, native_browser  # noqa: F401
from test_modern_post_dom import _PROFILE, card, modern

pytestmark = pytest.mark.asyncio(loop_scope="module")


def tab(label, href, selected):
    return f'''<a role="tab" tabindex="{0 if selected else -1}" aria-selected="{str(selected).lower()}" href="{href}">
      <span><span aria-hidden="true" style="visibility:hidden">{label}</span><span><span>{label}</span></span></span>
      <span aria-hidden="true" data-tab-underline="true"></span></a>'''


def person(handle, *, label=None, bio="", badge="", key="user"):
    return f'''<li data-index="0" data-key="{key}-{handle}"><div id="_R_{handle}_" role="link" tabindex="0" data-href="/{handle}">
      <a aria-hidden="true" href="/{handle}" tabindex="-1"></a><div><a href="/{handle}"><img alt=""></a><div><div>
        <span><a href="/{handle}"><div dir="auto">Name of {handle}</div></a>
          <span aria-label="Verified account" role="button" tabindex="0"></span>{badge}</span>
        <a tabindex="-1" href="/{handle}"><span dir="ltr">@{label or handle}</span></a></div>
      <button data-slot="xds-button" aria-label="Follow @{handle}" type="button"><span>Follow</span></button></div>
      <div dir="auto">{bio}</div></div></div></li>'''


def connections(app, body, *, selected="followers"):
    tabs = "".join(tab(name, f"/SomeUser/{path}", path == selected) for name, path in (
        ("Verified Followers", "verified_followers"), ("Followers", "followers"), ("Following", "following")))
    modern(app, f"/someuser/{selected}", f'''<div><button aria-label="Back" type="button"></button><h2>Display Name</h2>
      <span dir="ltr">@SomeUser</span></div><div><div role="tablist">{tabs}</div></div>
      <section aria-labelledby="t"><h2 id="t">Timeline</h2>{body}</section></main>
      <aside><section><ul>{person("sidebar_user")}</ul></section></aside><main hidden>''')


@pytest.mark.parametrize("relationship", ["followers", "following"])
async def test_connections_read_the_selected_modern_tab(app, relationship):
    affiliate = '<a aria-label="Parent" href="/parent_org"><img alt=""></a>'
    mention = 'Follow <a href="/friend"><span dir="ltr">@friend</span></a>'
    connections(app, "<ul data-virtualized>" + person("Alpha", badge=affiliate, bio=mention) + person("Alpha") +
                person("beta_2") + person("suggested", key="who-to-follow") + "<li hidden></li></ul>", selected=relationship)
    result = await app.adapter.get_profile_connections("someuser", relationship)
    assert [row["handle"] for row in result["connections"]] == ["alpha", "beta_2"]
    assert "Name of Alpha" in result["connections"][0]["visible_text"] and "friend" in result["connections"][0]["visible_text"]
    assert (await app.adapter.get_profile_connections("someuser", relationship, 1))["count"] == 1


async def test_a_connection_without_a_proven_owner_fails_closed(app):
    connections(app, "<ul>" + person("alpha") + person("beta", label="impostor") + "</ul>")
    with pytest.raises(BrowserActionError, match="unsupported_dom"):
        await app.adapter.get_profile_connections("someuser", "followers")


@pytest.mark.parametrize("relationship,heading,known", [
    ("followers", "Looking for followers?", True), ("following", "Be in the know", True),
    ("followers", "Something went wrong", False),
])
async def test_only_the_known_empty_connections_page_is_empty(app, monkeypatch, relationship, heading, known):
    connections(app, f"<div><h2>{heading}</h2><p>More text</p></div>", selected=relationship)
    if known:
        assert (await app.adapter.get_profile_connections("someuser", relationship))["connections"] == []
        return
    monkeypatch.setattr("xuse.browser.modern_lists._CONNECTIONS_TIMEOUT_SECONDS", 0.5)
    with pytest.raises(BrowserActionError, match="unsupported_dom"):
        await app.adapter.get_profile_connections("someuser", "followers")


def own_profile(posts):
    return _PROFILE.format(follows="").replace("2,323 posts", posts) + f'''<section aria-labelledby="p">
      <h2 id="p">Display Name’s posts</h2><ul data-virtualized><li data-key="flip-timeline-module-1"><h2><span>Let’s get you set up</span></h2>
      <div role="link" data-href="/i/connect_people"><div dir="auto">Follow 5 accounts</div></div></li>
      <li data-key="who-to-follow-1"><h2><span>Who to follow</span></h2>{person("suggested")}</li></ul></section>'''


@pytest.mark.parametrize("module", ["both", "Let’s get you set up", "Who to follow"])
async def test_an_own_profile_without_posts_is_empty(app, module):
    profile = own_profile("0 posts")
    for title in {"Let’s get you set up", "Who to follow"} - ({module} if module != "both" else {"Let’s get you set up", "Who to follow"}):
        profile = profile.replace(f"<h2><span>{title}</span></h2>", "")
    late = profile.replace("<section", "<section hidden") + (
        "<script>setTimeout(()=>document.querySelector('section').hidden=false,200)</script>")
    modern(app, "/someuser", late)
    result = await app.adapter.get_profile_posts("someuser")
    assert result["posts"] == [] and result["count"] == 0


async def test_an_own_replies_tab_without_replies_is_empty(app):
    header = _PROFILE.format(follows="").replace("2,323 posts", "1 post")
    modern(app, "/someuser/with_replies", header + "<section><h2>Timeline</h2><h2>You haven’t replied yet</h2></section>")
    assert (await app.adapter.get_profile_posts("someuser", "replies"))["posts"] == []


async def test_a_page_load_cancelled_by_x_is_repeated_once(app, monkeypatch):
    modern(app, "/home", card("123"))
    goto, calls = app.page.goto, []

    async def cancelled(*args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            raise RuntimeError("Page.goto: NS_BINDING_ABORTED")
        return await goto(*args, **kwargs)

    monkeypatch.setattr(app.page, "goto", cancelled)
    assert len(await app.adapter.get_home_feed(5)) == 1 and len(calls) == 2


async def test_setup_tips_do_not_hide_posts_that_are_missing(app, monkeypatch):
    wait = app.adapter._wait_visible
    monkeypatch.setattr(app.adapter, "_wait_visible", lambda locator, timeout_ms=0: wait(locator, timeout_ms=500))
    modern(app, "/someuser", own_profile("3 posts"))
    with pytest.raises(BrowserActionError, match="unsupported_dom"):
        await app.adapter.get_profile_posts("someuser")


@pytest.mark.parametrize("attributes,expected", [("", True), (" disabled", False)])
async def test_message_button_beside_the_details_is_found(app, attributes, expected):
    details, tabs = _PROFILE.format(follows="").split('<div role="tablist">')
    buttons = f'''<div><button data-slot="xds-button" aria-label="Message" type="button"{attributes}><span>Message</span></button>
      <button aria-label="Follow @someuser" type="button">Follow</button></div>'''
    body = f'<div><div>{details}</div>{buttons}<div tabindex="-1"><div role="tablist">{tabs}'
    in_post = card("123").replace("<article", '<button aria-label="Message">Message</button><article')
    modern(app, "/someuser", body + in_post + "</div></div>")
    assert (await app.adapter.get_profile("someuser"))["can_message"] is expected


def notifications(app, body, view="all"):
    route = "/notifications" + ("/mentions" if view == "mentions" else "")
    tabs = tab("All", "/notifications", view == "all") + tab("Mentions", "/notifications/mentions", view == "mentions")
    modern(app, route, f'''<header><h1>Notifications</h1><a aria-label="Settings" href="/settings/notifications"></a></header>
      <div role="tablist">{tabs}</div><section aria-labelledby="t"><h2 id="t">Timeline</h2>{body}</section>''')


_NOTHING = "<div><h2>Nothing to see here — yet</h2><p>From likes to reposts and a whole lot more</p></div>"


@pytest.mark.parametrize("view", ["all", "mentions"])
async def test_empty_modern_notifications_are_empty(app, view):
    notifications(app, _NOTHING, view)
    result = await app.adapter.get_notifications(view=view)
    assert result["notifications"] == [] and result["count"] == 0 and result["view_verified"]


@pytest.mark.parametrize("body", ["", "<ul><li>Someone liked your post</li></ul>", "<ul><li>New</li></ul>" + _NOTHING])
async def test_unknown_modern_notifications_are_never_reported_as_empty(app, body):
    app.adapter.notifications_timeout_ms = 350
    notifications(app, body)
    with pytest.raises(BrowserActionError, match="unsupported_dom"):
        await app.adapter.get_notifications()


def recommendation(handle, identifier, text, *, icon="recommendation", image="", key="notification"):
    link = f"/{handle}/status/{identifier}"
    return f'''<li data-index="0" data-key="{key}-{identifier}"><div role="link" tabindex="0" data-href="{link}">
      <a aria-hidden="true" href="{link}" tabindex="-1"></a><article aria-labelledby="t{identifier} b{identifier}"><div>
      <svg data-icon="icon-notifications-{icon}-color"></svg>
      <div><a href="/{handle}"><img alt="@{handle}" src="https://x.com/media-fixture/{handle}.jpg"></a></div>
      <div dir="auto"><span id="t{identifier}"><span>Name of {handle}</span></span><span aria-hidden="true">·</span>
        <span><span dir="auto" id="s{identifier}">Dec 17</span></span></div>
      <div id="b{identifier}"><div dir="auto" lang="en"><span>{text}</span></div></div></div>
      <button aria-label="More" aria-haspopup="menu" type="button"></button>{image}</article></div></li>'''


async def test_modern_notification_rows_are_read(app):
    notifications(app, "<ul>" + recommendation("alpha", "321", 'A post by <a href="/other">@other</a>') +
                  recommendation("beta", "654", "Second", icon="heart") + f'<li data-key="tweet-987">{card("987", "gamma")}</li></ul>')
    result = await app.adapter.get_notifications()
    first, second, third = result["notifications"]
    assert result["view_verified"] and not result["truncated"] and result["scanned"] == 3
    assert [(a["handle"], a["name"]) for a in first["actors"]] == [("alpha", "Name of alpha")]
    assert (first["row_kind"], first["type"], first["timestamp_text"], first["created_at"]) == ("notification", "unknown", "Dec 17", None)
    post, = first["related_posts"]
    assert (post["url"], post["text"]) == ("https://x.com/alpha/status/321", "A post by @other")
    # Another kind of row may link and quote different posts, and its title may be a sentence.
    assert second["actors"][0]["name"] is None
    assert [(p["post_id"], p["text"]) for p in second["related_posts"]] == [("654", None), (None, "Second")]
    assert third["row_kind"] == "post" and third["actors"][0]["handle"] == "gamma"
    assert third["related_posts"][0]["post_id"] == "987" and third["related_posts"][0]["text"] == "post text"
    assert (await app.adapter.get_notifications(limit=1))["truncated"]


async def test_an_unknown_row_among_known_ones_is_reported_as_missing(app):
    notifications(app, "<ul>" + recommendation("alpha", "321", "Text") + '<li data-key="other-1">Something new</li></ul>')
    result = await app.adapter.get_notifications()
    assert result["count"] == 1 and result["truncated"]


@pytest.mark.parametrize("script,detail", [("const broken = [1, 2", "damaged X script"), ("", "loading placeholders")])
async def test_a_feed_that_never_started_is_not_an_unknown_layout(app, monkeypatch, script, detail):
    wait = app.adapter._wait_visible
    monkeypatch.setattr(app.adapter, "_wait_visible", lambda locator, timeout_ms=0: wait(locator, timeout_ms=500))
    modern(app, "/home", f'<div role="status" aria-label="Loading">placeholder</div><script>{script}</script>')
    with pytest.raises(BrowserActionError, match="page_not_loaded") as failure:
        await app.adapter.get_home_feed(5)
    if type(app.page).__module__.startswith("patchright"):
        detail = "loading placeholders"  # It hides page errors; its contexts keep no cache on disk either.
    assert detail in failure.value.detail
    modern(app, "/home", card("123"))
    assert len(await app.adapter.get_home_feed(5)) == 1
