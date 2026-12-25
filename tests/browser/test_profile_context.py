"""Contract with Camoufox Profile Manager, on a temporary profile and database.

Opt in with XUSE_TEST_BROWSER_DRIVERS=camoucat after `uv sync --group profiles`.
"""
import hashlib
import json
import os
import time

import pytest
import pytest_asyncio
from playwright.async_api import BrowserContext, Error

from camoucat_driver import OFFLINE_PREFS
from test_messaging_dom import _DRIVERS
from xuse.browser.errors import SessionError
from xuse.browser.profiles import ManagedProfilePool, open_profile, profile_context
from xuse.browser.sessions import AccountOwnerLock
from xuse.browser.traffic import traffic_prefs


if "camoucat" not in _DRIVERS:
    pytest.skip("The camoucat driver is not selected.", allow_module_level=True)
if os.environ.get("XUSE_REQUIRE_BROWSER_TESTS") != "1":
    pytest.importorskip("camoufox_pm", reason="The profiles dependency group is not installed.")

from camoufox_pm.core.database import StorageManager  # noqa: E402
from camoufox_pm.core.leases import ProfileLocked  # noqa: E402
from camoufox_pm.core.profile_manager import ProfileManager  # noqa: E402

pytestmark = pytest.mark.asyncio
SITE = "https://profile.test/"
IDENTITY = """() => [navigator.userAgent, navigator.platform, navigator.hardwareConcurrency,
    screen.width, screen.height, Intl.DateTimeFormat().resolvedOptions().timeZone]"""


@pytest_asyncio.fixture
async def open_manager(tmp_path):
    """Each call is one more application working on the same database."""
    managers = []

    async def open_one():
        storage = StorageManager(str(tmp_path / "profiles.db"))
        manager = ProfileManager(storage, str(tmp_path))
        await manager.initialize()
        managers.append(manager)
        return manager

    yield open_one
    for manager in managers:
        await manager.browser_sessions.stop_heartbeat()
        await manager.close_all_browsers()
        await manager.storage.close()


async def create_profile(manager):
    # A stated location and no WebRTC leave nothing to look up on the network.
    profile = await manager.create_profile("contract", browser_settings={
        "os": "macos", "timezone": "Europe/Berlin", "webrtc_mode": "none",
        "geolocation": {"lat": 52.52, "lon": 13.4}})
    # user.js applies before the first connection; launch preferences come later.
    lines = [f"user_pref({json.dumps(name)}, {json.dumps(value)});" for name, value in OFFLINE_PREFS.items()]
    (manager.profiles_dir / f"profile_{profile.id}" / "user.js").write_text("\n".join(lines))
    return profile.id


async def visit(context):
    page = await context.new_page()
    await page.route("**/*", lambda route: route.fulfill(content_type="text/html", body="<p>Offline</p>"))
    await page.goto(SITE)
    return page


async def test_profile_keeps_its_identity_and_cookies_between_launches(open_manager, monkeypatch):
    manager = await open_manager()
    profile_id = await create_profile(manager)
    launches, launch = [], manager.browser_sessions.launch

    async def recorded(key, options, **kwargs):
        launches.append(options)
        return await launch(key, options, **kwargs)

    monkeypatch.setattr(manager.browser_sessions, "launch", recorded)
    async with profile_context(manager, profile_id, headless=True) as context:
        assert isinstance(context, BrowserContext)
        page = await visit(context)
        identity = await page.evaluate(IDENTITY)
        await page.evaluate("document.cookie = 'kept=yes; max-age=3600; path=/'")
        with pytest.raises(Error):  # The network is closed for anything not answered here.
            await (await context.new_page()).goto("http://example.com/")
    pinned = (await manager.get_profile(profile_id)).fingerprint
    assert pinned and identity[-1] == "Europe/Berlin"

    async with profile_context(manager, profile_id, headless=True) as context:
        page = await visit(context)
        assert await page.evaluate(IDENTITY) == identity
        assert await page.evaluate("document.cookie") == "kept=yes"
    assert (await manager.get_profile(profile_id)).fingerprint == pinned
    assert [options["humanize"] for options in launches] == [False, False]


