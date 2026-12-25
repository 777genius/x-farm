"""Writing on the new X layout: its dialogs, composer, messages and reply preview."""
import asyncio
import re
import time
from urllib.parse import urlsplit

from .errors import BrowserActionError

_MODERN_DIALOG = '[data-slot="xds-modal-surface"]:is([role="dialog"], [role="alertdialog"]):visible'
_MODERN_COMPOSER = '[role="dialog"][data-composer]:visible'
_MODERN_SUBMIT = {"post": "Post", "reply": "Reply"}
_TOAST = '[data-testid="toast"], li[data-sonner-toast]'
_SENT_TOAST = re.compile(r"\bYour (?:post|reply) was sent\b", re.I)
# The answered post above the field of the new reply dialog, or null when it is not the only one.
_MODERN_REPLY_PREVIEW = r"""dialog => {
  const visible = node => !!node.getClientRects().length && getComputedStyle(node).visibility === 'visible';
  const field = [...dialog.querySelectorAll('textarea')].filter(visible)[0];
  const above = node => visible(node) && field && !!(node.compareDocumentPosition(field) & Node.DOCUMENT_POSITION_FOLLOWING);
  const pick = selector => [...dialog.querySelectorAll(selector)].filter(node => above(node) && !node.closest('@EMBEDDED@'));
  const avatars = pick('[data-post-avatar] img[alt^="@"]');
  const texts = pick('div[dir="auto"][lang]');
  if (avatars.length !== 1 || texts.length > 1) return null;
  const handle = avatars[0].alt;
  const labels = pick('span[dir="ltr"]').filter(node => !node.closest('div[dir="auto"][lang]') &&
    node.textContent.trim().toLowerCase() === handle.toLowerCase());
  return labels.length ? {handle, text:texts.length ? texts[0].innerText : ''} : null;
}"""


# The only post card below the field of the new quote dialog.
_MODERN_QUOTE_PREVIEW = r"""dialog => {
  const visible = node => !!node.getClientRects().length && getComputedStyle(node).visibility === 'visible';
  const field = [...dialog.querySelectorAll('textarea')].filter(visible)[0];
  const cards = [...dialog.querySelectorAll('article')].filter(node => visible(node) && field &&
    !!(field.compareDocumentPosition(node) & Node.DOCUMENT_POSITION_FOLLOWING));
  if (cards.length !== 1) return null;
  const texts = [...cards[0].querySelectorAll('div[dir="auto"][lang]')];
  const handles = [...cards[0].querySelectorAll('span[dir="ltr"]')].filter(node =>
    !node.closest('div[dir="auto"][lang]') && /^@[A-Za-z0-9_]{1,15}$/.test(node.textContent.trim()));
  return texts.length > 1 || handles.length !== 1 ? null :
    {handle:handles[0].textContent.trim(), text:texts.length ? texts[0].innerText : ''};
}"""


def _reply_route(target):
    return "https://x.com/compose/post?in_reply_to=" + target


def _quote_route(target):
    return "https://x.com/compose/post?quote_tweet_id=" + target


def _check_preview(preview, source):
    """The preview must name the author and repeat the text of the verified post."""
    if not preview or preview["handle"].lower() != "@" + source.user_handle.removeprefix("@").lower():
        raise BrowserActionError("tweet_not_found")
    text = " ".join(source.text_content.split())
    shown = " ".join(preview["text"].split())
    # X may shorten a long post in the preview, and then ends it with an ellipsis.
    cut = shown.removesuffix("…").rstrip()
    if not (shown == text or (cut != shown and cut and text.startswith(cut))):
        raise BrowserActionError("tweet_not_found")


