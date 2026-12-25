"""ManagedProfilePool lifecycle on the real profile manager, with a fake Firefox."""
import asyncio
import hashlib
import subprocess
from types import SimpleNamespace

import pytest
import pytest_asyncio

pytest.importorskip("camoufox_pm", reason="The profiles dependency group is not installed.")

from camoufox_pm.core import browser_install, browser_session, fingerprint_store, proxy_check  # noqa: E402
from camoufox_pm.core.database import StorageManager  # noqa: E402
from camoufox_pm.core.profile_manager import ProfileManager  # noqa: E402
from pydantic import ValidationError  # noqa: E402

from xuse.browser import page as page_module, profiles  # noqa: E402
from xuse.browser.errors import SessionError  # noqa: E402
from xuse.browser.profiles import ManagedProfilePool  # noqa: E402
from xuse.browser.sessions import AccountOwnerLock, PlaywrightSessionPool, resolve_account_proxy  # noqa: E402
from xuse.models import AccountConfig  # noqa: E402

pytestmark = pytest.mark.asyncio


class FakePage:
    closed = False

    def is_closed(self):
        return self.closed


class FakeFirefox:
    """Stands in for AsyncCamoufox and for the persistent context it starts."""

    def __init__(self, world, options):
        self.world, self.options = world, options
        self.name = world.names[options["user_data_dir"]]
        self.pages, self.closed, self.listeners = [FakePage()], False, []
        world.browsers.append(self)

    async def start(self):
        await self.world.pause("start")
        return self

    async def cookies(self, url):
        assert url == "https://x.com/"
        token = self.world.tokens.get(self.name)
        return [{"name": "auth_token", "value": token}] if token else []

    def set_default_timeout(self, value):
        pass

    set_default_navigation_timeout = set_default_timeout

    def on(self, event, listener):
        self.listeners.append(listener)

    async def __aexit__(self, *_):
        await self.world.pause("exit")
        if self.world.exit_fails:
            raise RuntimeError("driver connection lost")
        if not self.closed:
            self.closed = self.pages[0].closed = True
            for listener in self.listeners:
                listener()


class World:
    def __init__(self, tmp_path):
        self.tmp_path = tmp_path
        self.browsers, self.names, self.profiles = [], {}, {}
        self.tokens = {"a": "token-a", "b": "token-b"}
        self.visits, self.exit_fails = [], False
        self.gates, self.reached = {}, {}
        self.vpn = True

    async def pause(self, point):
        if point in self.gates:
            self.reached[point].set()
            await self.gates[point].wait()

    def hold(self, point):
        self.gates[point], self.reached[point] = asyncio.Event(), asyncio.Event()

    def account_is_free(self, name):
        lock = AccountOwnerLock(hashlib.sha256(self.tokens[name].encode()).hexdigest(), self.tmp_path / "locks")
        try:
            lock.acquire()
        except SessionError:
            return False
        lock.release()
        return True


@pytest_asyncio.fixture
async def world(tmp_path, monkeypatch):
    world = World(tmp_path)

    class FakeXBrowser:
        def __init__(self, page, account):
            self.page, self.account = page, account

        async def navigate(self, url):
            name = self.account["account_id"][0]
            world.visits.append((self.account["account_id"], url, world.account_is_free(name)))
            await world.pause("navigate")

        async def ensure_ready(self):
            pass

    monkeypatch.setattr(browser_session, "AsyncCamoufox", lambda telemetry, **options: FakeFirefox(world, options))
    monkeypatch.setattr(browser_install, "ensure_browser_ready", lambda *_: None)
    monkeypatch.setattr(fingerprint_store, "resolve", lambda _: {})
    async def no_lookup(proxy, options):
        """The proxy's exit address would be asked for on the network."""

    monkeypatch.setattr(proxy_check, "prepare_proxy_geoip", no_lookup)
    monkeypatch.setattr(proxy_check, "fill_what_geoip_would_have", no_lookup)
    monkeypatch.setattr(profiles, "_require_own_browser", lambda: None)
    monkeypatch.setattr(profiles, "_vpn_is_on", lambda: world.vpn)
    monkeypatch.setattr(page_module, "XBrowser", FakeXBrowser)
    managers = []

    async def open_manager():
        """Each call is one more application working on the same database."""
        manager = ProfileManager(StorageManager(str(tmp_path / "profiles.db")), str(tmp_path))
        await manager.initialize()
        managers.append(manager)
        return manager

    world.open_manager = open_manager
    world.manager = await open_manager()
    for name in ("a", "b"):
        # A stated location leaves nothing to look up on the network.
        profile = await world.manager.create_profile(name, browser_settings={
            "os": "macos", "timezone": "Europe/Berlin", "geolocation": {"lat": 52.52, "lon": 13.4}})
        if name == "b":  # Only one profile without a proxy may be open at a time.
            await world.manager.update_profile(profile.id, {"proxy": {"type": "http", "server": "127.0.0.1:9"}})
        world.profiles[name] = profile.id
        world.names[str(world.manager.profiles_dir / f"profile_{profile.id}")] = name
    yield world
    world.exit_fails = False
    for gate in world.gates.values():
        gate.set()
    for manager in managers:
        await manager.browser_sessions.stop_heartbeat()
        await manager.close_all_browsers()
        await manager.storage.close()


