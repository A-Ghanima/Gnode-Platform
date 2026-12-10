"""Bot layer tests: real aiogram Dispatcher, real services, recorded Telegram API (no network)."""

from __future__ import annotations

import html.parser
import re
import time
from collections.abc import AsyncGenerator, AsyncIterator
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import AnswerCallbackQuery, EditMessageText, SendMessage, TelegramMethod
from aiogram.types import Chat, Message

from app.bot import i18n, ui
from app.bot.app import build_bot, build_dispatcher
from app.bot.auth import UserRateLimit
from app.bot.context import Services
from app.core.config import BackupSettings, Settings
from app.core.permissions import Actor, Role
from app.infrastructure.database.db import Database
from app.infrastructure.database.locks import LockManager
from app.services.audit_manager.service import AuditManager
from app.services.confirmation import ConfirmationService
from app.services.docker_manager import DockerManager
from app.services.notification_manager import NotificationManager
from app.services.user_manager.service import UserManager
from tests.backup_helpers import make_engine, sql_target
from tests.test_system_monitor import monitor, write_proc
from tests.update_helpers import Events, FakeDockerClient, FakeUnits, img_id

BOSS, BOSS2, ADMIN, OPER, READER, STRANGER = 1, 2, 10, 20, 30, 99
SECRET = "hunter2-supersecret-value"


