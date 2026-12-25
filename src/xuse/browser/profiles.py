"""Run accounts in Camoufox Profile Manager profiles, one Firefox per profile."""
import asyncio
import logging
import re
import subprocess
import sys
import weakref
from contextlib import asynccontextmanager, suppress

from .errors import SessionError
from .sessions import PlaywrightSessionPool, SessionEntry
from .traffic import traffic_prefs


logger = logging.getLogger(__name__)
# The manager waits for a graceful exit, then terminates, then kills.
_PROFILE_CLOSE_TIMEOUT_SECONDS = 30.0
# X marks its scripts as compression dictionaries. Firefox 159 keeps such a file cut
# off when the page is left while it downloads, and then uses it on every visit.
_BROWSER_PREFS = {"network.http.dictionaries.enable": False}


def _require_own_browser():
    """Camoucat silently adopts another application's ~/Library/Caches/camoufox."""
    from camoucat.pkgman import INSTALL_DIR
    if INSTALL_DIR.name != "camoucat" or INSTALL_DIR.is_symlink():
        raise SessionError("browser_unavailable", detail="check=shared_browser_install")


def _route_interface(address):
    """The interface macOS would use for an address; None when it has no route. Sends nothing."""
    family = ["-inet6"] if ":" in address else []
    result = subprocess.run(["/sbin/route", "-n", "get", *family, address],
                            capture_output=True, text=True, timeout=5)
    found = re.search(r"^\s*interface: (\S+)$", result.stdout, re.M)
    if found:
        return found[1]
    if "not in table" in result.stderr:
        return None
    raise OSError("The route could not be read.")


def _vpn_is_on():
    """Whether all internet traffic leaves through a VPN; any doubt means no.

    Avast SecureLine uses ipsec0, most others use utun. One address in each half
    of IPv4 also covers VPNs that add two half routes over the default one.
    """
    if sys.platform != "darwin":
        return False
    try:
        routes = [_route_interface(address) for address in ("1.1.1.1", "203.0.113.1")]
        ipv6 = _route_interface("2606:4700:4700::1111")
    except (OSError, subprocess.SubprocessError):
        return False
    if ipv6 is not None:
        routes.append(ipv6)
    return all(re.fullmatch(r"(?:utun|ipsec|ppp)\d+", route or "") for route in routes)


_VPN_DETAIL = ("This profile has no proxy and internet traffic does not go through a VPN. "
               "Turn the VPN on or set a proxy for the profile in Camoufox Profile Manager.")
_launch_locks = weakref.WeakKeyDictionary()


def _require_vpn():
    if not _vpn_is_on():
        raise SessionError("vpn_required", detail=_VPN_DETAIL)


async def _require_direct_route(manager, profile_id):
    """A profile without a proxy uses this machine's address: VPN only, one at a time."""
    if not await asyncio.to_thread(_vpn_is_on):
        raise SessionError("vpn_required", detail=_VPN_DETAIL)
    for other_id in tuple(manager.browser_sessions.active_sessions):
        other = None if other_id == profile_id else await manager.get_profile(other_id)
        if other is not None and not other.proxy:
            raise SessionError("session_limit", detail=(
                "Another profile without a proxy is open. Close it first, or set a proxy for the profiles."))


async def open_profile(manager, profile_id, *, headless=False, traffic=None):
    """Launch the profile and return the manager's session, which has its `context`.

    `manager` is an initialized camoufox_pm ProfileManager. Its own errors pass
    through: ProfileLocked when another process has the profile open,
    BrowserLaunchError when the browser cannot start.
    """
    _require_own_browser()
    options = {}
    profile = await manager.get_profile(profile_id)
    if profile is not None:
        # An override replaces the profile's own preferences, so pass them along.
        own = profile.to_camoufox_launch_options().get("firefox_user_prefs") or {}
        options["firefox_user_prefs"] = {**traffic_prefs(traffic), **own, **_BROWSER_PREFS}
    # Two launches must not both see that no other direct profile is open.
    async with _launch_locks.setdefault(manager, asyncio.Lock()):
        if profile is not None and not profile.proxy:
            await _require_direct_route(manager, profile_id)
        launched = await manager.launch_browser(profile_id, headless=headless, humanize=False, **options)
    if launched["status"] != "launched":
        # Another caller in this process owns that browser and will close it.
        raise SessionError("account_in_use")
    session = manager.browser_sessions.active_sessions.get(profile_id)
    if session is None:
        raise SessionError("browser_unavailable")
    return session


def is_open(manager, session):
    """The manager forgets a session only after its browser has provably exited."""
    return manager.browser_sessions.active_sessions.get(session.profile_id) is session


async def close_profile(manager, session):
    """Close this browser, never one opened later for the same profile."""
    if is_open(manager, session):
        await manager.close_browser(session.profile_id)


