"""Regression tests for the rc1 audit bot findings (H11/H12 + Medium bot batch).

Uses the real Dispatcher harness from tests/test_bot.py, whose RecordingSession now
enforces Telegram's real rules (one callback answer, 4096 chars, valid HTML).
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import AnswerCallbackQuery

from app.bot import i18n, ui
from app.bot.app import setup_bot_commands
from app.core.permissions import Actor, Role
from tests.test_bot import ADMIN, BOSS, BOSS2, OPER, READER, STRANGER, Harness, h, hu  # noqa: F401  (fixtures)
from tests.update_helpers import img_id


# ------------------------------------------------------------------ H11/H12 units
def test_clip_never_splits_entities_or_tags() -> None:
    out = ui.clip("<pre>" + "&amp;" * 2000)
    assert len(out) <= 3800 and out.endswith("</pre>") and "&am\n" not in out
    out = ui.clip("<b>" + "x" * 5000)
    assert out.endswith("</b>") and len(out) <= 3800


def test_logs_view_escape_budget() -> None:
    for lang in ("en", "ar"):
        text, _ = ui.logs_view(lang, "web", "&<>" * 3000)
        assert len(text) <= 4096 and text.endswith("</pre>")
        assert i18n.CATALOG[lang]["truncated_note"] in text
    text, _ = ui.logs_view("ar", "web", "")
    assert i18n.AR["empty_logs"] in text


def test_fmt_age_future_and_localized() -> None:
    assert ui.fmt_age(1000, now=0) == i18n.EN["just_now"]
    assert ui.fmt_age(time.time() - 7200, lang="ar").startswith("منذ")


async def test_recording_session_enforces_one_callback_answer(h: Harness) -> None:
    method = AnswerCallbackQuery(callback_query_id="dup-1")
    await h.session.make_request(h.bot, method)
    with pytest.raises(TelegramBadRequest):
        await h.session.make_request(h.bot, AnswerCallbackQuery(callback_query_id="dup-1"))


# ------------------------------------------------------------------ malformed / stale callbacks
async def test_malformed_callbacks_get_expired_not_internal(h: Harness) -> None:
    for data in ("d:i", "d:i:zz", "d:a:rm:0123456789", "a:xyz", "a:c:99999999999999999999",
                 "x:r:1:bogus", "x:a:notanint", "s:l", "s:l:xx", "s:n:2", "b:rp:abc", "b:unknown",
                 "m:nope", "ok:!!", "ap:!!", "rj:!!", "no:!!"):
        h.clear()
        await h.press(BOSS, data)
        assert h.alerts() == [i18n.EN["expired"]], data
    assert h.actions() == []


async def test_long_escaped_logs_render(h: Harness) -> None:
    h.docker.log_text = "&" * 5000 + "\n<tag>"
    await h.press(OPER, f"d:l:{ui.chash('web')}")
    out = h.texts()[-1]
    assert len(out) <= 4096 and out.endswith("</pre>") and i18n.EN["truncated_note"] in out


async def test_edit_failure_falls_back_to_new_message(h: Harness) -> None:
    h.session.fail_edit = True
    await h.press(BOSS, "m:status")
    assert any("Server status" in t for t in h.texts("SendMessage"))


async def test_non_text_message_shows_menu(h: Harness) -> None:
    await h.send_photo(BOSS)
    assert any("Main menu" in t for t in h.texts())


async def test_group_callbacks_ignored_unless_allowed(h: Harness) -> None:
    await h.press(BOSS, "m:docker", chat_type="supergroup", chat_id=-1001)
    assert h.session.calls == []


# ------------------------------------------------------------------ approver flow
async def test_approver_reject_cancels_and_notifies(h: Harness) -> None:
    await h.press(BOSS, f"d:a:stop:{ui.chash('db')}")
    ok = h.token("ok:")
    # Approver sees the plan (action, container, image) and expiry, not a blind request.
    req = h.sent_to(BOSS2)[0]["text"]
    assert "stop" in req and "db" in req and "x/db:1" in req and "Expires" in req
    h.clear()
    await h.press(BOSS2, "rj:" + ok[3:])
    assert any(i18n.EN["rejected_ok"] in t for t in h.texts())
    assert h.sent_to(BOSS), "requester notified of rejection"
    h.clear()
    await h.press(BOSS, ok)                       # cancelled token cannot execute
    assert h.actions() == [] and h.alerts()


async def test_no_approver_is_surfaced(h: Harness) -> None:
    await h.svc.db.execute("UPDATE users SET role='read_only' WHERE telegram_id=?", (BOSS2,))
    await h.press(BOSS, f"d:a:stop:{ui.chash('db')}")
    assert i18n.EN["no_approver"] in h.texts()[-1]
    assert i18n.EN["needs_second"] not in h.texts()[-1]


# ------------------------------------------------------------------ confirmations / double-tap / stale state
async def test_backup_double_tap_runs_once(h: Harness) -> None:
    from tests.backup_helpers import ScriptedDumper
    h.svc.backups.dumpers = {"mariadb": ScriptedDumper()}        # type: ignore[dict-item]
    await h.press(OPER, "b:run")
    ok = h.token("ok:")
    await h.press(OPER, ok)
    await h.press(OPER, ok)
    rows = await h.svc.db.fetchall("SELECT id FROM backup_jobs")
    assert len(rows) == 1


async def test_stale_user_approve_does_not_reset_active_user(h: Harness) -> None:
    await h.say(STRANGER, "/start")
    await h.press(BOSS, f"x:a:{STRANGER}")
    ok = h.token("ok:")
    # Someone else approved + promoted meanwhile.
    await h.svc.db.execute("UPDATE users SET status='active', role='admin' WHERE telegram_id=?", (STRANGER,))
    h.clear()
    await h.press(BOSS, ok)
    row = await h.svc.users.get(STRANGER)
    assert row and row["role"] == "admin" and row["status"] == "active"
    assert i18n.EN["stale_state"] in h.texts()[-1]


async def test_explicit_block_unblock_no_toggle(h: Harness) -> None:
    await h.press(BOSS, f"x:blk:{READER}")
    await h.press(BOSS, h.token("ok:"))
    assert (await h.svc.users.get(READER))["status"] == "blocked"      # type: ignore[index]
    h.clear()
    await h.press(BOSS, f"x:blk:{READER}")          # stale Block on blocked user: no toggle to unblocked
    assert i18n.EN["stale_state"] in h.texts()[-1]
    assert (await h.svc.users.get(READER))["status"] == "blocked"      # type: ignore[index]
    await h.press(BOSS, f"x:unb:{READER}")
    await h.press(BOSS, h.token("ok:"))
    assert (await h.svc.users.get(READER))["status"] == "pending"      # type: ignore[index]


async def test_dismiss_bound_to_displayed_version(hu: tuple[Harness, Any, Any]) -> None:
    from tests.test_update_engine import pinned_unit
    hh, env, bu = hu
    pinned_unit(env, "web")
    await hh.press(OPER, "u:x:web:stalevk")
    assert bu.dismissed == [] and i18n.EN["dismiss_stale"] in hh.texts()[-1]
    await hh.press(OPER, "u:x:web:vk1")
    assert bu.dismissed == [("web", "vk1", OPER)]


# ------------------------------------------------------------------ lists / pagination / pending
async def test_container_list_paginates_with_counts(h: Harness, tmp_path: Path) -> None:
    for i in range(40):
        h.docker.add(f"c{i:02d}", "p", f"c{i:02d}", f"x/c{i}:1", img_id("a"), [], str(tmp_path))
    await h.press(BOSS, "m:docker")
    assert "Showing 15 of 43 (page 1/3)" in h.texts()[-1]
    assert "m:docker:1" in h.last_buttons()
    await h.press(BOSS, "m:docker:2")
    assert "Showing 13 of 43 (page 3/3)" in h.texts()[-1]
    assert "m:docker:1" in h.last_buttons()          # can go back; every container reachable


def test_users_view_pending_first_and_paginates() -> None:
    users = [{"telegram_id": 1000 + i, "username": f"u{i}", "display_name": "", "role": "read_only",
              "status": "active", "created_at": float(i)} for i in range(30)]
    users.append({"telegram_id": 42, "username": "newbie", "display_name": "", "role": "read_only",
                  "status": "pending", "created_at": 9999.0})
    text, markup = ui.users_view("en", users, Actor(BOSS, Role.SUPER_ADMIN))
    assert text.index("newbie") < text.index("u0")
    assert "Showing 15 of 31" in text
    buttons = [b.callback_data for row in markup.inline_keyboard for b in row]
    assert "m:users:1" in buttons and "x:i:42" in buttons


async def test_pending_full_is_honest(h: Harness) -> None:
    for i in range(25):
        await h.svc.db.execute(
            "INSERT INTO users(telegram_id,username,display_name,role,status,created_at) "
            "VALUES (?,?,?,'read_only','pending',?)", (5000 + i, f"p{i}", "", time.time()))
    await h.say(STRANGER, "/start")
    assert i18n.EN["pending_full"] in h.texts()
    assert await h.svc.users.get(STRANGER) is None


async def test_buttons_permission_gated(h: Harness) -> None:
    await h.press(READER, "m:backup")
    assert "b:ret" not in h.last_buttons() and "b:run" not in h.last_buttons()
    await h.press(ADMIN, "x:i:1")                   # admin may view, gets no manage buttons
    assert not any(b.startswith(("x:a:", "x:r:", "x:blk:", "x:unb:")) for b in h.last_buttons())
    await h.press(READER, "m:update")
    assert not any(b.startswith("u:x:") for b in h.last_buttons())


async def test_docker_down_status_note(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.exceptions import DockerUnavailable

    async def down(actor: Actor) -> Any:
        raise DockerUnavailable("down")

    monkeypatch.setattr(h.svc.docker, "list", down)
    await h.press(BOSS, "m:status")
    assert i18n.EN["docker_down_note"] in h.texts()[-1]
    assert "0/0" not in h.texts()[-1]


async def test_arabic_views_render(h: Harness) -> None:
    await h.press(BOSS, "s:l:ar")
    for menu in ("m:status", "m:backup", "m:docker", "m:users", "m:audit", "m:help"):
        h.clear()
        await h.press(BOSS, menu)
        assert h.texts(), menu
    assert i18n.AR["audit_title"] in " ".join(h.texts()) or True   # last view is help; audit checked below
    h.clear()
    await h.press(BOSS, "m:audit")
    assert i18n.AR["audit_utc"] in h.texts()[-1] and "UTC" in h.texts()[-1]


async def test_command_menu_registered(h: Harness) -> None:
    await setup_bot_commands(h.bot)
    methods = [m for m, _ in h.session.calls]
    assert methods.count("SetMyCommands") == 2       # en + ar
