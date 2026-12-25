"""The only place where objects are put together.

Imports of adapters stay inside functions: the author's modules read X_USE_HOME
when imported, so it is checked first.
"""
import logging
import os
import sys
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


def load_settings():
    home = home_from_env()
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
