"""Followers and following tabs of the new X layout."""
import asyncio
import time
from urllib.parse import urlsplit

from .errors import BrowserActionError

# Rows of the selected followers or following tab. A row whose owner is not
# proven by both its own link and its @handle label has a null handle.
_MODERN_CONNECTIONS = r"""path => {
  const visible = node => !!node.getClientRects().length && getComputedStyle(node).visibility === 'visible';
  const mains = [...document.querySelectorAll('main')].filter(visible);
  if (mains.length !== 1 || document.querySelector('[data-testid="primaryColumn"]')) return null;
  const tabs = [...mains[0].querySelectorAll('[role="tab"][aria-selected="true"]')].filter(visible);
  if (tabs.length !== 1 || (tabs[0].getAttribute('href') || '').toLowerCase() !== path) return null;
  const rows = [...mains[0].querySelectorAll('section li[data-key^="user-"]')].filter(visible).slice(0, 100).map(row => {
    const cards = [...row.querySelectorAll('[role="link"][data-href]')];
    const owner = cards.length === 1 ? cards[0].getAttribute('data-href').toLowerCase() : '';
    const labels = [...row.querySelectorAll('a[href] > span[dir="ltr"]')].filter(node => !node.closest('div[dir="auto"]') &&
      node.parentElement.getAttribute('href').toLowerCase() === owner &&
      node.textContent.trim().toLowerCase() === '@' + owner.slice(1));
    return {handle:/^\/[a-z0-9_]{1,15}$/.test(owner) && labels.length === 1 ? owner.slice(1) : null, text:row.innerText};
  });
  const nobody = path.endsWith('/followers') ? 'Looking for followers?' : 'Be in the know';
  return {rows, empty:!rows.length && [...mains[0].querySelectorAll('section h2')]
    .some(node => visible(node) && node.textContent.trim() === nobody)};
}"""
_CONNECTIONS_TIMEOUT_SECONDS = 10


class ModernListsMixin:
    async def _modern_connections(self, target, limit):
        deadline = time.monotonic() + _CONNECTIONS_TIMEOUT_SECONDS
        while True:
            data = await self.page.evaluate(_MODERN_CONNECTIONS, urlsplit(target).path.lower())
            await self.check_blocked()
            if self.page.url.rstrip("/").lower() != target.lower():
                raise BrowserActionError("profile_mismatch")
            if data and (data["rows"] or data["empty"]):
                break
            if time.monotonic() >= deadline:
                raise BrowserActionError("unsupported_dom")
            await asyncio.sleep(0.25)
        if any(row["handle"] is None for row in data["rows"]):
            raise BrowserActionError("unsupported_dom")
        rows = {row["handle"]: row["text"] for row in reversed(data["rows"])}
        return [{"handle": handle, "url": "https://x.com/" + handle, "visible_text": rows[handle]}
                for handle in dict.fromkeys(row["handle"] for row in data["rows"])][:limit]
