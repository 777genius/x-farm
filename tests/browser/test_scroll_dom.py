"""Bounded reads move the page for real."""
import json

import pytest

from test_messaging_dom import app, native_browser  # noqa: F401
from test_profile_dom import PROFILE
from test_thread_dom import URL, document, post


pytestmark = pytest.mark.asyncio(loop_scope="module")


@pytest.mark.parametrize("read", ["thread", "profile"])
async def test_wheel_input_really_scrolls_and_loads_more_posts(app, read):
    # Listening for wheel events alone would pass even if the page never moved.
    script = "let last=0, next=201; window.addEventListener('scroll', () => {" \
             "if (scrollY - last < 400 || next > 203) return; last=scrollY;" \
             "document.querySelector('#posts').insertAdjacentHTML('beforeend', " \
             + json.dumps(post("__ID__")) + ".replace('__ID__', String(next++)));});"
    body = '<div id="posts">' + post("200") + '</div><div style="height:6000px"></div>'
    if read == "thread":
        app.document("/alice/status/200", document(body, script))
        tweets = (await app.adapter.get_thread(URL, 3))["tweets"]
    else:
        app.document("/alice", document(PROFILE + body, script))
        tweets = (await app.adapter.get_profile_posts("alice", limit=3))["posts"]
    assert [tweet.tweet_id for tweet in tweets] == ["200", "201", "202"]
    assert await app.page.evaluate("scrollY") >= 800
