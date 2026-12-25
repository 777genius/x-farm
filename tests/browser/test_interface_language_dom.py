"""Every text the adapter reads is English, so another language stops before any action."""
import pytest

from xuse.browser.errors import BrowserBlocked

from test_messaging_dom import app, native_browser  # noqa: F401


pytestmark = pytest.mark.asyncio(loop_scope="module")


@pytest.mark.parametrize("html,language", [("<html lang='pt'>", "pt"), ("<html>", "unknown")])
async def test_an_interface_in_another_language_stops_before_any_action(app, html, language):
    app.documents["/compose/tweet"] = app.documents["/home"] = (
        html + "<button data-testid='SideNav_AccountSwitcher_Button'>Conta</button><div role='dialog'>"
        "<div contenteditable='true' data-testid='tweetTextarea_0'></div>"
        "<button data-testid='tweetButton'>Postar</button></div>")
    for action in (app.adapter.verify_session(), app.adapter.post("Reviewed post")):
        with pytest.raises(BrowserBlocked, match="unsupported_language") as failure:
            await action
        assert f"page language is {language}." in failure.value.detail
    assert await app.page.locator("[contenteditable]").inner_text() == ""


@pytest.mark.parametrize("language", ["en", "en-GB", "EN"])
async def test_every_english_interface_is_accepted(app, language):
    app.documents["/home"] = f"<html lang='{language}'><p>Home</p>"
    await app.page.goto("https://x.com/home")
    await app.adapter.check_blocked()
