"""A temporary data home with fictional accounts, prompts and a flow."""
import json
from datetime import datetime, timedelta, timezone

NOW = datetime(2030, 1, 15, 12, 0, tzinfo=timezone.utc)
ACCOUNTS = [
    {"account_id": "main", "profile_id": "profile-main", "self_handles": ["example_main"]},
    {"account_id": "second", "profile_id": "profile-second", "self_handles": ["example_second"]},
]
SETTINGS = {
    "queue": {"min_delay_seconds": 0, "max_delay_seconds": 0},
    "mcp": {"safety": {"read_interval_seconds": 0, "write_interval_seconds": 0, "max_actions_per_minute": 1000}},
}
FLOW = {
    "accounts": ["main", "second"],
    "run_at": ["12:00"],
    "timezone": "UTC",
    "steps": [
        {"type": "collect", "posts_per_profile": 5, "max_age_hours": 48},
        {"type": "score", "prompt_file": "score.md", "min_score": 0.6},
        {"type": "choose", "max_likes": 2, "max_replies": 1},
        {"type": "draft", "prompt_file": "reply.md", "max_chars": 260},
        {"type": "propose"},
    ],
}


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
    return path


def make_home(tmp_path, monkeypatch, *, settings=SETTINGS, accounts=ACCOUNTS, flow=FLOW, posts=None):
    from xuse.core import config_loader
    home = tmp_path.resolve() / "farm-home"
    config = home / "config"
    write(config / "settings.json", settings)
    write(config / "accounts.json", accounts)
    write(config / "targets.json", {"topics": ["first topic"], "profiles": ["example_one", "@Example_Two"]})
    write(config / "flows" / "daily.json", flow)
    for name in ("score.md", "reply.md", "post.md"):
        write(config / "prompts" / name, f"Instructions from {name}")
    if posts is not None:
        write(config / "posts.json", posts)
    monkeypatch.setenv("X_USE_HOME", str(home))
    monkeypatch.setattr(config_loader, "PROJECT_ROOT", home)
    return home


def hours(value):
    return timedelta(hours=value)
