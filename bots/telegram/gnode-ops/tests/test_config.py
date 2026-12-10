from __future__ import annotations

from pathlib import Path

import pytest

from app.core.config import load_dotenv, load_settings
from app.core.exceptions import ConfigError

TOKEN = "123456789:" + "A" * 35
BASE = {"TELEGRAM_BOT_TOKEN": TOKEN, "SUPER_ADMIN_IDS": "111,222"}


def test_minimal_valid_config_has_safe_defaults() -> None:
    s = load_settings(BASE)
    assert s.dry_run is True and s.allow_groups is False and s.updates_enabled is False
    assert s.timezone == "Africa/Cairo" and s.super_admin_ids == (111, 222)
    assert TOKEN not in repr(s) and TOKEN not in str(s.public_summary())


@pytest.mark.parametrize("env,needle", [
    ({}, "TELEGRAM_BOT_TOKEN"),
    ({"TELEGRAM_BOT_TOKEN": "changeme"}, "real bot token"),
    ({"TELEGRAM_BOT_TOKEN": "your_token_here"}, "real bot token"),
    ({"TELEGRAM_BOT_TOKEN": TOKEN}, "SUPER_ADMIN_IDS"),
    ({"TELEGRAM_BOT_TOKEN": TOKEN, "SUPER_ADMIN_IDS": "@someone"}, "numeric"),
    ({"TELEGRAM_BOT_TOKEN": TOKEN, "SUPER_ADMIN_IDS": "-100123"}, "positive"),
])
def test_missing_or_bad_required_values_fail_with_clear_message(env: dict[str, str], needle: str) -> None:
    with pytest.raises(ConfigError) as e:
        load_settings(env)
    assert needle in str(e.value)


def test_all_errors_reported_together_and_no_secret_echoed() -> None:
    with pytest.raises(ConfigError) as e:
        load_settings({**BASE, "TZ": "Mars/Base", "BACKUP_DAILY_AT": "25:99", "BOT_LANGUAGE": "fr", "TELEGRAM_BOT_TOKEN": "bad-token-value"})
    msg = str(e.value)
    assert "TZ" in msg and "BACKUP_DAILY_AT" in msg and "BOT_LANGUAGE" in msg
    assert "bad-token-value" not in msg


def test_cairo_timezone_supported() -> None:
    assert str(load_settings({**BASE, "TZ": "Africa/Cairo"}).tz) == "Africa/Cairo"


def test_updates_require_gnode_root() -> None:
    with pytest.raises(ConfigError, match="GNODE_ROOT"):
        load_settings({**BASE, "UPDATES_ENABLED": "true"})
    assert load_settings({**BASE, "UPDATES_ENABLED": "true", "GNODE_ROOT": "/root/Gnode"}).updates_enabled


def test_secret_from_file(tmp_path: Path) -> None:
    f = tmp_path / "tok"
    f.write_text(TOKEN + "\n")
    s = load_settings({"TELEGRAM_BOT_TOKEN_FILE": str(f), "SUPER_ADMIN_IDS": "1"})
    assert s.telegram_token == TOKEN
    with pytest.raises(ConfigError, match="missing file"):
        load_settings({"TELEGRAM_BOT_TOKEN_FILE": str(tmp_path / "nope"), "SUPER_ADMIN_IDS": "1"})


def test_dotenv_does_not_override_real_environment(tmp_path: Path) -> None:
    p = tmp_path / ".env"
    p.write_text("# c\nA=1\nB='two'\nC=\"three\"\nbad line\n")
    env = {"A": "keep"}
    load_dotenv(p, env)
    assert env == {"A": "keep", "B": "two", "C": "three"}


def test_numeric_ranges_enforced() -> None:
    with pytest.raises(ConfigError, match="BACKUP_KEEP_LAST"):
        load_settings({**BASE, "BACKUP_KEEP_LAST": "0"})
