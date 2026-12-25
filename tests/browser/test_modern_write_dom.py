"""Posting, replying and deleting in X's modern web app.

Dialogs and menus mirror live signed-in captures (December 2026) with names, ids
and text replaced. The "sent" and "deleted" messages and the delete confirmation
appear only after a write, so they follow X's published scripts instead.
"""
import json
import time

import pytest

from xuse.browser.errors import BrowserActionError
from test_messaging_dom import app, native_browser  # noqa: F401
from test_modern_post_dom import card, focal, modern

pytestmark = pytest.mark.asyncio(loop_scope="module")

URL = "https://x.com/someuser/status/123"
_PREVIEW = '''<div><div data-post-avatar="true"><img alt="@{handle}" src="https://x.com/media-fixture/p.jpg"></div>
  <div><span><div dir="auto">Display</div></span><span><span dir="ltr">@{handle}</span></span><span>10h</span>
  <div dir="auto" lang="en"><span>{text}</span></div><div>Replying to <span dir="ltr">@{handle}</span></div></div></div>'''


def composer(submit, *, preview="", draft="", sent="", deaf=0, fields=1):
    """The dialog; `sent` is the page script run by the submit click."""
    field = f'''<div><div aria-hidden="true"><div><br></div></div><textarea aria-label="What's happening?"
      placeholder="What's happening?" rows="4">{draft}</textarea></div>''' * fields
    return f'''<div role="dialog" data-open="" tabindex="-1" data-slot="xds-modal-surface" data-composer="v1" id="composer">
      <h2>Create post</h2><div data-slot="xds-modal-header"><button data-slot="xds-button" aria-label="Close" type="button">x</button>
      <button data-slot="xds-button" type="button"><span>Drafts</span></button></div>
      <div data-slot="xds-modal-body"><form>{preview}<img alt="@me" src="https://x.com/media-fixture/me.jpg">{field}
      <div data-slot="xds-modal-footer"><button data-slot="xds-menu-trigger" aria-label="More" aria-haspopup="menu" type="button" hidden></button>
        <button data-slot="xds-button" aria-label="Add media" type="button">m</button><input type="file" aria-hidden="true" hidden>
        <button data-slot="xds-button" aria-label="Add another post" type="button">+</button>
        <button data-slot="xds-button" type="button" id="submit" disabled><span>{submit}</span></button></div></form></div></div>
      <ol id="toasts"></ol>
      <script>(() => {{
        const root = document.documentElement, dialog = document.querySelector('#composer');
        const field = dialog.querySelector('textarea'), button = dialog.querySelector('#submit');
        let deaf = {deaf};
        field.addEventListener('input', () => {{ if (field.value && deaf-- > 0) return; button.disabled = !field.value.trim(); }});
        button.onclick = () => {{
          root.dataset.sendClicks = String(+(root.dataset.sendClicks || 0) + 1);
          root.dataset.submitted = field.value; dialog.remove(); {sent}
        }};
      }})();</script>'''


def toast(text, view=None):
    """X's message; View opens the post without a link in the markup."""
    opened = "" if view is None else f'''
      const b = document.createElement('button'); b.type = 'button'; b.dataset.slot = 'xds-button'; b.ariaLabel = 'View';
      b.textContent = 'View'; li.append(b);
      b.onclick = () => {{ li.remove(); history.pushState({{}}, '', {json.dumps(view)}); }};'''
    return f'''{{ const li = document.createElement('li'); li.setAttribute('data-sonner-toast', '');
      li.innerHTML = '<div><span>{text}</span></div>';{opened} document.querySelector('#toasts').append(li); }}'''


def own(app):
    app.adapter.account = {"self_handles": ["@me"]}
    app.adapter.action_confirmation_timeout_ms = 1500


async def sent(app):
    root = app.page.locator("html")
    return await app.clicks(), await root.get_attribute("data-submitted")


SENT = toast("Your post was sent.", "/me/status/124")