@asynccontextmanager
async def profile_context(manager, profile_id, *, headless=False):
    """Yield the profile's context; the profile stays leased until its browser has closed."""
    session = await open_profile(manager, profile_id, headless=headless)
    try:
        yield session.context
    finally:
        await close_profile(manager, session)


class ManagedProfilePool(PlaywrightSessionPool):
    """One Firefox per account, opened from the profile named by its profile_id.

    The profile manager owns the fingerprint, proxy, cookies and process tree.
    The login is made by hand in that profile; the pool only reads it. The
    caller initializes the manager, which renews the leases, and closes it
    after the pool. A profile without its own proxy runs only behind a VPN and
    only alone; the VPN is checked at every use and again before a write.
    """

    uses_profiles = True

    _disconnected_hint = ("The profile's browser was closed or its lease was lost. "
                          "Use close_session, then resume_account_actions.")

    def __init__(self, config_loader, manager, **options):
        super().__init__(config_loader, **options)
        self._manager = manager
        # Browsers whose exit is unconfirmed, with the account lock each one keeps.
        self._stranded = {}

    @asynccontextmanager
    async def session(self, account_id):
        async with super().session(account_id) as browser:
            if getattr(browser, "route_guard", None) is None or await asyncio.to_thread(_vpn_is_on):
                yield browser
                return
        await self.close(account_id, _invalidate=False)
        raise SessionError("vpn_required", detail=_VPN_DETAIL)

    def _is_connected(self, entry):
        return None if entry is None else is_open(self._manager, entry.context)

    async def _cold_start(self, account_id):
        from camoufox_pm.core.browser_session import BrowserTerminationError
        from camoufox_pm.core.leases import ProfileLocked

        from .page import XBrowser
        session = owner = profile_id = None
        try:
            account = self.find_account_dict(account_id)
            if not account.get("is_active", True):
                raise SessionError("inactive_account")
            profile_id = account.get("profile_id")
            if not profile_id:
                raise SessionError("startup_failed", detail="check=profile_id_missing")
            if account.get("proxy"):
                raise SessionError("invalid_proxy", detail="check=proxy_is_set_in_profile_manager")
            await self._retry_stranded(profile_id)
            await self._make_room()
            profile = await self._manager.get_profile(profile_id)
            session = await open_profile(
                self._manager, profile_id, headless=self._headless(),
                traffic=self.config_loader.get_setting("browser_settings.traffic_saver"))
            context = session.context
            tokens = [cookie["value"] for cookie in await context.cookies("https://x.com/")
                      if cookie["name"] == "auth_token" and cookie["value"]]
            if len(tokens) != 1:
                raise SessionError("login_required", detail="Open this profile in Camoufox Profile Manager "
                                                            "and sign in to X by hand.")
            owner = self._owner_lock(tokens[0])
            owner.acquire()
            context.set_default_timeout(10_000)
            context.set_default_navigation_timeout(30_000)
            page = context.pages[0] if context.pages else await context.new_page()
            browser = XBrowser(page, account=account)
            browser.backend = self.backend
            if profile is not None and not profile.proxy:
                browser.route_guard = _require_vpn
            browser.messaging_timeout_ms = self.messaging_timeout_ms
            await browser.navigate("https://x.com/home")
            await browser.ensure_ready()
            return SessionEntry(browser, session, owner)
        except BrowserTerminationError:
            # The launch failed and left a browser which the manager still tracks.
            await self._cleanup(self._manager.browser_sessions.active_sessions.get(profile_id), owner)
            raise SessionError("startup_failed") from None
        except ProfileLocked:
            raise SessionError("account_in_use") from None
        except (asyncio.CancelledError, SessionError):
            await self._cleanup(session, owner)
            raise
        except Exception:
            await self._cleanup(session, owner)
            raise SessionError("startup_failed") from None

    async def _cleanup(self, session, owner):
        async def finish():
            if session is not None:
                closing = asyncio.create_task(close_profile(self._manager, session))
                closing.add_done_callback(lambda task: task.cancelled() or task.exception())
                await asyncio.wait({closing}, timeout=_PROFILE_CLOSE_TIMEOUT_SECONDS)
                if is_open(self._manager, session):
                    self._stranded[session] = owner
                    logger.warning("A profile browser did not confirm its exit; its account stays locked.")
                    return
                self._stranded.pop(session, None)
            if owner is not None:
                with suppress(OSError):
                    owner.release()
        task = asyncio.create_task(finish())
        self._cleanup_tasks.add(task)
        task.add_done_callback(self._cleanup_tasks.discard)
        await asyncio.shield(task)

    async def _retry_stranded(self, profile_id=None):
        for session, owner in tuple(self._stranded.items()):
            if profile_id in (None, session.profile_id):
                await self._cleanup(session, owner)

    async def _close_runtime(self):
        """There is no shared browser; only unconfirmed exits are left to settle."""
        await self._retry_stranded()
        return not self._stranded
