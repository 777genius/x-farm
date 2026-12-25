"""A public post is submitted only when its composer holds exactly the reviewed text."""
import json

import pytest

from xuse.browser.errors import BrowserActionError

from test_messaging_dom import app, native_browser  # noqa: F401
from test_post_composer_dom import nested_post
from test_post_dom import nested_reply_document


pytestmark = pytest.mark.asyncio(loop_scope="module")


# Draft.js keeps its own model and renders every line as a block, blank ones as <br>.
DRAFT_EDITOR = '''<script>
  const editor=document.querySelector('#text');
  editor.style.whiteSpace='pre-wrap';
  editor.addEventListener('input',()=>{
    const lines=__TEXT__.split('\\n');
    editor.replaceChildren(...lines.map(line=>{
      const block=document.createElement('div');block.dataset.block='true';
      const leaf=document.createElement('span');
      if(line)leaf.textContent=line;else leaf.append(document.createElement('br'));
      block.append(leaf);return block;
    }));
  });
  </script>'''


@pytest.mark.parametrize("editor", ["", DRAFT_EDITOR], ids=["plain", "draft_blocks"])
@pytest.mark.parametrize("text", ["First\n\nThird \u2014 \U0001f469\u200d\U0001f4bb", "Two  spaces and #tag"])
async def test_multiline_and_spaced_text_passes_the_check_before_submit(app, editor, text):
    app.document("/compose/tweet", nested_post() + editor.replace("__TEXT__", json.dumps(text)))
    result = await app.adapter.post(text)
    assert result["success"] and await app.clicks() == 1


async def typed(app):
    return json.loads(await app.page.locator("html").get_attribute("data-typed"))


# Records typing and lets a test change the text the way a broken editor would.
def changing_editor(change):
    return nested_post() + """<script>
      const typed=[];field.style.minHeight='20px';
      field.addEventListener('input',()=>{
        typed.push(field.textContent);document.documentElement.dataset.typed=JSON.stringify(typed);
        const attempt=typed.filter(Boolean).length;
        """ + change + """
      });</script>"""


@pytest.mark.parametrize("change,position,length,actual", [
    ("field.textContent=field.textContent.slice(0,-1)", 23, 23, "dalone pos"),
    ("if(field.textContent)field.textContent+='!'", 24, 25, "alone post!"),
    ("field.textContent=field.textContent.toLowerCase()", 0, 24, "reviewed standalone "),
    ("field.textContent='';button.disabled=true", 0, 0, ""),
], ids=["truncated", "appended", "case", "lost"])
async def test_text_changed_twice_is_reported_and_never_submitted(app, change, position, length, actual):
    app.document("/compose/tweet", changing_editor(change))
    policy_checks = []
    app.adapter.action_validator = lambda: policy_checks.append(True)
    text = "Reviewed standalone post"
    with pytest.raises(BrowserActionError, match="unsupported_dom") as failure:
        await app.adapter.post(text)
    expected = text[max(0, position - 10):position + 20]
    assert failure.value.detail == (
        f"check=composer_text_mismatch; submitted=False; position={position}; expected_length=24; "
        f"actual_length={length}; expected={expected!r}; actual={actual!r}")
    assert text not in str(failure.value)
    if actual:  # Camoucat types lost text again by itself, key by key, within one fill.
        assert [value for value in await typed(app) if value] == [text, text]
    assert policy_checks == [] and await app.clicks() == 0


async def test_text_changed_once_is_cleared_typed_again_and_submitted_once(app):
    app.document("/compose/tweet", changing_editor("if(attempt===1)field.textContent=field.textContent.slice(0,-1)"))
    policy_checks = []
    app.adapter.action_validator = lambda: policy_checks.append(True)
    text = "Reviewed standalone post"
    result = await app.adapter.post(text)
    assert result["success"] and await app.clicks() == 1 and policy_checks == [True]
    assert await typed(app) == [text, "", text]
    assert await app.page.locator("html").get_attribute("data-submitted-text") == text


async def test_text_lost_once_is_typed_again_unless_the_browser_is_still_typing(app):
    text = "Reviewed standalone post " * 8
    app.document("/compose/tweet", changing_editor("if(attempt===1){field.textContent='';button.disabled=true}"))
    if app.page.context.browser.browser_type.name != "firefox":
        assert (await app.adapter.post(text))["success"] and await app.clicks() == 1
        assert await typed(app) == [text, text]
        return
    # Camoucat answers a dropped paste with single keys, which outlive the timed-out fill.
    with pytest.raises(BrowserActionError, match="unsupported_dom") as failure:
        await app.adapter.post(text)
    assert failure.value.detail.startswith("check=composer_text_mismatch; submitted=False; ")
    entered = await typed(app)
    await app.page.wait_for_timeout(1000)
    assert len(await typed(app)) > len(entered) and entered.count(text) == 1
    assert await app.clicks() == 0


@pytest.mark.parametrize("change,typings", [
    ("field.textContent+='!'", ["Reviewed standalone post", ""]),
    ("field.textContent+='!';field.contentEditable='false'", ["Reviewed standalone post"]),
], ids=["keeps_text", "read_only"])
async def test_field_that_cannot_be_cleared_is_not_typed_into_again(app, change, typings):
    app.document("/compose/tweet", changing_editor(change))
    with pytest.raises(BrowserActionError, match="unsupported_dom") as failure:
        await app.adapter.post("Reviewed standalone post")
    assert "actual_length=25" in failure.value.detail
    assert await typed(app) == typings and await app.clicks() == 0


async def test_nothing_is_typed_or_clicked_again_after_the_click(app):
    app.document("/compose/tweet", changing_editor("") + """<script>
      button.addEventListener('click',event=>{
        event.stopImmediatePropagation();field.textContent='Changed';
        const root=document.documentElement;root.dataset.sendClicks=Number(root.dataset.sendClicks||0)+1;
      },true);</script>""")
    app.adapter.action_confirmation_timeout_ms = 600
    with pytest.raises(BrowserActionError, match="outcome_unknown") as failure:
        await app.adapter.post("Reviewed standalone post")
    assert failure.value.detail == ""
    assert await typed(app) == ["Reviewed standalone post"] and await app.clicks() == 1


async def test_reply_text_changed_by_the_editor_is_never_submitted(app):
    app.document("/person/status/123", nested_reply_document() + """<script>
      document.querySelector('#reply-text').addEventListener('input', event => {
        event.target.textContent=event.target.textContent.slice(1);
      });</script>""")
    with pytest.raises(BrowserActionError, match="unsupported_dom") as failure:
        await app.adapter.reply("https://x.com/person/status/123", "Reviewed reply")
    assert failure.value.detail == ("check=composer_text_mismatch; submitted=False; position=0; expected_length=14; "
                                    "actual_length=13; expected='Reviewed reply'; actual='eviewed reply'")
    assert await app.clicks() == 0
