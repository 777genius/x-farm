"""Read and check the configs in X_USE_HOME. A wrong config is an error, never a default."""
import json
from dataclasses import dataclass
from pathlib import Path

from pydantic import ValidationError

from xuse.core.config_loader import ConfigLoader, normalize_account_dict
from xuse.mcp.executor import MAX_REPLY_CHARS, ToolError, profile_handle_from
from xuse.mcp.safety import SafetyStore
from xuse.models import AccountConfig
from xuse.queue import QueueConfig

from ..domain import ScheduledPost, check_text
from ..ports import ConfigError
from ..spec import NAME_PATTERN, FarmSettings, Flow, Schedule, Targets


@dataclass(frozen=True)
class Settings:
    """Read once at start."""

    home: Path
    loader: ConfigLoader
    farm: FarmSettings
    queue: QueueConfig
    handles: dict[str, frozenset[str]]  # account_id -> own handles, lowercase without @


@dataclass(frozen=True)
class Project:
    """Re-read on every pass."""

    targets: Targets
    flows: dict[str, Flow]
    prompts: dict[str, str]
    posts: list[ScheduledPost]


def _describe(error: Exception) -> str:
    if isinstance(error, ValidationError):
        return "; ".join(".".join(map(str, item["loc"])) + ": " + item["msg"] for item in error.errors())
    return str(error)


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise ConfigError(f"{path}: не читается ({type(exc).__name__})") from None


def _parse(path: Path, build):
    try:
        return build(json.loads(_read(path)))
    except (ValueError, TypeError) as exc:
        raise ConfigError(f"{path}: {_describe(exc)}") from None


def _queue_config(block, path: Path) -> QueueConfig:
    def fail(reason):
        raise ConfigError(f"{path}: queue: {reason}")

    if not isinstance(block, dict):
        fail("должен быть объектом")
    auto = block.get("auto_drain", {})
    unknown = set(block) - set(QueueConfig.model_fields)
    if isinstance(auto, dict):
        unknown |= set(auto) - set(type(QueueConfig().auto_drain).model_fields)
    if unknown:
        fail("неизвестные ключи: " + ", ".join(sorted(unknown)))
    defaults = QueueConfig().daily_caps
    caps = block.get("daily_caps", {})
    if not isinstance(caps, dict) or any(
            key not in defaults or type(value) is not int or value < 0 for key, value in caps.items()):
        fail("daily_caps: нужны целые неотрицательные числа для " + ", ".join(defaults))
    try:
        config = QueueConfig(**{**block, "daily_caps": {**defaults, **caps}})
    except ValidationError as exc:
        fail(_describe(exc))
    if config.min_delay_seconds < 0:
        fail("min_delay_seconds не может быть отрицательным")
    return config


def load_settings(home: Path) -> Settings:
    settings_file, accounts_file = home / "config" / "settings.json", home / "config" / "accounts.json"
    for path in (settings_file, accounts_file):
        if not path.is_file():
            raise ConfigError(f"{path}: файла нет")
    loader = ConfigLoader(settings_file=settings_file, accounts_file=accounts_file)
    if error := loader.settings_error or loader.accounts_error:
        raise ConfigError(error)
    queue = _queue_config(loader.get_settings().get("queue", {}), settings_file)
    mcp = loader.get_settings().get("mcp") or {}
    try:
        if not isinstance(mcp, dict):
            raise ValueError("mcp must be an object")
        SafetyStore(home / "data" / "action_safety.sqlite3", mcp.get("safety", {}))
        farm = FarmSettings.model_validate(loader.get_settings().get("farm", {}))
    except (ValueError, TypeError, AttributeError) as exc:
        raise ConfigError(f"{settings_file}: {_describe(exc)}") from None
    handles = {}
    for raw in loader.get_accounts_config():
        account = raw.get("account_id") if isinstance(raw, dict) else None
        if not isinstance(account, str) or account in handles:
            raise ConfigError(f"{accounts_file}: у каждой записи должен быть свой account_id")
        own = raw.get("self_handles") or []
        if not isinstance(own, list) or not all(isinstance(item, str) for item in own):
            raise ConfigError(f"{accounts_file}: {account}: self_handles должен быть списком имен")
        handles[account] = frozenset(item.strip().lstrip("@").lower() for item in own if item.strip("@ "))
    return Settings(home, loader, farm, queue, handles)


