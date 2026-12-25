"""Type a public post so that the field holds exactly the reviewed text."""
import asyncio
import os
import time

from .errors import BrowserActionError

# A new composer can start later than its page and miss text typed before that.
_COMPOSER_START_SECONDS = 10
# innerText reports an empty editor line, a block holding only <br>, as two line
# breaks. Read lines the way an editor means them, so blank lines compare exactly.
_EDITOR_TEXT = r"""editor => {
  if (editor.tagName === 'TEXTAREA') return editor.value;
  const isBlock = node => node.nodeType === 1 && !/^(?:inline|contents)/.test(getComputedStyle(node).display);
  const closesLine = br => {
    let node = br;
    while (!node.nextSibling && node.parentNode !== editor && !isBlock(node.parentNode)) node = node.parentNode;
    return !node.nextSibling || isBlock(node.nextSibling);
  };
  let text = '', open = false, pending = false;
  const edge = () => { if (open) { pending = true; open = false; } };
  const emit = value => { if (pending) { text += '\n'; pending = false; } text += value; open = true; };
  const walk = parent => {
    for (const node of parent.childNodes) {
      if (node.nodeType === 3) { if (node.data) emit(node.data); }
      else if (node.nodeName === 'BR') emit(closesLine(node) ? '' : '\n');
      else if (node.nodeType === 1 && getComputedStyle(node).display !== 'none') {
        const block = isBlock(node);
        if (block) edge();
        walk(node);
        if (block) edge();
      }
    }
  };
  walk(editor);
  return text;
}"""

# innerText of a text field is empty whatever was typed.
_TYPED_TEXT = "field => field.tagName === 'TEXTAREA' ? field.value : field.innerText"


def _composer_text(value):
    """Browsers store some typed spaces as no-break spaces and lines end in LF."""
    return value.replace("\r\n", "\n").replace("\u00a0", " ")


def _text_difference(expected, actual):
    """Where a public post differs from its reviewed text, or None.

    Only a short excerpt around the first difference is quoted, for the caller
    that wrote the text. Never use this for private messages.
    """
    expected, actual = _composer_text(expected), _composer_text(actual)
    if expected == actual:
        return None
    position = len(os.path.commonprefix([expected, actual]))
    excerpt = slice(max(0, position - 10), position + 20)
    return (f"position={position}; expected_length={len(expected)}; actual_length={len(actual)}; "
            f"expected={expected[excerpt]!r}; actual={actual[excerpt]!r}")


def _mismatch(difference):
    return BrowserActionError("unsupported_dom", detail="check=composer_text_mismatch; submitted=False; " + difference)


async def ensure_empty(textbox):
    if (await textbox.evaluate(_TYPED_TEXT)).strip():
        raise BrowserActionError("composer_not_empty")


async def _clear(textbox):
    """Empty the whole field; False when the field does not allow it."""
    try:
        await textbox.fill("")
        return not (await textbox.evaluate(_TYPED_TEXT)).strip()
    except Exception:
        return False  # Still before the click, so the known mismatch is the outcome.


async def _becomes_enabled(button, timeout):
    deadline = time.monotonic() + timeout
    while not await button.is_enabled():
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(0.1)
    return True


async def type_reviewed(text, textbox, wait_button, verify, *, modern, on_disabled):
    """Return (button, proof) once the button is ready and the field holds exactly `text`.

    `verify` checks everything else right before the click and returns the proof
    the caller needs afterwards. Nothing is sent here, so typing may be repeated.
    """
    difference, mismatches, unheard = None, 0, False
    starts_by = time.monotonic() + (_COMPOSER_START_SECONDS if modern else 0)
    while True:
        if mismatches == 2:
            raise _mismatch(difference)
        if unheard:
            # A changed value is a new input event; the field may refuse it while X still starts.
            unheard = False
            await _clear(textbox)
        elif difference is not None and not await _clear(textbox):
            raise _mismatch(difference)
        try:
            await textbox.fill(text)
        except Exception:
            # When a paste is dropped, Camoucat types key by key and goes on after
            # this call has timed out. Neither a retry nor a click is safe then.
            difference = _text_difference(text, await textbox.evaluate(_EDITOR_TEXT))
            if difference is None:
                raise
            raise _mismatch(difference) from None
        button = await wait_button()
        if not await _becomes_enabled(button, 2 if modern else 0):
            difference = _text_difference(text, await textbox.evaluate(_EDITOR_TEXT))
            if difference is not None:
                mismatches += 1
            elif time.monotonic() < starts_by:
                unheard = True
            else:
                await on_disabled()
                raise BrowserActionError("send_disabled")
            continue
        proof = await verify()
        difference = _text_difference(text, await textbox.evaluate(_EDITOR_TEXT))
        if difference is None:
            return button, proof
        mismatches += 1
