"""Follow and unfollow on the new layout's profile, mirroring a signed-in capture without its names."""
import json

import pytest

from xuse.browser.errors import BrowserActionError
from test_messaging_dom import app, native_browser  # noqa: F401
from test_modern_post_dom import modern

pytestmark = pytest.mark.asyncio(loop_scope="module")


def profile(app, *, following=False, broken="", title="Unfollow @target?"):
    """The button is renamed under the pointer, as on X; suggestions name other accounts."""
    modern(app, "/target", f'''<div><div><div><h1>Target</h1></div><span dir="ltr">@target</span></div>
      <div id="actions"></div></div>
      <ul><li><button aria-label="Follow @other">Follow</button></li></ul><div id="portal"></div>
      <script>(() => {{
        const root = document.documentElement, actions = document.querySelector('#actions');
        const portal = document.querySelector('#portal');
        const count = () => root.dataset.sendClicks = String(+(root.dataset.sendClicks || 0) + 1);
        function draw(following) {{
          const b = document.createElement('button'); b.type = 'button';
          b.ariaLabel = (following ? 'Following' : 'Follow') + ' @Target'; b.textContent = following ? 'Following' : 'Follow';
          if (following) b.onmouseenter = () => b.ariaLabel = 'Unfollow @Target';
          b.onclick = following ? ask : () => {{ count(); {broken or "draw(true);"} }};
          actions.replaceChildren(b);
        }}
        function ask() {{
          portal.innerHTML = `<div role="dialog" data-slot="xds-modal-surface"><h2>{title}</h2>
            <button type="button">Cancel</button><button type="button" id="yes">Unfollow</button></div>`;
          portal.querySelector('#yes').onclick = () => {{ count(); portal.innerHTML = ''; {broken or "draw(false);"} }};
        }}
        draw({json.dumps(following)});
      }})();</script>''')


@pytest.fixture
def short(app, monkeypatch):
    app.adapter.action_confirmation_timeout_ms = 600
    wait = app.adapter._wait_visible
    monkeypatch.setattr(app.adapter, "_wait_visible", lambda locator, timeout_ms=0: wait(locator, timeout_ms=1000))


@pytest.mark.parametrize("following", [False, True])
async def test_follow_and_unfollow_are_confirmed_by_the_named_button(app, following):
    """One run changes the state once; the other finds it already as asked."""
    profile(app, following=following)
    done, change = ((app.adapter.follow, app.adapter.unfollow_profile) if following else
                    (app.adapter.unfollow_profile, app.adapter.follow))
    assert (await done("target"))["status"] == "already_done"
    assert await app.clicks() == 0
    assert (await change("target"))["status"] == "confirmed"
    assert await app.clicks() == 1


@pytest.mark.parametrize("following", [False, True])
async def test_an_unchanged_button_is_unknown_and_not_clicked_again(app, short, following):
    profile(app, following=following, broken="void 0;")
    action = app.adapter.unfollow_profile if following else app.adapter.follow
    with pytest.raises(BrowserActionError, match="outcome_unknown"):
        await action("target")
    assert await app.clicks() == 1


async def test_a_confirmation_about_another_account_is_not_accepted(app, short):
    profile(app, following=True, title="Unfollow @other?")
    with pytest.raises(BrowserActionError, match="unsupported_dom"):
        await app.adapter.unfollow_profile("target")
    assert await app.clicks() == 0