@pytest_asyncio.fixture
async def make_pool(world, make_config_loader):
    pools = []

    def build(accounts=None, **options):
        accounts = accounts or [{"account_id": name, "profile_id": world.profiles[name]} for name in ("a", "b")]
        pool = ManagedProfilePool(make_config_loader(settings={"mcp": {}}, accounts=accounts), world.manager,
                                  lock_directory=world.tmp_path / "locks", **options)
        pools.append(pool)
        return pool

    yield build
    world.exit_fails = False
    for gate in world.gates.values():
        gate.set()
    for pool in pools:
        await pool.close_all()
        assert not pool._stranded


async def refused(pool, account, reason):
    with pytest.raises(SessionError) as error:
        async with pool.session(account):
            pass
    assert error.value.reason == reason
    return error.value


async def test_account_is_locked_before_the_first_visit(world, make_pool):
    pool = make_pool()
    first, again = await asyncio.gather(pool.acquire("a"), pool.acquire("a"))
    await pool.acquire("b")
    assert first is again and [browser.name for browser in world.browsers] == ["a", "b"]
    assert world.visits == [("a", "https://x.com/home", False), ("b", "https://x.com/home", False)]
    assert [browser.options["humanize"] for browser in world.browsers] == [False, False]
    assert pool.session_status("a")["state"] == "ready" and pool.session_status("a")["browser_connected"]
    await pool.close("a")
    assert world.browsers[0].closed and world.account_is_free("a")
    assert not world.browsers[1].closed and not world.account_is_free("b")


async def test_profile_without_a_login_never_opens_x(world, make_pool):
    del world.tokens["a"]
    error = await refused(make_pool(), "a", "login_required")
    assert "by hand" in error.detail
    assert world.browsers[0].closed and not world.visits
    assert (await world.manager.storage.get_lease(world.profiles["a"]))[0] is None


async def test_profile_account_has_no_other_route(world, make_pool, make_config_loader):
    proxied = {"account_id": "a", "profile_id": world.profiles["a"], "proxy": "http://u:secret@127.0.0.1:9"}
    await refused(make_pool([proxied]), "a", "invalid_proxy")
    with pytest.raises(ValidationError, match="proxy_is_set_in_profile_manager") as error:
        AccountConfig.model_validate(proxied)
    assert "secret" not in str(error.value)

    managed = {"account_id": "a", "profile_id": world.profiles["a"], "cookies": [
        {"name": name, "value": "x", "secure": True} for name in ("auth_token", "ct0")]}
    loader = make_config_loader(settings={"browser_settings": {"proxy": "http://127.0.0.1:9"}}, accounts=[managed])
    with pytest.raises(SessionError, match="invalid_proxy"):
        resolve_account_proxy(loader, managed)
    shared = PlaywrightSessionPool(loader, playwright_factory=lambda: pytest.fail("A shared browser started."),
                                   lock_directory=world.tmp_path / "locks")
    await refused(shared, "a", "invalid_proxy")
    await shared.close_all()

    await refused(make_pool([{"account_id": "a"}]), "a", "startup_failed")
    assert not world.browsers


async def test_profile_without_a_proxy_starts_only_behind_a_vpn(world, make_pool):
    world.vpn = False
    pool = make_pool()
    error = await refused(pool, "a", "vpn_required")
    assert "Turn the VPN on" in error.detail and not world.browsers
    world.vpn = True
    await pool.acquire("a")
    await pool.close("a")

    world.vpn = False
    await world.manager.update_profile(world.profiles["a"], {"proxy": {"type": "http", "server": "127.0.0.1:9"}})
    await pool.acquire("a")
    assert world.browsers[-1].options["proxy"] == {"server": "http://127.0.0.1:9"}


async def test_dropped_vpn_stops_an_open_direct_session(world, make_pool):
    pool = make_pool()
    async with pool.session("a") as browser:
        world.vpn = False  # Dropped while the account is in use: the next write refuses.
        with pytest.raises(SessionError, match="vpn_required"):
            browser.route_guard()
    await refused(pool, "a", "vpn_required")
    assert world.browsers[0].closed and world.account_is_free("a") and not list(pool.active_accounts)
    async with pool.session("b") as proxied:  # Its own route does not depend on the VPN.
        assert getattr(proxied, "route_guard", None) is None


