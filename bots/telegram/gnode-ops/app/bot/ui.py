"""Pure view helpers: text formatting and keyboards. No I/O.

Permission *decisions* live in the services; views only hide buttons the actor cannot use
(hiding is never the control). Every dynamic string is HTML-escaped here. Callback data
stays under Telegram's 64-byte limit: container names are referenced by a short hash.
All rendered text passes through :func:`clip`, which truncates HTML safely (never splits
a tag or entity, always closes open tags) under Telegram's 4096-char limit.
"""

from __future__ import annotations

import hashlib
import html
import re
import time
from collections.abc import Iterable, Sequence
from typing import Any

from aiogram.types import InlineKeyboardButton as Btn
from aiogram.types import InlineKeyboardMarkup

from app.bot.i18n import tr
from app.core.permissions import Actor, Permission
from app.infrastructure.docker.client import ContainerInfo
from app.services.system_monitor import Snapshot
from app.services.update_manager.checker import RELEASE_AVAILABLE, UPDATE_AVAILABLE
from app.services.update_manager.models import UpdatePlan

MAX_TEXT = 3800          # Telegram's hard limit is 4096; leave room for markup
CB_LIMIT = 64
PAGE_SIZE = 15
_TAG_RE = re.compile(r"<(/?)([a-zA-Z][a-zA-Z0-9]*)(?:\s[^>]*)?>")
_ENTITY_RE = re.compile(r"&(?:[a-zA-Z][a-zA-Z0-9]+|#\d+|#x[0-9a-fA-F]+);")
_VOID = {"br", "hr"}


def esc(v: object) -> str:
    return html.escape(str(v), quote=False)


def chash(name: str) -> str:
    return hashlib.sha256(name.encode()).hexdigest()[:10]


def cb(*parts: object) -> str:
    data = ":".join(str(p) for p in parts)
    if len(data.encode()) > CB_LIMIT:
        raise ValueError(f"callback data too long: {data!r}")
    return data


def fmt_bytes(n: float) -> str:
    v = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if v < 1024 or unit == "TB":
            return f"{v:.0f} {unit}" if unit == "B" else f"{v:.1f} {unit}"
        v /= 1024
    return f"{v:.1f} TB"


def fmt_duration(seconds: float) -> str:
    s = max(0, int(seconds))
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    m = s // 60
    return (f"{d}d " if d else "") + (f"{h}h " if h or d else "") + f"{m}m"


def fmt_age(ts: float | None, now: float | None = None, lang: str = "en") -> str:
    if not ts:
        return "-"
    delta = (now if now is not None else time.time()) - ts
    if delta < 60:                       # includes future timestamps (clock skew): never nonsense durations
        return tr(lang, "just_now")
    return tr(lang, "ago", duration=fmt_duration(delta))


def clip(text: str, limit: int = MAX_TEXT) -> str:
    """Truncate HTML to ``limit`` chars without splitting tags/entities; close open tags.

    The plain-text budget is what remains after escaping, so ``&``-dense content (5x
    expansion) can no longer push the result over Telegram's limit or leave ``<pre>``
    unclosed (which Telegram rejects with 400 "can't parse entities").
    """
    if len(text) <= limit:
        return text
    marker = "\n…(truncated)"
    budget = max(0, limit - len(marker) - 40)      # room for closing tags
    out: list[str] = []
    stack: list[str] = []
    used = 0
    i = 0
    while i < len(text):
        m = _TAG_RE.match(text, i)
        if m:
            closing, name = m.group(1), m.group(2).lower()
            piece = m.group(0)
            if used + len(piece) > budget:
                break
            out.append(piece)
            used += len(piece)
            if name not in _VOID:
                if closing:
                    if name in stack:
                        while stack and stack[-1] != name:
                            stack.pop()
                        if stack:
                            stack.pop()
                else:
                    stack.append(name)
            i = m.end()
            continue
        m = _ENTITY_RE.match(text, i)
        piece = m.group(0) if m else text[i]
        if used + len(piece) > budget:
            break
        out.append(piece)
        used += len(piece)
        i += len(piece)
    out.append(marker)
    for name in reversed(stack):
        out.append(f"</{name}>")
    return "".join(out)


def esc_tail(text: str, budget: int) -> tuple[str, bool]:
    """Escape the *tail* of plain ``text`` so the escaped form fits ``budget`` chars.

    Returns (escaped, truncated?). Escaping is budgeted per character, so ``&<>``-dense
    logs stay within the limit instead of expanding past it.
    """
    if len(esc(text)) <= budget:
        return esc(text), False
    out: list[str] = []
    used = 0
    for ch in reversed(text):
        e = esc(ch)
        if used + len(e) > budget:
            break
        out.append(e)
        used += len(e)
    return "".join(reversed(out)), True


