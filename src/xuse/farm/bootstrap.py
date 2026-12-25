"""The only place where objects are put together.

Imports of adapters stay inside functions: the author's modules read X_USE_HOME
when imported, so it is checked first.
"""
import asyncio
import logging
import os
import sys
from contextlib import asynccontextmanager, nullcontext, redirect_stdout
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .ports import ConfigError


def home_from_env() -> Path:
    raw = os.environ.get("X_USE_HOME")
    if not raw or not Path(raw).expanduser().is_absolute():
        raise ConfigError("Задайте X_USE_HOME: абсолютный путь к каталогу вне репозитория.")
    home = Path(raw).expanduser().resolve()
    repo = next((folder for folder in Path(__file__).resolve().parents
                 if (folder / "pyproject.toml").exists()), None)
    if repo is not None and home.is_relative_to(repo):
        raise ConfigError("X_USE_HOME не должен указывать внутрь репозитория.")
    if not home.is_dir():
        raise ConfigError(f"X_USE_HOME: каталога нет: {home}")
    os.environ["X_USE_HOME"] = str(home)
    return home


def configure_logs() -> None:
    """Send every log to stderr. Call after the imports: the author's modules add handlers."""
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    for logger in logging.Logger.manager.loggerDict.values():
        for old in tuple(getattr(logger, "handlers", ())):
            if getattr(old, "stream", None) is sys.stdout:
                logger.removeHandler(old)
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        from loguru import logger as loguru_logger
    except ImportError:
        return
    loguru_logger.remove()
    loguru_logger.add(sys.stderr, level="INFO")


def _import_quietly() -> None:
    """The author's modules attach stdout log handlers when imported. Import them while
    stdout is stderr, so those handlers never write among the command results."""
    with redirect_stdout(sys.stderr):
        import xuse.mcp.server  # noqa: F401

        from .adapters import config_files, engine, llm  # noqa: F401


def load_settings():
    home = home_from_env()
    _import_quietly()
    from .adapters.config_files import load_settings as load
    settings = load(home)
    configure_logs()
    return settings


def load_project(settings):
    from .adapters.config_files import load_project as load
    return load(settings)


def batch_store(settings):
    from .adapters.batches import FileBatches
    return FileBatches(settings.home / "data" / "batches")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class App:
    """The assembled farm."""

    settings: object
    server: object
    batches: object
    queue: object
    reader: object
    writer: object
    post_texts: object
    stop: asyncio.Event
    now: object

    @property
    def ctx(self):
        return self.server.xuse_ctx

    async def run_flow(self, name: str, slot: datetime | None = None, project=None):
        from .flow import Run, run_flow
        project = project or load_project(self.settings)
        if name not in project.flows:
            raise ConfigError(f"Нет флоу {name} в config/flows.")
        now = self.now()
        return await run_flow(Run(
            name, project.flows[name], project.targets, project.prompts, list(self.settings.handles),
            set().union(*self.settings.handles.values()), self.reader, self.writer, self.queue,
            self.batches, now, slot or now))

    def service(self):
        from .service import Service
        return Service(queue=self.queue, batches=self.batches, post_texts=self.post_texts, writer=self.writer,
                       run_flow=self.run_flow, load_project=lambda: load_project(self.settings),
                       farm=self.settings.farm, stop=self.stop, now=self.now)

    async def e2e(self, account: str, say) -> bool:
        from .adapters.config_files import check_account
        from .adapters.engine import OwnActions
        from .e2e import run_e2e
        check_account(self.settings, account, "accounts.json")
        own = OwnActions(self.ctx, self.queue, self.reader, self.queue.paced, self.settings.handles)
        return await run_e2e(own, account, self.settings.farm.e2e_text, f"{self.now():%Y%m%d-%H%M%S}", say)

    async def resolve(self, account: str, action_id: str, sent: bool) -> dict:
        from .adapters.engine import call_tool
        return await call_tool(self.server, "resolve_action_outcome", {
            "account": account, "action_id": action_id,
            "observed_outcome": "succeeded" if sent else "not_sent"})

    async def resume(self, account: str) -> dict:
        from .adapters.engine import call_tool
        try:
            return await call_tool(self.server, "resume_account_actions", {"account": account})
        finally:
            await self.reader.release(account)