class ModernWriteMixin:
    async def _open_modern_menu(self, button, item):
        """X drops a click while a dialog is closing. Opening a menu writes nothing, so one more try is safe."""
        await button.click()
        try:
            await item.first.wait_for(state="visible", timeout=2000)
        except Exception:
            if await button.get_attribute("aria-expanded") == "false":
                await button.click()

    async def _open_modern_quote(self, card, original, target):
        """Return the composer, its route, the target and the verified quoted post."""
        from .page import tweet_from_snapshot
        quoted = tweet_from_snapshot(original)
        if quoted is None or not quoted.user_handle:
            raise BrowserActionError("tweet_not_found")
        if await self.page.locator(_MODERN_COMPOSER).count():
            raise BrowserActionError("composer_not_empty")
        button = await self._action_button(card, "repostMenu")
        await self._verify_action_target(card, target)
        trigger = await button.get_attribute("id")
        if not trigger:
            raise BrowserActionError("unsupported_dom")
        # Only the menu of this button qualifies.
        option = self.page.locator('[role="menu"][aria-labelledby="' + trigger + '"]:visible').get_by_role(
            "menuitem", name="Quote", exact=True)
        await self._open_modern_menu(button, option)
        await self._wait_visible(option)
        await self._verify_action_target(card, target)
        await option.click()
        composer = await self._visible_composer()
        if self.page.url != _quote_route(target):
            raise BrowserActionError("tweet_not_found")
        return composer, self.page.url, target, quoted

    async def _verify_modern_quote_target(self, composer, quoted):
        if self.page.url != _quote_route(quoted.tweet_id) or await composer.count() != 1:
            raise BrowserActionError("tweet_not_found")
        _check_preview(await composer.evaluate(_MODERN_QUOTE_PREVIEW), quoted)

    async def _action_target(self, url, **options):
        """The target of an action, on a page that already reacts to clicks."""
        card, data, target = await self._target(url, **options)
        if data.get("modern"):
            await self._wait_started()
            # X first sends a temporary copy of the post and then replaces it, in another place in a thread.
            deadline = time.monotonic() + 5
            while (found := await self._find_target(target)) is None:
                if time.monotonic() >= deadline:
                    raise BrowserActionError("tweet_not_found")
                await asyncio.sleep(0.25)
            card, data = found
        return card, data, target

    def _toasts(self):
        return self.page.locator(_TOAST)

    async def _opened_sent_post(self, before, own, since):
        """The new own permalink behind View on X's own "sent" message, once it is open."""
        from .page import _posted_since, status_id
        identifier = status_id(self.page.url)
        if not identifier or identifier in before or not _posted_since(identifier, since):
            return None
        handle = urlsplit(self.page.url).path.split("/")[1]
        if handle.lower() not in own:
            found = await self._find_target(identifier)
            handle = str((found[1].get("handle") if found else None) or "").removeprefix("@")
        return (identifier, handle) if handle.lower() in own else None

    async def _view_sent_post(self):
        """The new layout's message has a View button instead of a link; it only opens the new post."""
        view = self.page.locator("li[data-sonner-toast]:visible").filter(has_text=_SENT_TOAST).get_by_role(
            "button", name="View", exact=True)
        if await view.count() != 1:
            return False
        try:
            await view.click(timeout=2000)
        except Exception:
            return False  # The message is gone; the timeline can still show the post.
        self._reusable_navigation = None
        return True

    async def _wait_out_sent_toast(self):
        """A new-layout message names no post, so one left from before would prove the wrong post."""
        stale = self.page.locator("li[data-sonner-toast]").filter(has_text=_SENT_TOAST)
        if await stale.count():
            try:
                await stale.first.wait_for(state="detached", timeout=10000)
            except Exception:
                raise BrowserActionError("unsupported_dom") from None

    @staticmethod
    async def _is_modern(composer):
        return await composer.count() == 1 and await composer.get_attribute("data-composer") is not None

    @staticmethod
    def _composer_controls(composer, action, modern):
        """The text field and the submit button, both as locators over visible nodes."""
        if not modern:
            return (composer.locator('[data-testid="tweetTextarea_0"]:visible'),
                    composer.locator('[data-testid="tweetButton"]:visible'))
        return (composer.locator("textarea:visible"),
                composer.locator('[data-slot="xds-modal-footer"] button[data-slot="xds-button"]:visible').filter(
                    has_text=re.compile(rf"^\s*{_MODERN_SUBMIT[action]}\s*$")))

    async def _prepare_modern_submit(self, media):
        if media:
            raise BrowserActionError("unsupported_dom", detail="check=modern_composer_media; submitted=False")
        # Only an own handle proves the new post here; without one every send would end unknown.
        if not self.account.get("self_handles"):
            raise BrowserActionError("ownership_unverified", detail=(
                "Set self_handles for this account. Nothing was sent."))
        await self._wait_started()

    async def _modern_composer(self, dialogs, legacy_buttons):
        if await dialogs.count() != 1 or await legacy_buttons.count():
            raise BrowserActionError("unsupported_dom")
        fields = dialogs.locator("textarea:visible")
        await self._wait_visible(fields)
        if await fields.count() != 1:
            raise BrowserActionError("unsupported_dom")
        return dialogs

    async def _verify_modern_reply_target(self, composer, target, original):
        """The route names the target; its preview must show the same author and text."""
        from .page import tweet_from_snapshot
        verified = tweet_from_snapshot(original) if original else None
        if (self.page.url != _reply_route(target) or verified is None or verified.tweet_id != target
                or not verified.user_handle or await composer.count() != 1):
            raise BrowserActionError("tweet_not_found")
        from .page import _EMBEDDED
        preview = await composer.evaluate(_MODERN_REPLY_PREVIEW.replace("@EMBEDDED@", _EMBEDDED))
        _check_preview(preview, verified)