async def test_profile_has_one_owner_until_its_browser_closes(open_manager):
    manager, other = await open_manager(), await open_manager()
    profile_id = await create_profile(manager)
    with pytest.raises(RuntimeError, match="caller failed"):
        async with profile_context(manager, profile_id, headless=True) as context:
            with pytest.raises(SessionError, match="account_in_use"):
                async with profile_context(manager, profile_id, headless=True):
                    pass
            with pytest.raises(ProfileLocked):
                async with profile_context(other, profile_id, headless=True):
                    pass
            assert await (await visit(context)).inner_text("p") == "Offline"
            raise RuntimeError("caller failed")
    assert not manager.browser_sessions.is_live(profile_id)
    async with profile_context(other, profile_id, headless=True) as context:
        assert context.pages


async def test_launch_adds_its_preferences_to_those_of_the_profile(open_manager, monkeypatch):
    manager = await open_manager()
    profile_id, seen = await create_profile(manager), []

    async def launch(key, **options):
        seen.append(options)
        return {"status": "already_running"}

    monkeypatch.setattr(manager, "launch_browser", launch)
    with pytest.raises(SessionError, match="account_in_use"):
        async with profile_context(manager, profile_id, headless=True):
            pass
    own = (await manager.get_profile(profile_id)).to_camoufox_launch_options()["firefox_user_prefs"]
    assert own and seen[0]["firefox_user_prefs"] == {**traffic_prefs(), **own, "network.http.dictionaries.enable": False}
    with pytest.raises(SessionError, match="account_in_use"):
        await open_profile(manager, profile_id, headless=True, traffic={"video_autoplay": "block"})
    assert seen[1]["firefox_user_prefs"]["media.autoplay.default"] == own.get("media.autoplay.default", 5)


async def test_browser_of_another_application_is_refused(open_manager, monkeypatch, tmp_path):
    manager = await open_manager()
    monkeypatch.setattr("camoucat.pkgman.INSTALL_DIR", tmp_path / "camoufox")
    monkeypatch.setattr(manager, "launch_browser", None)
    with pytest.raises(SessionError) as refused:
        async with profile_context(manager, "any", headless=True):
            pass
    assert refused.value.detail == "check=shared_browser_install"


async def test_pool_opens_x_with_the_login_kept_in_the_profile(open_manager, make_config_loader, monkeypatch, tmp_path):
    manager = await open_manager()
    profile_id = await create_profile(manager)
    login = {"name": "auth_token", "value": "offline-login", "domain": ".x.com", "path": "/",
             "expires": time.time() + 86400, "secure": True, "httpOnly": True}
    async with profile_context(manager, profile_id, headless=True) as context:
        await context.add_cookies([login])

    launch, locks, visits = manager.launch_browser, tmp_path / "locks", []

    def owner():
        return AccountOwnerLock(hashlib.sha256(b"offline-login").hexdigest(), locks)

    async def answer(route):
        with pytest.raises(SessionError, match="account_in_use"):  # Locked before the first request.
            owner().acquire()
        visits.append((route.request.url, (await route.request.all_headers()).get("cookie")))
        await route.fulfill(content_type="text/html",
                            body='<html lang="en"><button data-testid="SideNav_AccountSwitcher_Button">Account</button>')

    async def offline_launch(key, **options):
        launched = await launch(key, **options)
        await manager.browser_sessions.active_sessions[key].context.route("**/*", answer)
        return launched

    monkeypatch.setattr(manager, "launch_browser", offline_launch)
    monkeypatch.setattr("xuse.browser.profiles._vpn_is_on", lambda: True)
    pool = ManagedProfilePool(
        make_config_loader(settings={"mcp": {}}, accounts=[{"account_id": "a", "profile_id": profile_id}]),
        manager, lock_directory=locks)
    try:
        async with pool.session("a") as browser:
            assert ("https://x.com/home", "auth_token=offline-login") in visits
            assert len(browser.page.context.pages) == 1
            kept = [cookie["value"] for cookie in await browser.page.context.cookies("https://x.com/")]
            assert kept == ["offline-login"]
        assert pool.session_status("a")["state"] == "ready"
    finally:
        await pool.close_all()
    assert not manager.browser_sessions.is_live(profile_id)
    owner().acquire()