@pytest.mark.parametrize("deaf", [0, 1])
async def test_a_post_is_sent_once_and_proven_by_its_own_message(app, deaf):
    own(app)
    # The home feed with its own inline composer stays behind the dialog.
    modern(app, "/compose/tweet", '<form><div data-composer="v1"><textarea></textarea><button data-slot="xds-button">Post</button></div></form>' +
           card("1") + composer("Post", deaf=deaf, sent=SENT))
    text = "First line\n\nThird  line"
    result = await app.adapter.post(text)
    assert result["evidence"]["tweet_id"] == "124"
    assert result["evidence"]["tweet_url"] == "https://x.com/me/status/124"
    assert await sent(app) == (1, text)


@pytest.mark.parametrize("script", ["", toast("Something went wrong"), toast("Your post was sent."),
                                    toast("Your post was sent.", "/other/status/124")])
async def test_a_post_without_proof_is_unknown_and_never_repeated(app, script):
    own(app)
    modern(app, "/compose/tweet", card("1") + composer("Post", sent=script))
    with pytest.raises(BrowserActionError, match="outcome_unknown"):
        await app.adapter.post("hello")
    assert (await sent(app))[0] == 1


@pytest.mark.parametrize("options,reason", [({"draft": "human draft"}, "composer_not_empty"), ({"fields": 2}, "unsupported_dom"),
                                            ({"submit": "Post all"}, "unsupported_dom"), ({"submit": "Reply"}, "unsupported_dom")])
async def test_an_unclear_composer_is_never_submitted(app, monkeypatch, options, reason):
    own(app)
    wait = app.adapter._wait_visible
    monkeypatch.setattr(app.adapter, "_wait_visible", lambda locator, timeout_ms=0: wait(locator, timeout_ms=500))
    modern(app, "/compose/tweet", composer(**{"submit": "Post", **options}))
    with pytest.raises(BrowserActionError, match=reason):
        await app.adapter.post("hello")
    assert await app.clicks() == 0


_STARTED = '<section aria-label="Notifications alt+T"'


async def test_a_like_waits_until_the_page_reacts(app):
    """X sends the page ready-made and loses clicks made before its scripts start."""
    modern(app, "/someuser/status/123", focal("123"))
    page = app.documents["/someuser/status/123"].replace('aria-live="polite"', 'data-late="polite"').replace("</html>", '''<script>
      let started = false;
      addEventListener('click', event => { if (!started) event.stopImmediatePropagation(); }, true);
      setTimeout(() => { started = true; document.querySelector('[data-late]').setAttribute('aria-live', 'polite'); }, 700);
      </script></html>''')
    app.documents["/someuser/status/123"] = page
    result = await app.adapter.like(URL)
    assert result["status"] == "confirmed" and await app.clicks() == 1


@pytest.mark.parametrize("damaged", [False, True])
async def test_a_page_that_never_starts_is_left_alone(app, monkeypatch, damaged):
    monkeypatch.setattr("xuse.browser.page_health._START_TIMEOUT_MS", 300)
    own(app)
    modern(app, "/someuser/status/123", focal("123"))
    modern(app, "/compose/tweet", composer("Post", sent=SENT))
    for path, markup in app.documents.items():
        app.documents[path] = markup.replace(_STARTED, "<section").replace("</html>", "<script>if (</script></html>" if damaged else "</html>")
    for action in (app.adapter.like(URL), app.adapter.reply(URL, "hello"), app.adapter.post("hello")):
        with pytest.raises(BrowserActionError, match="page_not_loaded"):
            await action
        assert await app.clicks() == 0


def reply_page(app, *, route="123", handle="someuser", text="the focal post", sent_script=""):
    dialog = composer("Reply", preview=_PREVIEW.format(handle=handle, text=text), sent=sent_script)
    markup, script = dialog.split("<script>")
    button = "document.documentElement.dataset.sendClicks='reply'"
    opened = f"history.pushState({{}}, '', '/compose/post?in_reply_to={route}'); openReply()"
    modern(app, "/someuser/status/123", focal("123").replace(button, opened) + f'''<div id="portal"></div><script>
      function openReply() {{ document.querySelector('#portal').innerHTML = {json.dumps(markup)}; {script.replace("</script>", "")} }}
      </script>''')