def bar(percent: float, width: int = 10) -> str:
    filled = max(0, min(width, round(percent / 100 * width)))
    return "█" * filled + "░" * (width - filled)


def kb(rows: Sequence[Sequence[Btn]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[list(r) for r in rows])


def button(text: str, *parts: object) -> Btn:
    return Btn(text=text, callback_data=cb(*parts))


def back(lang: str, to: str = "home") -> list[Btn]:
    return [button(tr(lang, "btn_back"), "m", to)]


def _page(items: list[Any], page: int, size: int = PAGE_SIZE) -> tuple[list[Any], int, int]:
    pages = max(1, (len(items) + size - 1) // size)
    page = min(max(0, page), pages - 1)
    return items[page * size:(page + 1) * size], page, pages


def _nav(lang: str, menu: str, page: int, pages: int, shown: int, total: int) -> tuple[str, list[Btn] | None]:
    if pages <= 1:
        return "", None
    row: list[Btn] = []
    if page > 0:
        row.append(button("‹", "m", menu, page - 1))
    if page < pages - 1:
        row.append(button("›", "m", menu, page + 1))
    note = esc(tr(lang, "showing", shown=shown, total=total, page=page + 1, pages=pages))
    return note, row or None


# ---------------------------------------------------------------------------------------------------- menus
def main_menu(lang: str, actor: Actor) -> tuple[str, InlineKeyboardMarkup]:
    rows: list[list[Btn]] = []
    pairs: list[tuple[str, str, Permission]] = [
        ("btn_status", "status", Permission.STATUS_VIEW), ("btn_docker", "docker", Permission.DOCKER_VIEW),
        ("btn_backup", "backup", Permission.BACKUP_VIEW), ("btn_update", "update", Permission.UPDATE_VIEW),
        ("btn_audit", "audit", Permission.AUDIT_VIEW), ("btn_users", "users", Permission.USER_VIEW),
        ("btn_settings", "settings", Permission.SETTINGS_VIEW), ("btn_help", "help", Permission.STATUS_VIEW),
    ]
    row: list[Btn] = []
    for label, target, perm in pairs:
        if actor.has(perm):
            row.append(button(tr(lang, label), "m", target))
            if len(row) == 2:
                rows.append(row)
                row = []
    if row:
        rows.append(row)
    return f"<b>{esc(tr(lang, 'title'))}</b>\n{esc(tr(lang, 'menu'))}", kb(rows)


def help_view(lang: str) -> tuple[str, InlineKeyboardMarkup]:
    return esc(tr(lang, "help")), kb([back(lang)])


def status_view(lang: str, snap: Snapshot, running: int, total: int, unhealthy: int, backups_ok: int, backups_total: int,
                updates: int | None, docker_down: bool = False) -> tuple[str, InlineKeyboardMarkup]:
    lines = [f"<b>{esc(tr(lang, 'status_title'))}</b>",
             f"{esc(tr(lang, 'cpu'))}: {snap.cpu_percent:.0f}% {bar(snap.cpu_percent)}",
             f"{esc(tr(lang, 'memory'))}: {snap.mem_percent:.0f}% {bar(snap.mem_percent)} ({fmt_bytes(snap.mem_total - snap.mem_available)}/{fmt_bytes(snap.mem_total)})",
             f"{esc(tr(lang, 'load'))}: {snap.load[0]:.2f} {snap.load[1]:.2f} {snap.load[2]:.2f} ({snap.cpus} cpu)",
             f"{esc(tr(lang, 'uptime'))}: {fmt_duration(snap.uptime_seconds)}"]
    if snap.power.battery_percent is not None or snap.power.ac_online is not None:
        batt = f"{snap.power.battery_percent:.0f}%" if snap.power.battery_percent is not None else "?"
        state = tr(lang, "charger_off") if snap.power.ac_online is False else tr(lang, "charger_on")
        lines.append(f"{esc(tr(lang, 'battery'))}: {batt} ({esc(state)})")
    for d in snap.disks:
        lines.append(f"{esc(tr(lang, 'disk'))} <code>{esc(d.path)}</code>: {d.percent:.0f}% {bar(d.percent)} ({fmt_bytes(d.used)}/{fmt_bytes(d.total)})")
    if docker_down:
        lines.append(esc(tr(lang, "docker_down_note")))
    else:
        lines.append(esc(tr(lang, "containers_summary", running=running, total=total, unhealthy=unhealthy)))
    lines.append(esc(tr(lang, "backup_summary", ok=backups_ok, total=backups_total)))
    if updates is not None:
        lines.append(esc(tr(lang, "update_summary", n=updates)))
    return clip("\n".join(lines)), kb([back(lang)])


# ---------------------------------------------------------------------------------------------------- docker
def _state_icon(c: ContainerInfo) -> str:
    if c.restarting or c.health == "unhealthy":
        return "🟠"
    return "🟢" if c.running else "🔴"


def docker_list_view(lang: str, ctrs: Iterable[ContainerInfo], page: int = 0) -> tuple[str, InlineKeyboardMarkup]:
    cl = list(ctrs)
    if not cl:
        return esc(tr(lang, "no_containers")), kb([back(lang)])
    shown, page, pages = _page(cl, page)
    rows: list[list[Btn]] = []
    lines = [f"<b>{esc(tr(lang, 'btn_docker'))}</b>"]
    for c in shown:
        lines.append(f"{_state_icon(c)} <code>{esc(c.name)}</code> {esc(c.state or '?')}" + (f" ({esc(c.health)})" if c.health else ""))
        rows.append([button(f"{_state_icon(c)} {c.name}"[:40], "d", "i", chash(c.name))])
    note, nav = _nav(lang, "docker", page, pages, len(shown), len(cl))
    if note:
        lines.append(note)
    if nav:
        rows.append(nav)
    rows.append(back(lang))
    return clip("\n".join(lines)), kb(rows)


def docker_info_view(lang: str, c: ContainerInfo, actor: Actor) -> tuple[str, InlineKeyboardMarkup]:
    h = chash(c.name)
    text = "\n".join([
        f"<b>{esc(tr(lang, 'container'))}: {esc(c.name)}</b> {_state_icon(c)}",
        f"{esc(tr(lang, 'state'))}: {esc(c.state or '?')}   {esc(tr(lang, 'health'))}: {esc(c.health or 'n/a')}",
        f"{esc(tr(lang, 'image'))}: <code>{esc(c.image_ref)}</code>",
        f"{esc(tr(lang, 'restarts'))}: {c.restart_count}",
        f"{esc(tr(lang, 'project'))}: {esc(c.project or '-')}",
    ])
    rows: list[list[Btn]] = []
    if actor.has(Permission.LOGS_VIEW):
        rows.append([button(tr(lang, "btn_logs"), "d", "l", h)])
    if actor.has(Permission.DOCKER_CONTROL) or actor.has(Permission.DOCKER_REQUEST):
        rows.append([button(tr(lang, "btn_start"), "d", "a", "start", h), button(tr(lang, "btn_stop"), "d", "a", "stop", h),
                     button(tr(lang, "btn_restart"), "d", "a", "restart", h)])
    rows.append(back(lang, "docker"))
    return clip(text), kb(rows)


def logs_view(lang: str, name: str, text: str) -> tuple[str, InlineKeyboardMarkup]:
    body, truncated = esc_tail(text, 3200) if text else (esc(tr(lang, "empty_logs")), False)
    note = f"\n{esc(tr(lang, 'truncated_note'))}" if truncated else ""
    out = f"<b>{esc(tr(lang, 'container'))}: {esc(name)}</b>{note}\n<pre>{body}</pre>"
    return clip(out), kb([[button(tr(lang, "btn_back"), "d", "i", chash(name))]])


# ---------------------------------------------------------------------------------------------------- confirmations
def confirm_keyboard(lang: str, token: str) -> InlineKeyboardMarkup:
    return kb([[button(tr(lang, "btn_confirm"), "ok", token), button(tr(lang, "btn_cancel"), "no", token)]])


def approve_keyboard(lang: str, token: str) -> InlineKeyboardMarkup:
    """Second-approver keyboard: Approve / Reject (reject really cancels; it is not the requester's Cancel)."""
    return kb([[button(tr(lang, "btn_approve"), "ap", token), button(tr(lang, "btn_reject"), "rj", token)]])


def mode_line(lang: str, dry_run: bool) -> str:
    return esc(tr(lang, "dry_run_on" if dry_run else "dry_run_off"))


# ---------------------------------------------------------------------------------------------------- backups
def backup_view(lang: str, summary: list[dict[str, Any]], actor: Actor, now: float | None = None) -> tuple[str, InlineKeyboardMarkup]:
    lines = [f"<b>{esc(tr(lang, 'backup_title'))}</b>"]
    if not summary:
        lines.append(esc(tr(lang, "backup_none")))
    for s in summary:
        icon = "✅" if s["last_at"] and s["verify"] == "ok" else ("⚠️" if s["last_at"] else "❌")
        lines.append(f"{icon} <code>{esc(s['target'])}</code> {esc(s['type'])}: {esc(fmt_age(s['last_at'], now, lang))}, "
                     f"{fmt_bytes(s['last_size'])}, {esc(tr(lang, 'kept_count', n=s['count']))}" + (" 🔒" if s["critical"] else ""))
    rows: list[list[Btn]] = []
    first: list[Btn] = []
    if actor.has(Permission.BACKUP_RUN):
        first.append(button(tr(lang, "btn_backup_run"), "b", "run"))
    if actor.has(Permission.BACKUP_VERIFY):
        first.append(button(tr(lang, "btn_backup_verify"), "b", "ver"))
    if first:
        rows.append(first)
    second: list[Btn] = []
    if actor.has(Permission.BACKUP_VIEW):
        second.append(button(tr(lang, "btn_backup_jobs"), "b", "jobs"))
    if actor.has(Permission.BACKUP_CONFIG):
        second.append(button(tr(lang, "btn_backup_ret"), "b", "ret"))
    if second:
        rows.append(second)
    rows.append(back(lang))
    return clip("\n".join(lines)), kb(rows)


# ---------------------------------------------------------------------------------------------------- updates
def update_list_view(lang: str, views: list[dict[str, Any]], actor: Actor, enabled: bool, dry_run: bool,
                     page: int = 0) -> tuple[str, InlineKeyboardMarkup]:
    lines = [f"<b>{esc(tr(lang, 'update_title'))}</b>", mode_line(lang, dry_run)]
    rows: list[list[Btn]] = []
    if not enabled:
        lines.append(esc(tr(lang, "updates_disabled")))
    pending = [v for v in views if v["status"] in (UPDATE_AVAILABLE, RELEASE_AVAILABLE) and not v["dismissed"]]
    if not pending:
        lines.append(esc(tr(lang, "no_updates")))
    shown, page, pages = _page(pending, page)
    for v in shown:
        lines.append(f"• <code>{esc(v['name'])}</code> {esc(v['status'])}" + (" 🔒" if v["critical"] else ""))
        rows.append([button(f"{v['name']}"[:40], "u", "i", v["id"])])
    note, nav = _nav(lang, "update", page, pages, len(shown), len(pending))
    if note:
        lines.append(note)
    if nav:
        rows.append(nav)
    ctl: list[Btn] = []
    if actor.has(Permission.UPDATE_CHECK):
        ctl.append(button(tr(lang, "btn_check_now"), "u", "s"))
    if actor.has(Permission.UPDATE_EXECUTE) and pending:
        ctl.append(button(tr(lang, "btn_update_all"), "u", "A"))
    if ctl:
        rows.append(ctl)
    rows.append(back(lang))
    return clip("\n".join(lines)), kb(rows)


def plan_text(lang: str, plan: UpdatePlan) -> str:
    lines = [f"<b>{esc(plan.name or plan.unit_id)}</b>" + (" 🔒" if plan.critical else ""), mode_line(lang, plan.dry_run)]
    for m in plan.members:
        lines.append(f"• {esc(m.item.name)}: <code>{esc(m.cur or '?')}</code> → <code>{esc(m.target or '?')}</code> ({esc(m.mode)})")
    for title, items in (("blockers", plan.blockers), ("warnings", plan.warnings), ("checks", plan.checks)):
        if items:
            lines.append(f"<b>{esc(tr(lang, title))}</b>")
            lines.extend(f"- {esc(x)}" for x in items[:12])
            if len(items) > 12:
                lines.append(esc(tr(lang, "showing", shown=12, total=len(items), page=1, pages=1)))
    if plan.critical:
        lines.append(esc(tr(lang, "critical_note")))
    return clip("\n".join(lines))


def unit_keyboard(lang: str, unit_id: str, actor: Actor, runnable: bool, vk: str = "") -> InlineKeyboardMarkup:
    rows: list[list[Btn]] = []
    ctl: list[Btn] = []
    if actor.has(Permission.UPDATE_EXECUTE) and runnable:
        ctl.append(button(tr(lang, "btn_do_update"), "u", "r", unit_id))
    # Dismiss is bound to the version key that was displayed, and only for roles that may use it.
    if actor.has(Permission.UPDATE_CHECK) and vk:
        ctl.append(button(tr(lang, "btn_dismiss"), "u", "x", unit_id, vk))
    if ctl:
        rows.append(ctl)
    rows.append(back(lang, "update"))
    return kb(rows)


# ---------------------------------------------------------------------------------------------------- audit / users / settings
def audit_view(lang: str, rows_: list[dict[str, Any]], has_next: bool = False,
               next_cursor: int | None = None, is_first: bool = True) -> tuple[str, InlineKeyboardMarkup]:
    """Cursor-paginated audit list (stable under inserts, unlike offsets). Times are UTC and labelled."""
    lines = [f"<b>{esc(tr(lang, 'audit_title'))}</b>", esc(tr(lang, "audit_utc"))]
    for r in rows_:
        ts = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(r["created_at"]))
        lines.append(f"<code>{ts}</code> #{r['id']} {esc(r['event_type'])} {esc(r['target'] or '')} "
                     f"[{esc(r['result'])}] u={r['user_id']}")
    nav: list[Btn] = []
    if not is_first:
        nav.append(button("‹", "a", "f"))
    if has_next and next_cursor is not None:
        nav.append(button("›", "a", "c", next_cursor))
    out = [nav] if nav else []
    out.append(back(lang))
    return clip("\n".join(lines)), kb(out)


_STATUS_ORDER = {"pending": 0, "blocked": 1, "active": 2}


def users_view(lang: str, users: list[dict[str, Any]], actor: Actor, page: int = 0) -> tuple[str, InlineKeyboardMarkup]:
    ordered = sorted(users, key=lambda u: (_STATUS_ORDER.get(str(u["status"]), 3), str(u["created_at"])))
    shown, page, pages = _page(ordered, page)
    lines = [f"<b>{esc(tr(lang, 'users_title'))}</b>"]
    rows: list[list[Btn]] = []
    for u in shown:
        name = u["username"] or u["display_name"] or str(u["telegram_id"])
        lines.append(f"<code>{u['telegram_id']}</code> {esc(name)} — {esc(u['role'])}/{esc(u['status'])}")
        if actor.has(Permission.USER_MANAGE) and u["telegram_id"] != actor.user_id:
            rows.append([button(f"{name}"[:36], "x", "i", u["telegram_id"])])
    note, nav = _nav(lang, "users", page, pages, len(shown), len(ordered))
    if note:
        lines.append(note)
    if nav:
        rows.append(nav)
    rows.append(back(lang))
    return clip("\n".join(lines)), kb(rows)


def user_detail_view(lang: str, u: dict[str, Any], actor: Actor | None = None) -> tuple[str, InlineKeyboardMarkup]:
    uid = u["telegram_id"]
    text = f"<code>{uid}</code> {esc(u['username'] or u['display_name'] or '')}\n{esc(u['role'])}/{esc(u['status'])}"
    rows: list[list[Btn]] = []
    if actor is None or actor.has(Permission.USER_MANAGE):
        if u["status"] == "pending":
            rows.append([button(tr(lang, "btn_approve"), "x", "a", uid)])
        if u["status"] == "active":
            rows.append([button(tr(lang, "btn_user_read"), "x", "r", uid, "read_only"),
                         button(tr(lang, "btn_user_op"), "x", "r", uid, "operator"),
                         button(tr(lang, "btn_user_admin"), "x", "r", uid, "admin")])
        # Explicit block/unblock (never a toggle read at press time).
        if u["status"] == "blocked":
            rows.append([button(tr(lang, "btn_user_unblock"), "x", "unb", uid)])
        else:
            rows.append([button(tr(lang, "btn_user_block"), "x", "blk", uid)])
    rows.append(back(lang, "users"))
    return clip(text), kb(rows)


def settings_view(lang: str, notify_on: bool) -> tuple[str, InlineKeyboardMarkup]:
    text = (f"<b>{esc(tr(lang, 'settings_title'))}</b>\n{esc(tr(lang, 'language'))}: {esc(lang)}\n"
            f"{esc(tr(lang, 'notifications'))}: {esc(tr(lang, 'on' if notify_on else 'off'))}")
    rows = [[button("English", "s", "l", "en"), button("العربية", "s", "l", "ar")],
            [button(tr(lang, "btn_notify_off" if notify_on else "btn_notify_on"), "s", "n", 0 if notify_on else 1)], back(lang)]
    return clip(text), kb(rows)