def build_app(settings, pool, open_profiles=lambda: 0, *, now=_utcnow, sleep=None) -> App:
    """Wire the farm around a browser pool. `open_profiles` counts browsers still running."""
    from xuse.mcp.safety import SafetyStore
    from xuse.mcp.server import create_server
    from xuse.queue import QueueStore

    from .adapters.config_files import load_posts
    from .adapters.engine import Paced, Profiles, Queue, stoppable_sleep
    from .adapters.llm import LlmWriter
    from .adapters.post_texts import FilePostTexts

    mcp = settings.loader.get_setting("mcp") or {}
    server = create_server(
        settings.loader, session_pool=pool,
        queue_store=QueueStore(settings.home / "data" / "farm_queue.jsonl"),
        safety_store=SafetyStore(settings.home / mcp.get("safety_file", "data/action_safety.sqlite3"),
                                 mcp.get("safety", {})))
    ctx = server.xuse_ctx
    ctx.read_cache = None  # every farm read is a fresh look
    ctx.queue_runner = None  # the farm builds its own for each pass
    stop = asyncio.Event()
    paced = Paced(sleep or stoppable_sleep(stop))
    batches, post_texts = batch_store(settings), FilePostTexts(settings.home / "data" / "post_texts")
    profiles = Profiles(ctx, paced, open_profiles)
    queue = Queue(settings, ctx, batches=batches, post_texts=post_texts, load_posts=lambda: load_posts(settings),
                  paced=paced, profiles=profiles, stop=stop, now=now)
    return App(settings, server, batches, queue, profiles, LlmWriter(ctx), post_texts, stop, now)


@asynccontextmanager
async def _profile_manager(settings):
    from camoufox_pm.core.database import StorageManager
    from camoufox_pm.core.profile_manager import ProfileManager

    folder = settings.home / settings.farm.profiles_data_dir
    if not (folder / "profiles.db").is_file():
        raise ConfigError(f"Нет базы профилей {folder / 'profiles.db'} (farm.profiles_data_dir).")
    storage = StorageManager(str(folder / "profiles.db"))
    manager = ProfileManager(storage, str(folder))
    await manager.initialize()
    try:
        yield manager
    finally:
        await manager.browser_sessions.stop_heartbeat()
        await manager.close_all_browsers()
        await storage.close()


class HomeBusy(RuntimeError):
    """Another x-farm process or an MCP server works with this X_USE_HOME."""


@asynccontextmanager
async def _home_lock(home):
    from xuse.mcp.ownership import server_home_lock
    lock = server_home_lock(home)
    try:
        lock.__enter__()
    except RuntimeError:
        raise HomeBusy("Каталог X_USE_HOME занят: работает x-farm или MCP-сервер.") from None
    try:
        yield
    finally:
        lock.__exit__(None, None, None)


@asynccontextmanager
async def open_app(*, browser: bool, lock: bool = True):
    """Assemble for one command. The order matters: the home, the lock, .env, then the
    profile manager, whose browser paths are computed when it is imported."""
    home = home_from_env()
    _import_quietly()
    async with _home_lock(home) if lock else nullcontext():
        from xuse.utils.env import load_env
        load_env()
        from .adapters.config_files import load_settings as load
        settings = load(home)
        async with _profile_manager(settings) if browser else nullcontext() as manager:
            from xuse.browser.profiles import ManagedProfilePool
            from xuse.mcp.server import shutdown
            pool = ManagedProfilePool(settings.loader, manager, max_sessions=1)
            with redirect_stdout(sys.stderr):  # registering the tools imports more of them
                app = build_app(settings, pool,
                                lambda: len(manager.browser_sessions.active_sessions) if manager else 0)
            configure_logs()
            try:
                yield app
            finally:
                await shutdown(app.server)