@pytest.mark.parametrize("identifier", ["1700000000000000000", None])
async def test_an_older_post_with_the_same_text_is_not_proof(app, identifier):
    """X answers "You already said that" and then loads the old post."""
    own(app)
    identifier = identifier or str((int(time.time() * 1000) - 1288834974657) << 22)
    old = "document.querySelector('main').insertAdjacentHTML('beforeend', " + json.dumps(card(identifier, "me", "hello")) + ");"
    modern(app, "/compose/tweet", card("1") + composer("Post", sent=old))
    if identifier == "1700000000000000000":
        with pytest.raises(BrowserActionError, match="outcome_unknown"):
            await app.adapter.post("hello")
    else:
        assert (await app.adapter.post("hello"))["evidence"]["tweet_id"] == identifier
    assert await app.clicks() == 1


async def test_without_an_own_handle_nothing_is_sent(app):
    modern(app, "/compose/tweet", composer("Post", sent=SENT))
    with pytest.raises(BrowserActionError, match="ownership_unverified"):
        await app.adapter.post("hello")
    assert await app.clicks() == 0


@pytest.mark.parametrize("shown,clicks", [("the focal…", 1), ("the", 0)])
async def test_only_a_preview_that_says_it_is_shortened_may_be_a_prefix(app, shown, clicks):
    own(app)
    reply_page(app, text=shown, sent_script="")
    with pytest.raises(BrowserActionError, match="outcome_unknown" if clicks else "tweet_not_found"):
        await app.adapter.reply(URL, "my reply")
    assert await app.clicks() == clicks


def quote_page(app, *, handle="someuser", text="the focal post", route="123", reposted=False, dropped=0):
    preview = f'''<article><div><span><div dir="auto">Display</div></span><span><span dir="ltr">@{handle}</span></span></div>
      <div dir="auto" lang="en"><span>{text}</span></div></article>'''
    dialog = composer("Post", sent=SENT).split("<script>")
    markup = dialog[0].replace("</textarea></div>", "</textarea></div>" + preview, 1)
    script = dialog[1].replace("</script>", "")
    post = focal("123", reposted=reposted)
    modern(app, "/someuser/status/123", post + f'''<div id="portal"></div><script>
      let dropped = {dropped};
      function openRepostMenu(button) {{
        if (dropped-- > 0) {{ button.setAttribute('aria-expanded', 'false'); return; }}
        const menu = document.createElement('div'); menu.setAttribute('role', 'menu');
        menu.setAttribute('aria-labelledby', button.id);
        menu.innerHTML = '<div role="menuitem" tabindex="0">Repost</div><div role="menuitem" tabindex="0">Quote</div>';
        menu.lastChild.onclick = () => {{
          menu.remove(); history.pushState({{}}, '', '/compose/post?quote_tweet_id={route}');
          document.querySelector('#portal').innerHTML = {json.dumps(markup)}; {script}
        }};
        document.body.append(menu);
      }}</script>''')


@pytest.mark.parametrize("options", [{}, {"reposted": True}, {"dropped": 1}])
async def test_a_quote_is_sent_once_for_the_verified_post(app, options):
    own(app)
    quote_page(app, **options)
    result = await app.adapter.post("my quote", quote_tweet_url=URL)
    assert result["evidence"]["quote_of"] == "123" and result["evidence"]["tweet_id"] == "124"
    assert await sent(app) == (1, "my quote")


@pytest.mark.parametrize("other", [{"route": "999"}, {"handle": "other"}, {"text": "another post"}])
async def test_a_quote_of_another_post_is_never_sent(app, other):
    own(app)
    quote_page(app, **other)
    with pytest.raises(BrowserActionError, match="tweet_not_found"):
        await app.adapter.post("my quote", quote_tweet_url=URL)
    assert await app.clicks() == 0


async def test_a_reply_is_sent_once_and_proven_by_the_new_own_post(app):
    own(app)
    added = "document.querySelector('main').insertAdjacentHTML('beforeend', " + json.dumps(card("124", "me", "my reply")) + ");"
    reply_page(app, sent_script="history.pushState({}, '', '/someuser/status/123');" + added)
    result = await app.adapter.reply(URL, "my reply")
    assert result["evidence"]["tweet_id"] == "124" and result["evidence"]["reply_to"] == "123"
    assert await sent(app) == (1, "my reply")