class _HtmlCheck(html.parser.HTMLParser):
    """Telegram HTML subset check: balanced allowed tags, no stray entities."""

    ALLOWED = {"b", "strong", "i", "em", "u", "ins", "s", "strike", "del", "code", "pre", "a", "tg-spoiler", "blockquote"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.stack: list[str] = []
        self.bad = False

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag not in self.ALLOWED:
            self.bad = True
        self.stack.append(tag)

    def handle_endtag(self, tag: str) -> None:
        if not self.stack or self.stack[-1] != tag:
            self.bad = True
        else:
            self.stack.pop()

    def handle_entityref(self, name: str) -> None:
        if name not in ("amp", "lt", "gt", "quot"):
            self.bad = True


def assert_telegram_html(text: str) -> None:
    chk = _HtmlCheck()
    chk.feed(text)
    chk.close()
    assert not chk.bad and not chk.stack, f"invalid Telegram HTML: {text[:200]!r} stack={chk.stack}"


class RecordingSession(BaseSession):
    """Telegram stand-in with real Telegram's rules: one answer per callback query,
    4096-char message limit, valid HTML entities. Records every API call, no network."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.answered: set[str] = set()
        self.fail_edit = False

    async def close(self) -> None:
        return None

    async def make_request(self, bot: Bot, method: TelegramMethod[Any], timeout: int | None = None) -> Any:
        if isinstance(method, AnswerCallbackQuery):
            if method.callback_query_id in self.answered:
                raise TelegramBadRequest(method=method, message="query is too old and response timeout expired")
            self.answered.add(method.callback_query_id)
            assert len(method.text or "") <= 200, "callback answer text over Telegram limit"
        if isinstance(method, SendMessage | EditMessageText):
            assert len(method.text) <= 4096, f"message over 4096 chars: {len(method.text)}"
            assert_telegram_html(method.text)
            if self.fail_edit and isinstance(method, EditMessageText):
                self.calls.append((type(method).__name__, method.model_dump(exclude_none=True)))
                raise TelegramBadRequest(method=method, message="message to edit not found")
        self.calls.append((type(method).__name__, method.model_dump(exclude_none=True)))
        if isinstance(method, SendMessage | EditMessageText):
            chat_id = method.chat_id if isinstance(method, SendMessage) and isinstance(method.chat_id, int) else 1
            return Message(message_id=500 + len(self.calls), date=datetime.now(), chat=Chat(id=chat_id, type="private"), text=method.text)
        return True

    async def stream_content(self, *a: Any, **k: Any) -> AsyncGenerator[bytes, None]:
        yield b""


class FakeSender:
    async def send(self, user_id: int, text: str) -> int | None:
        return 1


class Harness:
    def __init__(self, svc: Services, docker: FakeDockerClient, session: RecordingSession, bot: Bot) -> None:
        self.svc, self.docker, self.session, self.bot = svc, docker, session, bot
        self.dp = build_dispatcher(svc, UserRateLimit(max_events=1000))
        self.n = 0

    def _user(self, uid: int) -> dict[str, Any]:
        return {"id": uid, "is_bot": False, "first_name": f"U{uid}", "username": f"u{uid}"}

    async def say(self, uid: int, text: str, chat_type: str = "private", chat_id: int | None = None) -> None:
        self.n += 1
        chat = {"id": chat_id if chat_id is not None else uid, "type": chat_type}
        await self.dp.feed_raw_update(self.bot, {"update_id": self.n, "message": {
            "message_id": self.n, "date": int(time.time()), "chat": chat, "from": self._user(uid), "text": text}})

    async def press(self, uid: int, data: str, chat_type: str = "private", chat_id: int | None = None) -> None:
        self.n += 1
        chat = {"id": chat_id if chat_id is not None else uid, "type": chat_type}
        await self.dp.feed_raw_update(self.bot, {"update_id": self.n, "callback_query": {
            "id": str(self.n), "from": self._user(uid), "chat_instance": "ci", "data": data,
            "message": {"message_id": 7, "date": int(time.time()), "chat": chat, "text": "x"}}})

    async def send_photo(self, uid: int) -> None:
        self.n += 1
        await self.dp.feed_raw_update(self.bot, {"update_id": self.n, "message": {
            "message_id": self.n, "date": int(time.time()), "chat": {"id": uid, "type": "private"},
            "from": self._user(uid), "photo": [{"file_id": "x", "file_unique_id": "y", "width": 1, "height": 1}]}})

    # ------------------------------------------------------------------ inspection
    def texts(self, method: str | None = None) -> list[str]:
        return [str(p.get("text", "")) for m, p in self.session.calls if m in (("SendMessage", "EditMessageText") if method is None else (method,))]

    def alerts(self) -> list[str]:
        return [str(p.get("text", "")) for m, p in self.session.calls if m == "AnswerCallbackQuery" and p.get("show_alert")]

    def sent_to(self, uid: int) -> list[dict[str, Any]]:
        return [p for m, p in self.session.calls if m == "SendMessage" and p.get("chat_id") == uid]

    def last_buttons(self) -> list[str]:
        for m, p in reversed(self.session.calls):
            if m in ("SendMessage", "EditMessageText") and "reply_markup" in p:
                return [b["callback_data"] for row in p["reply_markup"]["inline_keyboard"] for b in row if "callback_data" in b]
        return []

    def token(self, prefix: str = "ok:") -> str:
        for data in self.last_buttons():
            if data.startswith(prefix):
                return data
        raise AssertionError(f"no {prefix} button in {self.last_buttons()}")

    def actions(self) -> list[tuple[str, ...]]:
        return [c for c in self.docker.calls if c[0] == "action"]

    def clear(self) -> None:
        self.session.calls.clear()


def make_settings(tmp: Path, **kw: Any) -> Settings:
    base: dict[str, Any] = dict(
        telegram_token="123456:TESTTOKEN", super_admin_ids=(BOSS, BOSS2), timezone="UTC", language="en", data_dir=tmp / "data",
        backup_root=tmp / "bk", log_dir=tmp / "log", log_level="INFO", dry_run=True, allow_groups=False, allowed_group_ids=(),
        confirmation_ttl_seconds=120, docker_host=None, gnode_root=None, updates_enabled=False, scan_interval_minutes=360,
        backup=BackupSettings(targets_file=Path("x")))
    base.update(kw)
    return Settings(**base)


@pytest.fixture
async def h(db: Database, tmp_path: Path) -> AsyncIterator[Harness]:
    audit = AuditManager(db)
    users = UserManager(db, audit, [BOSS, BOSS2])
    await users.sync_roles()
    await users.ensure_bootstrap()
    for uid, role in ((ADMIN, "admin"), (OPER, "operator"), (READER, "read_only")):
        await db.execute("INSERT INTO users(telegram_id,username,display_name,role,status,created_at) VALUES (?,?,?,?,'active',?)",
                         (uid, f"u{uid}", f"U{uid}", role, time.time()))
    docker = FakeDockerClient()
    for name in ("web", "db", "gnode-ops"):
        docker.add(name, "p", name, f"x/{name}:1", img_id("a"), [], str(tmp_path))
    docker.log_text = "line1 <script>alert(1)</script>\n"
    locks = LockManager(db)
    conf = ConfirmationService(db, 120)

    async def nosleep(_: float) -> None:
        return None

    dm = DockerManager(docker=docker, db=db, locks=locks, audit=audit, confirmations=conf, is_critical=lambda c: c.name == "db",
                       protected=frozenset({"gnode-ops"}), sleep=nosleep, settle_timeout=5)
    write_proc(tmp_path / "proc", busy=100, idle=900)
    svc = Services(settings=make_settings(tmp_path), db=db, locks=locks, users=users, audit=audit, confirmations=conf,
                   notifications=NotificationManager(db, FakeSender()), backups=make_engine(db, tmp_path / "bk", [sql_target()]),
                   docker=dm, monitor=monitor(tmp_path, Events()))
    session = RecordingSession()
    yield Harness(svc, docker, session, build_bot("123456:TESTTOKEN", session))


# ====================================================================== i18n / views
def test_languages_have_identical_keys_and_every_used_key_exists() -> None:
    assert set(i18n.EN) == set(i18n.AR)
    used = set()
    for f in (Path(__file__).resolve().parent.parent / "app" / "bot").glob("*.py"):
        used |= set(re.findall(r"""\btr\(\s*\w+\s*,\s*["'](\w+)["']""", f.read_text()))
        used |= set(re.findall(r"""\(\s*["'](btn_\w+)["']\s*,""", f.read_text()))
    assert used, "scan found nothing"
    assert used <= set(i18n.EN), used - set(i18n.EN)
    for k in i18n.EN:                                            # placeholders must be identical in both languages
        assert set(re.findall(r"{(\w+)}", i18n.EN[k])) == set(re.findall(r"{(\w+)}", i18n.AR[k])), k


def test_callback_data_is_bounded_and_escaping_is_applied() -> None:
    with pytest.raises(ValueError):
        ui.cb("x" * 70)
    assert ui.chash("a" * 200) == ui.chash("a" * 200) and len(ui.chash("n")) == 10
    token = "t" * 22
    for kbm in (ui.confirm_keyboard("en", token), ui.approve_keyboard("ar", token)):
        for row in kbm.inline_keyboard:
            for b in row:
                assert b.callback_data and len(b.callback_data.encode()) <= 64
    assert ui.esc("<b>&") == "&lt;b&gt;&amp;"


# ====================================================================== authentication
async def test_unknown_user_is_recorded_pending_and_gets_no_menu(h: Harness) -> None:
    await h.say(STRANGER, "/start")
    assert i18n.EN["pending"] in h.texts()
    assert h.sent_to(BOSS) and h.sent_to(BOSS2), "super admins are notified of the access request"
    row = await h.svc.users.get(STRANGER)
    assert row and row["status"] == "pending" and row["role"] == "read_only"
    h.clear()
    await h.say(STRANGER, "/start")                              # throttled: not a message cannon
    assert h.texts() == []
    rows = await h.svc.db.fetchall("SELECT result, user_id FROM audit_events WHERE event_type='auth.rejected'")
    assert [(r["result"], r["user_id"]) for r in rows] == [("blocked", STRANGER)], "one audit row, not one per message"
    h.clear()
    await h.press(STRANGER, "m:docker")
    assert h.alerts() == [] and h.texts() == []                  # still nothing leaks to a pending user


async def test_blocked_user_is_rejected(h: Harness) -> None:
    await h.svc.users.block(Actor(BOSS, Role.SUPER_ADMIN), READER)
    await h.say(READER, "/start")
    assert h.texts() == [i18n.EN["blocked"]]
    assert h.actions() == []


async def test_groups_are_ignored_unless_allowed(h: Harness) -> None:
    await h.say(BOSS, "/start", chat_type="supergroup", chat_id=-1001)
    assert h.session.calls == []
    h.svc.settings = make_settings(Path("/nonexistent"), allow_groups=True, allowed_group_ids=(-1001,))
    await h.say(BOSS, "/start", chat_type="supergroup", chat_id=-1001)
    assert h.texts() and "Gnode" in h.texts()[0]
    h.clear()
    await h.say(BOSS, "/start", chat_type="supergroup", chat_id=-2002)           # allowed list is explicit
    assert h.session.calls == []


async def test_rate_limit_stops_floods(h: Harness) -> None:
    h.dp = build_dispatcher(h.svc, UserRateLimit(max_events=3, window=60))
    for _ in range(6):
        await h.say(BOSS, "/start")
    assert h.texts().count(i18n.EN["slow_down"]) == 1  # throttled: not one reply per message


def test_rate_limiter_window_and_memory_bound() -> None:
    t = [0.0]
    lim = UserRateLimit(max_events=2, window=10, clock=lambda: t[0])
    assert lim.allow(1) and lim.allow(1) and not lim.allow(1) and lim.allow(2)
    t[0] = 11
    assert lim.allow(1)


async def test_menu_shows_only_what_the_role_can_use(h: Harness) -> None:
    await h.say(READER, "/start")
    reader_menu = set(h.last_buttons())
    h.clear()
    await h.say(BOSS, "/start")
    boss_menu = set(h.last_buttons())
    assert {"m:status", "m:docker", "m:backup", "m:update"} <= reader_menu
    assert not {"m:users", "m:audit"} & reader_menu
    assert {"m:users", "m:audit", "m:settings"} <= boss_menu


async def test_free_text_is_never_interpreted(h: Harness) -> None:
    await h.say(BOSS, "docker rm -f web; cat /etc/shadow")
    await h.say(BOSS, "/ssh ls /")
    assert h.actions() == [] and all("Main menu" in t for t in h.texts())


# ====================================================================== docker flows
async def test_admin_restart_requires_confirmation_and_cannot_be_replayed(h: Harness) -> None:
    await h.press(ADMIN, f"d:a:restart:{ui.chash('web')}")
    assert h.actions() == []                                     # a plan was shown, nothing ran
    ok = h.token("ok:")
    await h.press(ADMIN, ok)
    assert h.actions() == [("action", "restart", "web")]
    h.clear()
    await h.press(ADMIN, ok)                                     # same button again
    assert len(h.actions()) == 1
    assert h.alerts()                                            # user is told it is no longer valid


async def test_someone_elses_confirmation_button_does_nothing(h: Harness) -> None:
    await h.press(ADMIN, f"d:a:restart:{ui.chash('web')}")
    ok = h.token("ok:")
    h.clear()
    await h.press(BOSS, ok)                                      # forwarded / guessed token from another user
    assert h.actions() == [] and h.alerts() == [i18n.EN["denied"]]


async def test_critical_service_needs_super_admin_and_second_approver(h: Harness) -> None:
    db_hash = ui.chash("db")
    await h.press(ADMIN, f"d:a:stop:{db_hash}")
    assert any("permission" in a.lower() for a in h.alerts())     # admin cannot even request it
    h.clear()
    await h.press(BOSS, f"d:a:stop:{db_hash}")
    ok = h.token("ok:")
    assert [p for p in h.sent_to(BOSS2)], "the other super admin must be asked to approve"
    assert not h.sent_to(BOSS), "the requester is not their own approver"
    h.clear()
    await h.press(BOSS, ok)                                      # before approval
    assert h.actions() == [] and h.alerts()
    h.clear()
    await h.press(BOSS, "ap:" + ok[3:])                          # requester cannot approve himself
    assert h.actions() == [] and h.alerts()
    h.clear()
    await h.press(BOSS2, "ap:" + ok[3:])
    notice = h.sent_to(BOSS)
    assert notice and any(b["callback_data"] == ok for row in notice[0]["reply_markup"]["inline_keyboard"] for b in row)
    h.clear()
    await h.press(BOSS, ok)
    assert h.actions() == [("action", "stop", "db")]


async def test_operator_can_only_request_and_needs_approval(h: Harness) -> None:
    await h.press(OPER, f"d:a:restart:{ui.chash('web')}")
    ok = h.token("ok:")
    assert h.sent_to(BOSS) and h.sent_to(BOSS2)
    assert not h.sent_to(ADMIN), "admins cannot authorise: only CRITICAL_AUTHORIZE holders are asked"
    h.clear()
    await h.press(OPER, ok)
    assert h.actions() == []
    await h.press(ADMIN, "ap:" + ok[3:])                        # an admin has no authority to approve
    assert h.actions() == []
    await h.press(BOSS, "ap:" + ok[3:])
    await h.press(OPER, ok)
    assert h.actions() == [("action", "restart", "web")]


async def test_read_only_user_cannot_control_or_run_backups(h: Harness) -> None:
    await h.press(READER, f"d:a:restart:{ui.chash('web')}")
    await h.press(READER, "b:run")
    await h.press(READER, "x:i:1")
    assert h.actions() == [] and len(h.alerts()) == 3
    assert await h.svc.db.fetchone("SELECT 1 AS x FROM backup_jobs") is None


async def test_protected_container_cannot_be_stopped_from_telegram(h: Harness) -> None:
    await h.press(BOSS, f"d:a:stop:{ui.chash('gnode-ops')}")
    assert h.actions() == []


async def test_logs_are_escaped_and_secrets_redacted(h: Harness) -> None:
    h.docker.log_text = f"x <script>alert(1)</script> PASSWORD={SECRET}\n"
    await h.press(OPER, f"d:l:{ui.chash('web')}")
    out = h.texts()[-1]
    assert "&lt;script&gt;" in out and "<script>" not in out and SECRET not in out


async def test_unknown_container_hash_and_callbacks(h: Harness) -> None:
    await h.press(BOSS, "d:i:deadbeef00")
    await h.press(BOSS, "zz:whatever")
    await h.press(BOSS, "d:a:rm:" + ui.chash("web"))
    assert h.actions() == [] and len(h.alerts()) == 3


async def test_unexpected_errors_show_a_reference_not_details(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    async def boom(*a: Any, **k: Any) -> Any:
        raise RuntimeError(f"db password={SECRET} at /srv/private/path")

    monkeypatch.setattr(h.svc.docker, "list", boom)
    await h.press(BOSS, "m:docker")
    alert = h.alerts()[0]
    assert re.search(r"ref [0-9a-f]{6}", alert) and SECRET not in alert and "/srv/private" not in alert


# ====================================================================== other menus
async def test_status_backups_and_audit_pages_render(h: Harness) -> None:
    await h.press(BOSS, "m:status")
    assert "Server status" in h.texts()[-1] and "3/3 running" in h.texts()[-1]
    await h.press(BOSS, "m:backup")
    assert "Backups" in h.texts()[-1]
    await h.press(BOSS, "m:audit")
    assert "Recent audit events" in h.texts()[-1]
    h.clear()
    await h.press(READER, "m:audit")                             # menu hidden AND refused by the service layer
    assert h.alerts() and "audit" not in " ".join(h.texts()).lower()


async def test_backup_run_from_telegram_creates_a_job(h: Harness) -> None:
    from tests.backup_helpers import ScriptedDumper
    h.svc.backups.dumpers = {"mariadb": ScriptedDumper()}        # type: ignore[dict-item]
    await h.press(OPER, "b:run")
    assert await h.svc.db.fetchone("SELECT 1 AS x FROM backup_jobs") is None, "plan first, nothing ran"
    await h.press(OPER, h.token("ok:"))
    assert "Backup" in h.texts()[-1]
    job = await h.svc.db.fetchone("SELECT status, requested_by FROM backup_jobs")
    assert job and job["requested_by"] == OPER and job["status"] in ("success", "partial")
    h.clear()
    await h.press(OPER, "b:ret")                                 # retention needs BACKUP_CONFIG: operators are refused
    assert h.alerts()
    await h.press(ADMIN, "b:ret")
    assert "Nothing was deleted" in h.texts()[-1]


async def test_users_menu_is_super_admin_only_for_changes(h: Harness) -> None:
    await h.say(STRANGER, "/start")
    await h.press(ADMIN, "m:users")
    assert not any(b.startswith("x:i:") for b in h.last_buttons()), "admins can view but not manage"
    h.clear()
    await h.press(ADMIN, f"x:a:{STRANGER}")
    assert h.alerts() and (await h.svc.users.get(STRANGER))["status"] == "pending"  # type: ignore[index]
    await h.press(BOSS, f"x:a:{STRANGER}")
    assert (await h.svc.users.get(STRANGER))["status"] == "pending", "confirmation first"  # type: ignore[index]
    await h.press(BOSS, h.token("ok:"))
    assert (await h.svc.users.get(STRANGER))["status"] == "active"                  # type: ignore[index]
    assert h.sent_to(STRANGER), "affected user is notified"
    await h.press(BOSS, f"x:r:{STRANGER}:operator")
    await h.press(BOSS, h.token("ok:"))
    assert (await h.svc.users.get(STRANGER))["role"] == "operator"                  # type: ignore[index]
    audited = await h.svc.db.fetchall("SELECT event_type FROM audit_events WHERE event_type LIKE 'user.%'")
    assert {"user.approve", "user.set_role"} <= {r["event_type"] for r in audited}


async def test_language_and_notification_settings_persist(h: Harness) -> None:
    await h.press(READER, "s:l:ar")
    assert i18n.AR["settings_title"] in h.texts()[-1]
    await h.say(READER, "/start")
    assert i18n.AR["menu"] in h.texts()[-1]
    await h.press(ADMIN, "s:n:0")
    assert await h.svc.users.get_setting(ADMIN, "notify") == "off"
    from app.services.notification_manager import default_recipients
    assert ADMIN not in await default_recipients(h.svc.db)
    await h.press(READER, "s:l:xx")                              # unsupported language is refused
    assert await h.svc.users.language_of(READER) == "ar"


async def test_updates_menu_reports_disabled_instead_of_crashing(h: Harness) -> None:
    await h.press(BOSS, "u:s")
    assert i18n.EN["updates_disabled"] in h.texts()[-1]
    await h.press(BOSS, "m:update")
    assert "Updates" in h.texts()[-1]


# ====================================================================== update flows (real UpdateEngine, fake Docker/registry)
class BotUnits(FakeUnits):
    """FakeUnits plus the checker surface the bot uses (views, scan, dismiss)."""

    def __init__(self) -> None:
        super().__init__()
        self.dismissed: list[tuple[str, str, int]] = []

    def unit_views(self) -> list[dict[str, Any]]:
        return [{"id": u.id, "name": u.name, "vk": u.vk, "critical": u.critical, "dismissed": False,
                 "status": next((s.status for _, s in u.items if s), "PENDING")} for u in self.units.values()]

    async def scan(self, units: set[str] | None = None, trigger: str = "manual") -> dict[str, Any]:
        return {"count": len(self.units), "updates": len(self.candidates()), "errors": 0}

    async def dismiss(self, unit_id: str, vk: str, user_id: int) -> None:
        self.dismissed.append((unit_id, vk, user_id))


@pytest.fixture
async def hu(h: Harness, db: Database, clock: Any, tmp_path: Path) -> tuple[Harness, Any, BotUnits]:
    from tests.test_update_engine import build
    env = await build(db, clock, tmp_path / "upd", dry_run=False)
    bu = BotUnits()
    bu.units = env.units.units                                   # shared dict: units added through `pinned_unit` are visible
    env.engine.units = bu
    h.svc.updates, h.svc.checker = env.engine, bu                # type: ignore[assignment]
    h.svc.settings = make_settings(tmp_path, updates_enabled=True, dry_run=False)
    return h, env, bu


async def test_update_list_only_offers_real_candidates(hu: tuple[Harness, Any, BotUnits]) -> None:
    from tests.test_update_engine import pinned_unit
    h, env, _ = hu
    pinned_unit(env, "web")
    await h.press(ADMIN, "m:update")
    assert "u:i:web" in h.last_buttons() and "u:A" in h.last_buttons() and "u:s" in h.last_buttons()   # regression: status case mismatch
    h.clear()
    await h.press(READER, "m:update")
    assert "u:A" not in h.last_buttons() and "u:s" not in h.last_buttons()


async def test_admin_updates_a_service_end_to_end(hu: tuple[Harness, Any, BotUnits]) -> None:
    from tests.test_update_engine import pinned_unit
    h, env, _ = hu
    cf = pinned_unit(env, "web")
    await h.press(ADMIN, "u:i:web")
    assert "1.2.3" in h.texts()[-1] and "1.2.4" in h.texts()[-1] and "u:r:web" in h.last_buttons()
    await h.press(ADMIN, "u:r:web")
    ok = h.token("ok:")
    assert "acme/web:1.2.3" in Path(cf).read_text()              # plan only so far
    await h.press(ADMIN, ok)
    assert "acme/web:1.2.4" in Path(cf).read_text()
    assert "success" in h.texts()[-1]
    h.clear()
    await h.press(ADMIN, ok)                                     # replay
    assert h.alerts()


async def test_critical_update_needs_super_admin_and_second_approver(hu: tuple[Harness, Any, BotUnits]) -> None:
    from tests.test_update_engine import pinned_unit
    h, env, _ = hu
    cf = pinned_unit(env, "core", critical=True)
    await h.press(ADMIN, "u:r:core")
    assert h.alerts() and "acme/core:1.2.3" in Path(cf).read_text()
    h.clear()
    await h.press(BOSS, "u:r:core")
    ok = h.token("ok:")
    assert h.sent_to(BOSS2) and not h.sent_to(BOSS)
    await h.press(BOSS, ok)
    assert "acme/core:1.2.3" in Path(cf).read_text()            # no second approval yet
    await h.press(BOSS2, "ap:" + ok[3:])
    await h.press(BOSS, ok)
    assert "acme/core:1.2.4" in Path(cf).read_text()


async def test_update_all_skips_critical_and_dismiss_is_audited(hu: tuple[Harness, Any, BotUnits]) -> None:
    from tests.test_update_engine import pinned_unit
    h, env, bu = hu
    plain = pinned_unit(env, "web")
    core = pinned_unit(env, "core", critical=True)
    await h.press(ADMIN, "u:A")
    assert "Skipped" in h.texts()[-1] and "Core" in h.texts()[-1]
    await h.press(ADMIN, h.token("ok:"))
    assert "acme/web:1.2.4" in Path(plain).read_text() and "acme/core:1.2.3" in Path(core).read_text()
    await h.press(OPER, "u:x:core:vk1")
    assert bu.dismissed == [("core", "vk1", OPER)]
    row = await h.svc.db.fetchone("SELECT user_id FROM audit_events WHERE event_type='update.dismiss'")
    assert row == {"user_id": OPER}
    h.clear()
    await h.press(READER, "u:x:core:vk1")
    await h.press(READER, "u:r:web")
    assert len(h.alerts()) == 2


async def test_update_buttons_fit_callback_limit_for_long_unit_ids(hu: tuple[Harness, Any, BotUnits]) -> None:
    h, env, _ = hu
    long_id = "u" * 24
    from tests.test_update_engine import pinned_unit
    pinned_unit(env, long_id)
    await h.press(ADMIN, "m:update")
    assert f"u:i:{long_id}" in h.last_buttons()
    assert all(len(b.encode()) <= 64 for b in h.last_buttons())
