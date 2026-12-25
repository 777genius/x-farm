"""Signs that a page cannot be trusted: a suspension, scripts that never start, a foreign interface."""
import json
import re
from urllib.parse import urlsplit

from .errors import BrowserActionError, BrowserBlocked

_START_TIMEOUT_MS = 20000
# X's message area. Its server never sends it; the scripts add it when they start.
_STARTED = 'section[aria-live="polite"][aria-label^="Notifications"]'
_LOADING = 'main [role="status"][aria-label="Loading"]:not([aria-hidden="true"])'


def _reports_suspension(body):
    """Whether an X API answer has error 64, "Your account is suspended", at any depth."""
    found = []

    def visit(item):
        if item.get("code") == 64 and "suspended" in str(item.get("message")).lower():
            found.append(True)

    json.loads(body, object_hook=visit)
    return bool(found)


class PageHealthMixin:
    _suspended = False
    _damaged_script = False

    def _watch_health(self, page):
        subscribe = getattr(page, "on", None)
        if callable(subscribe):
            subscribe("response", self._watch_response)
            subscribe("pageerror", self._watch_page_error)

    async def _watch_response(self, response):
        """Notice a suspension X reports only in answers to the page's own requests.

        Sign-in and the timeline keep working then and no warning is shown.
        """
        try:
            url = urlsplit(response.url)
            if (url.hostname == "x.com" or str(url.hostname).endswith(".x.com")) and (
                    response.status == 403 or "/1.1/" in url.path or response.request.method == "POST"):
                self._suspended = self._suspended or _reports_suspension(await response.text())
        except Exception:
            pass  # Not JSON, or the page is already gone.

    def _watch_page_error(self, error):
        self._damaged_script = self._damaged_script or getattr(error, "name", None) == "SyntaxError"

    async def _check_loaded(self):
        """Tell a page that never started from one whose layout is unknown.

        X sends the page frame ready-made, so it looks signed in even when its
        scripts do not run. The browser can keep a cut-off script in its cache
        and use it on every visit, so trying again does not help.
        """
        if await self._any_visible(self.page.locator(_LOADING)):
            raise self._not_loaded("X showed only loading placeholders. Try again later.")

    async def _wait_started(self):
        """Wait until a new-layout page reacts; X loses clicks and text made before that."""
        try:
            await self.page.locator(_STARTED).first.wait_for(state="attached", timeout=_START_TIMEOUT_MS)
        except Exception:
            await self.check_blocked()
            raise self._not_loaded("The scripts of X did not start. Nothing was changed. Try again later.") from None

    def _not_loaded(self, detail):
        if not self._damaged_script:
            return BrowserActionError("page_not_loaded", detail=detail)
        return BrowserActionError("page_not_loaded", detail=(
            "A damaged X script stopped the page, usually a cut-off copy in the browser cache. Close the session "
            "and clear the cached files (cache2) of this browser profile, not its cookies."))

    def _check_suspended(self):
        if self._suspended:
            raise BrowserBlocked("account_suspended", detail=(
                "X answered that this account is suspended (code 64). Appeal by hand on X; "
                "after it is restored, use close_session, then resume_account_actions."))

    def _foreign_interface(self):
        """Every text the adapter reads is English. A tab which has not opened X yet has no language."""
        return self.page.locator('html:not([lang|="en" i])' if urlsplit(self.page.url).hostname else "html:not(html)")

    async def _check_language(self, foreign):
        if await foreign.count():
            language = await foreign.get_attribute("lang") or ""
            language = language if re.fullmatch(r"[A-Za-z-]{1,20}", language) else "unknown"
            raise BrowserBlocked("unsupported_language", detail=(
                f"The X interface must be in English, but the page language is {language}. "
                "Change it as described in docs/ACCOUNT_SETUP.md, then close_session and try again."))