@pytest.mark.parametrize("other", [{"route": "999"}, {"handle": "other"}, {"text": "another post"}, {"text": ""}])
async def test_a_reply_to_another_post_is_never_sent(app, other):
    own(app)
    reply_page(app, **other)
    with pytest.raises(BrowserActionError, match="tweet_not_found"):
        await app.adapter.reply(URL, "my reply")
    assert await app.clicks() == 0
    fields = app.page.locator("#composer textarea")
    assert not await fields.count() or await fields.input_value() == ""


def own_post(app, *, title="Delete post?", labelled="caret", removed="document.querySelector('article').remove();",
             message="Your post was deleted", dropped=0, spins=0):
    caret = '<button data-slot="xds-menu-trigger" aria-label="More" type="button">'
    body = focal("123", "me", "my post").replace(caret, caret[:-1] + ' id="caret" aria-expanded="false" aria-haspopup="menu" onclick="openMenu()">')
    modern(app, "/me/status/123", body + f'''<ol id="toasts"></ol><div id="portal"></div><script>
      const portal = document.querySelector('#portal');
      let dropped = {dropped};
      function openMenu() {{
        if (dropped-- > 0) return;
        portal.innerHTML = `<div role="menu" aria-labelledby="{labelled}" data-slot="xds-menu-content"><div>Loading</div></div>`;
        setTimeout(fillMenu, {spins});
      }}
      function fillMenu() {{
        portal.firstChild.innerHTML = `<div role="menuitem" tabindex="-1" onclick="confirmDelete()"><span><svg aria-hidden="true"></svg></span><div>Delete</div></div>
          <div role="menuitem" tabindex="-1"><div>Edit post</div></div>`;
      }}
      function confirmDelete() {{
        portal.innerHTML = `<div role="dialog" data-slot="xds-modal-surface"><h2>{title}</h2><p>This can’t be undone.</p>
          <button data-slot="xds-button" type="button">Cancel</button>
          <button data-slot="xds-button" type="button" onclick="deleted()">Delete</button></div>`;
      }}
      function deleted() {{
        document.documentElement.dataset.sendClicks = '1'; portal.innerHTML = ''; {removed} {toast(message)}
      }}</script>''')


@pytest.mark.parametrize("options", [{}, {"dropped": 1}, {"spins": 700}])
async def test_an_own_post_is_deleted_after_x_confirms_it(app, options):
    own(app)
    own_post(app, **options)
    result = await app.adapter.delete_tweet("https://x.com/me/status/123", "my post")
    assert result["evidence"]["tweet_id"] == "123" and await app.clicks() == 1


@pytest.mark.parametrize("options,reason,clicks", [
    ({"title": "Discard post?"}, "unsupported_dom", 0), ({"labelled": "another"}, "unsupported_dom", 0),
    ({"removed": ""}, "outcome_unknown", 1), ({"message": "Something went wrong"}, "outcome_unknown", 1)])
async def test_an_unproven_deletion_is_not_reported_as_done(app, monkeypatch, options, reason, clicks):
    own(app)
    wait = app.adapter._wait_visible
    monkeypatch.setattr(app.adapter, "_wait_visible", lambda locator, timeout_ms=0: wait(locator, timeout_ms=500))
    own_post(app, **options)
    with pytest.raises(BrowserActionError, match=reason):
        await app.adapter.delete_tweet("https://x.com/me/status/123", "my post")
    assert await app.clicks() == clicks


async def test_a_reply_is_deleted_after_its_thread_replaces_the_first_copy(app):
    """X first sends the reply alone, then a thread with the parent above it."""
    own(app)
    own_post(app)
    path = "/me/status/123"
    page = app.documents[path].replace(_STARTED, "<section").replace("</html>", f'''<script>
      setTimeout(() => {{
        const first = document.querySelector('article'), thread = document.createElement('div');
        thread.innerHTML = {json.dumps(card("122", "someuser", "parent post"))};
        const reply = first.cloneNode(true); first.replaceWith(thread); thread.append(reply);
      }}, 300);
      setTimeout(() => document.querySelector('body > section').ariaLabel = 'Notifications alt+T', 600);
      </script></html>''')
    app.documents[path] = page.replace("document.querySelector('article').remove()", "document.querySelectorAll('article')[1].remove()")
    result = await app.adapter.delete_tweet("https://x.com" + path, "my post")
    assert result["evidence"]["tweet_id"] == "123" and await app.clicks() == 1
    assert await app.page.locator('a[href$="/status/122"]').count()