def check_account(settings: Settings, account: str, where: Path | str) -> None:
    """The account a config refers to must be able to work."""
    raw = next((item for item in settings.loader.get_accounts_config() if item.get("account_id") == account), None)
    problem = None
    if raw is None:
        problem = "нет в accounts.json"
    else:
        try:
            model = AccountConfig.model_validate(normalize_account_dict(raw))
        except ValidationError as exc:
            problem = _describe(exc)
        else:
            if not model.is_active:
                problem = "выключен (is_active)"
            elif not model.profile_id:
                problem = "нет profile_id"
            elif not settings.handles[account]:
                problem = "пустой self_handles"
    if problem or len(account) > 64 or not account.replace("-", "").replace("_", "").isalnum():
        raise ConfigError(f"{where}: аккаунт {account}: {problem or 'недопустимое имя'}")


def load_posts(settings: Settings) -> list[ScheduledPost]:
    path = settings.home / "config" / "posts.json"
    if not path.exists():
        return []
    schedule = _parse(path, lambda data: Schedule.model_validate({"posts": data}))
    for post in schedule.posts:
        check_account(settings, post.account, path)
        if post.text is not None and (
                problem := check_text(post.text, settings.farm.max_post_chars, allow_links=True)):
            raise ConfigError(f"{path}: {post.id}: text: {problem}")
        if post.generate and post.generate.max_chars > MAX_REPLY_CHARS:
            raise ConfigError(f"{path}: {post.id}: max_chars больше {MAX_REPLY_CHARS}")
    return [post.to_domain() for post in schedule.posts]


def _prompt(settings: Settings, name: str, where: Path) -> str:
    if Path(name).name != name or "\\" in name or name.startswith("."):
        raise ConfigError(f"{where}: prompt_file - это имя файла в config/prompts, без пути")
    path = settings.home / "config" / "prompts" / name
    text = _read(path).strip()
    if not text:
        raise ConfigError(f"{path}: пустой промпт")
    return text


def _handle(value: str, path: Path) -> str:
    try:
        return profile_handle_from(value).lower()
    except ToolError as exc:
        raise ConfigError(f"{path}: {exc}") from None


def load_project(settings: Settings) -> Project:
    config = settings.home / "config"
    path = config / "targets.json"
    targets = _parse(path, Targets.model_validate)
    targets = targets.model_copy(update={"profiles": [_handle(item, path) for item in targets.profiles]})
    flows, prompts = {}, {}
    for path in sorted((config / "flows").glob("*.json")):
        name = path.stem
        if not name.replace("-", "").replace("_", "").isalnum() or not name.isascii() or len(name) > 64:
            raise ConfigError(f"{path}: имя флоу должно подходить под {NAME_PATTERN}")
        flow = flows[name] = _parse(path, Flow.model_validate)
        for account in flow.accounts:
            check_account(settings, account, path)
        for step in flow.steps:
            if prompt := getattr(step, "prompt_file", None):
                prompts[prompt] = _prompt(settings, prompt, path)
            if getattr(step, "max_chars", 0) > MAX_REPLY_CHARS:
                raise ConfigError(f"{path}: max_chars больше {MAX_REPLY_CHARS}")
    posts = load_posts(settings)
    for post in posts:
        if post.prompt_file:
            prompts[post.prompt_file] = _prompt(settings, post.prompt_file, config / "posts.json")
    return Project(targets, flows, prompts, posts)