async def test_only_one_profile_without_a_proxy_is_open(world, make_pool):
    await world.manager.update_profile(world.profiles["b"], {"proxy": None})
    pool = make_pool()
    results = await asyncio.gather(pool.acquire("a"), pool.acquire("b"), return_exceptions=True)
    assert [getattr(result, "reason", "open") for result in results] == ["open", "session_limit"]
    with pytest.raises(SessionError, match="session_limit"):
        async with profiles.profile_context(world.manager, world.profiles["b"]):
            pass
    world.vpn = False
    with pytest.raises(SessionError, match="vpn_required"):
        await profiles.open_profile(world.manager, world.profiles["b"])
    world.vpn = True
    await pool.close("a")
    await pool.acquire("b")


NO_ROUTE = "route: writing to routing socket: not in table"


@pytest.mark.parametrize("ipv4,ipv6,expected", [
    (["ipsec0", "ipsec0"], NO_ROUTE, True),  # Avast SecureLine
    (["utun4", "utun4"], "utun4", True),
    (["en0", "en0"], NO_ROUTE, False),
    (["utun4", "en0"], NO_ROUTE, False),
    (["ipsec0", "ipsec0"], "en0", False),  # IPv6 would go around the VPN.
    ([NO_ROUTE, NO_ROUTE], NO_ROUTE, False),
    (["ipsec0", "ipsec0"], "unreadable", False),
    (["ipsec0", subprocess.TimeoutExpired("route", 5)], NO_ROUTE, False),
])
async def test_vpn_is_recognized_only_when_every_route_uses_it(monkeypatch, ipv4, ipv6, expected):
    answers = iter([*ipv4, ipv6])

    def route(command, **_):
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        if answer in (NO_ROUTE, "unreadable"):
            return SimpleNamespace(stdout="", stderr=answer)
        return SimpleNamespace(stdout=f"   route to: x\n  interface: {answer}\n      flags: <UP>\n", stderr="")

    monkeypatch.setattr(profiles.subprocess, "run", route)
    monkeypatch.setattr(profiles.sys, "platform", "darwin")
    assert profiles._vpn_is_on() is expected
    monkeypatch.setattr(profiles.sys, "platform", "linux")
    assert not profiles._vpn_is_on()


async def test_health_and_ledger_understand_a_profile_account(world, make_pool):
    from xuse.mcp.browser_bridge import browser_call
    from xuse.mcp.server import create_server
    pool = make_pool()
    context = create_server(pool.config_loader, session_pool=pool).xuse_ctx
    server = create_server(pool.config_loader, session_pool=pool, safety_store=context.safety_store)
    result = (await server.call_tool("get_account_health", {"account": "a"})).structured_content
    health = result.get("result", result)
    assert health["cookies"]["source"] == health["proxy"]["source"] == "profile"
    assert health["health"]["blockers"] == [] and health["health"]["readiness"] == "unverified"

    # A start that is refused has written nothing and leaves nothing to reconcile.
    world.vpn = False
    with pytest.raises(SessionError, match="vpn_required"):
        await browser_call(context, "a", "post", "text", kind="post")
    assert context.safety_store.status("a")["uncertain_actions"] == []


async def test_busy_profile_or_account_is_refused(world, make_pool):
    pool = make_pool([{"account_id": "a", "profile_id": world.profiles["a"]},
                      {"account_id": "a-same-profile", "profile_id": world.profiles["a"]},
                      {"account_id": "b", "profile_id": world.profiles["b"]}])
    entry = await pool.acquire("a")
    await refused(pool, "a-same-profile", "account_in_use")
    assert pool._is_connected(entry) and not world.browsers[0].closed

    world.tokens["b"] = world.tokens["a"]
    await refused(pool, "b", "account_in_use")
    assert world.browsers[1].closed and [visit[0] for visit in world.visits] == ["a"]
    assert not world.account_is_free("a")
    await pool.close("a")

    world.tokens["b"] = "token-b"
    other = await world.open_manager()
    await other.launch_browser(world.profiles["b"])
    await refused(pool, "b", "account_in_use")
    assert not world.browsers[-1].closed


