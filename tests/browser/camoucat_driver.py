"""The offline Camoucat browser of the DOM tests."""
import os
import sys
from contextlib import asynccontextmanager

import pytest


# Firefox opens a real connection to the host it navigates to even when the route
# handler answers the request, and has background services of its own. A closed
# local proxy port keeps all of that, including DNS, on this machine.
OFFLINE_PREFS = {
    "network.proxy.type": 1,
    "network.proxy.http": "127.0.0.1", "network.proxy.http_port": 9,
    "network.proxy.ssl": "127.0.0.1", "network.proxy.ssl_port": 9,
    "network.proxy.no_proxies_on": "",
    "network.proxy.failover_direct": False,
    "network.http.speculative-parallel-limit": 0,
}


@asynccontextmanager
async def camoucat_browser():
    """The installed Camoucat (Firefox) build, offline and without telemetry.

    Opt-in through XUSE_TEST_BROWSER_DRIVERS. Camoucat adopts a legacy
    ~/Library/Caches/camoufox install when it has none of its own, so the test
    refuses that folder and never downloads: run `camoucat fetch` beforehand,
    under a separate HOME if another application owns the shared one.
    """
    required = os.environ.get("XUSE_REQUIRE_BROWSER_TESTS") == "1"
    try:
        from camoucat import pkgman
        from camoucat.addons import DefaultAddons
        from camoucat.async_api import AsyncCamoucat
    except ModuleNotFoundError:
        if required:
            pytest.fail("Required inbox-test driver is unavailable.", pytrace=False)
        pytest.skip("Optional camoucat driver is unavailable for offline DOM scenarios.")
    install = pkgman.PKGMAN.install_dir
    if install.name != "camoucat" or install.is_symlink():
        pytest.fail("Camoucat resolved a shared legacy install; use a separate HOME.", pytrace=False)
    try:
        executable = pkgman.PKGMAN.launch_path(pkgman.PKGMAN.browser_path(download_if_missing=False))
        # The bundled content blocker would refresh its filter lists over the network.
        manager = AsyncCamoucat(headless=True, humanize=False, telemetry=False, executable_path=executable,
                                os={"darwin": "macos", "win32": "windows"}.get(sys.platform, "linux"),
                                window=(1280, 800), exclude_addons=list(DefaultAddons),
                                firefox_user_prefs=OFFLINE_PREFS)
        browser = await manager.__aenter__()
    except Exception:
        if required:
            raise
        pytest.skip("Local Camoucat runtime unavailable for offline DOM scenarios.")
    try:
        yield browser
    finally:
        await manager.__aexit__(None, None, None)