@pytest.mark.parametrize("point", ["start", "navigate"])
@pytest.mark.parametrize("stop", ["caller", "close", "timeout", "shutdown"])
async def test_interrupted_start_leaves_nothing_running(world, make_pool, point, stop):
    pool = make_pool(**({"cold_start_timeout_seconds": 0.3} if stop == "timeout" else {}))
    world.hold(point)
    task = asyncio.create_task(pool.acquire("a"))
    await world.reached[point].wait()
    if stop == "caller":
        task.cancel()
    elif stop == "close":
        await pool.close("a")
    elif stop == "shutdown":
        await pool.close_all()
    with pytest.raises((SessionError, asyncio.CancelledError)):
        await task
    assert all(browser.closed for browser in world.browsers) and world.account_is_free("a")
    assert (await world.manager.storage.get_lease(world.profiles["a"]))[0] is None
    assert not list(pool.active_accounts) and not pool._stranded
    if stop != "shutdown":
        world.gates.clear()
        assert await pool.acquire("a")


@pytest.mark.parametrize("failure", ["error", "hang"])
async def test_account_stays_locked_until_its_browser_exits(world, make_pool, monkeypatch, failure):
    monkeypatch.setattr(profiles, "_PROFILE_CLOSE_TIMEOUT_SECONDS", 0.2)
    pool = make_pool()
    await pool.acquire("a")
    other = await pool.acquire("b")
    if failure == "error":
        world.exit_fails = True
    else:
        world.hold("exit")
    await pool.close("a")
    assert not world.account_is_free("a")
    async with pool.session("b") as browser:  # One stuck profile does not stop the rest.
        assert browser is other.browser_manager
    await refused(pool, "a", "account_in_use")
    assert not world.account_is_free("a") and len(world.browsers) == 2

    world.exit_fails = False
    for gate in world.gates.values():
        gate.set()
    world.gates.clear()
    await pool.acquire("a")  # The start settles the old browser first.
    assert world.browsers[0].closed and not world.browsers[2].closed


async def test_shutdown_reports_and_retries_an_unconfirmed_exit(world, make_pool):
    pool = make_pool()
    await pool.acquire("a")
    world.exit_fails = True
    await pool.close_all()
    assert not world.account_is_free("a") and pool._stranded
    world.exit_fails = False
    await pool.close_all()
    assert world.account_is_free("a") and world.browsers[0].closed


async def test_failed_launch_with_a_live_browser_is_settled(world, make_pool, monkeypatch):
    async def broken(self):
        raise RuntimeError("no page")

    pool = make_pool()
    with monkeypatch.context() as patch:
        patch.setattr(FakeFirefox, "start", broken)
        world.exit_fails = True
        await refused(pool, "a", "startup_failed")
    assert pool._stranded
    world.exit_fails = False
    await pool.acquire("a")
    assert world.browsers[0].closed and not pool._stranded


async def test_lost_lease_stops_the_session_and_keeps_the_account(world, make_pool):
    pool, other, profile_id = make_pool(), await world.open_manager(), world.profiles["a"]
    entry = await pool.acquire("a")
    await other.storage.force_release_lease(profile_id)
    assert await other.storage.acquire_lease(profile_id, other.lease_holder, 120)
    await world.manager.browser_sessions._renew_leases()

    assert world.browsers[0].closed and pool.session_status("a")["state"] == "disconnected"
    error = await refused(pool, "a", "session_expired")
    assert "close_session" in error.operator_hint
    assert pool.entry_for("a") is entry and not world.account_is_free("a")

    await pool.close("a")
    assert world.account_is_free("a")
    await refused(pool, "a", "account_in_use")
    assert (await other.storage.get_lease(profile_id))[0] == other.lease_holder
    assert await other.storage.release_lease(profile_id, other.lease_holder)


async def test_window_closed_by_hand_does_not_close_a_later_browser(world, make_pool):
    pool, profile_id = make_pool(), world.profiles["a"]
    await pool.acquire("a")
    await world.manager.close_browser(profile_id)
    await refused(pool, "a", "session_expired")
    await world.manager.launch_browser(profile_id)
    await pool.close("a")
    assert not world.browsers[1].closed
    await world.manager.close_browser(profile_id)


async def test_limit_evicts_an_idle_profile_but_not_a_busy_one(world, make_pool):
    pool = make_pool(max_sessions=1)
    async with pool.session("a"):
        await refused(pool, "b", "session_limit")
    await pool.acquire("b")
    assert world.browsers[0].closed and list(pool.active_accounts) == ["b"]
    assert world.account_is_free("a")


async def test_server_runs_on_the_pool_and_closes_it(world, make_pool):
    from xuse.mcp.server import create_server, shutdown
    pool = make_pool()
    server = create_server(pool.config_loader, session_pool=pool)
    assert server.xuse_ctx.session_pool is pool and server.xuse_ctx.safety_store is not None
    await pool.acquire("a")
    await shutdown(server)
    assert world.browsers[0].closed and world.account_is_free("a")
