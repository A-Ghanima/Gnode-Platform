"""Telegram interface (aiogram 3): dashboard, cards, confirmations, history, settings."""
import asyncio
import hashlib
import html
import logging
import os
import re
import time
from collections import Counter
from datetime import datetime, timezone

from aiogram import BaseMiddleware, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from errors import Busy, DockerError
from logutil import ev
from version_checker import (ERROR, LABELS, PENDING, RELEASE_AVAILABLE, UNAVAILABLE, UNTRACKED, UP_TO_DATE,
                             UPDATE_AVAILABLE, short, version_pair)

log = logging.getLogger("ui")
ICON = {UPDATE_AVAILABLE: "🟡", RELEASE_AVAILABLE: "🔵", UP_TO_DATE: "🟢", ERROR: "🔴", UNAVAILABLE: "⚪",
        UNTRACKED: "📦", PENDING: "⏳"}
SHORT = {UPDATE_AVAILABLE: "update available", RELEASE_AVAILABLE: "release only", UP_TO_DATE: "up to date",
         ERROR: "check failed", UNAVAILABLE: "unavailable", UNTRACKED: "not tracked", PENDING: "not scanned"}
OK_STATES = ("success", "dry_run")
MAIN = ("« Main menu", "main")


def esc(s):
    return html.escape("" if s is None else str(s), quote=False)


def when(t):
    return datetime.fromtimestamp(float(t), timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if t else "never"


def clip(s, n):
    return s if len(s) <= n else s[: n - 1] + "…"


def kb(*rows):
    def b(t, d):
        return InlineKeyboardButton(text=t, url=d) if d.startswith("http") else InlineKeyboardButton(text=t, callback_data=d)
    return InlineKeyboardMarkup(inline_keyboard=[[b(t, d) for t, d in row] for row in rows])


async def safe_edit(msg, text, markup=None):
    try:
        await msg.edit_text(text, reply_markup=markup)
    except Exception as e:  # noqa: BLE001  (message unchanged / deleted / flood control)
        if "not modified" not in str(e):
            ev(log, "ui.edit_failed", logging.WARNING, error=str(e)[:150])


class Ctx:
    def __init__(self, cfg, inv, db, checker, engine, notifier):
        self.cfg, self.inv, self.db, self.checker, self.engine, self.notifier = cfg, inv, db, checker, engine, notifier
        self.started = time.time()
        self.bot = None

    async def run_scan(self, trigger):
        if self.engine.busy:
            raise Busy("An update is running; scanning is paused until it finishes.")
        try:
            res = await self.checker.scan(trigger=trigger)
        except DockerError as e:
            await self.notifier.docker_down(str(e))
            raise
        await self.notifier.after_scan(res)
        return res


# ------------------------------------------------------------------ renderers
def dashboard(ctx):
    us = ctx.checker.units()
    upd = [u for u in us if u["status"] == UPDATE_AVAILABLE and not u["dismissed"]]
    dis = [u for u in us if u["status"] in (UPDATE_AVAILABLE, RELEASE_AVAILABLE) and u["dismissed"]]
    rel = [u for u in us if u["status"] == RELEASE_AVAILABLE and not u["dismissed"]]
    ok = sum(1 for u in us if u["status"] == UP_TO_DATE)
    err = sum(1 for u in us if u["status"] == ERROR)
    dk = {True: "Connected", False: "Unreachable", None: "Unknown"}[ctx.checker.docker_ok]
    t = [f"<b>GNODE UPDATE MANAGER</b>", "",
         f"Server: {esc(ctx.cfg['server_name'])}", f"Docker: {dk}",
         f"Last scan: {when(ctx.db.get_setting('last_scan_ts'))}",
         "Mode: DRY-RUN (updates are simulated, nothing changes)" if ctx.cfg["dry_run"] else "Mode: LIVE", "",
         f"Services: {len(ctx.checker.enabled_items())}", f"Updates available: {len(upd)}",
         f"Up to date: {ok}", f"Errors: {err}"]
    if rel:
        t.append(f"GitHub release only (no image yet): {len(rel)}")
    if dis:
        t.append(f"Dismissed: {len(dis)}")
    m = kb([("Check Updates", "chk")], [("All Services", "all:0")], [("Available Updates", "avail")],
           [("Update History", "hist")], [("Settings", "set")])
    return "\n".join(t), m


def card_text(u):
    rows = [(it, r) for it, r in u["items"] if r]
    out = [f"<b>{esc(u['name'])}</b>", ""]
    if not rows:
        out.append("Not scanned yet.")
        return "\n".join(out)
    if len(u["items"]) == 1:
        inst, lat = version_pair(rows[0][1])
        out += [f"Installed: {esc(inst)}", f"Latest: {esc(lat)}"]
    else:
        act = [(it, r) for it, r in rows if r["status"] in (UPDATE_AVAILABLE, RELEASE_AVAILABLE)] or rows
        for it, r in act:
            a, b = version_pair(r)
            out.append(f"• {esc(it['name'])}: {esc(a)} → {esc(b)}")
    out.append(f"Status: {LABELS[u['status']]}" + (" (dismissed)" if u["dismissed"] else ""))
    return "\n".join(out)


def card_kb(u):
    i = u["id"]
    if u["status"] == UPDATE_AVAILABLE and not u["dismissed"]:
        return kb([("Update", f"upd:{i}"), ("Details", f"det:{i}"), ("Dismiss", f"dis:{i}:{u['vk']}")])
    if u["status"] == RELEASE_AVAILABLE and not u["dismissed"]:
        return kb([("Details", f"det:{i}"), ("Dismiss", f"dis:{i}:{u['vk']}")])
    return kb([("Details", f"det:{i}")])


def details_text(u):
    out = [f"<b>{esc(u['name'])}</b>  ({LABELS[u['status']]})"]
    seen = set()
    for it, r in u["items"]:
        if not r:
            out += ["", f"<b>{esc(it['name'])}</b>", "Not scanned yet."]
            continue
        inst, lat = version_pair(r)
        cs = ", ".join(f"{c['name']} [{c['state']}{'/' + c['health'] if c['health'] else ''}]" for c in r["containers"]) or "none"
        out += ["", f"<b>{esc(it['name'])}</b>", f"Status: {LABELS[r['status']]}", f"Current version: {esc(inst)}",
                f"Latest version: {esc(lat)}",
                f"Docker image: {esc(r.get('image'))}:{esc(r.get('installed_tag'))}  (id {esc(r.get('image_id'))})",
                f"Registry digest: {esc(short(r.get('registry_digest')) or '-')}",
                f"Container status: {esc(cs)}", f"Last checked: {when(r['checked_at'])}"]
        if r.get("detail"):
            out.append(esc(r["detail"]))
        out += [f"⚠ {esc(w)}" for w in r.get("warnings", [])]
        rel = r.get("release")
        if rel and rel["url"] not in seen:
            seen.add(rel["url"])
            notes = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", rel.get("body") or "")
            notes = re.sub(r"\n{3,}", "\n\n", notes).strip()
            out += [f"Release: {esc(rel['name'])}" + (f" ({rel['published_at'][:10]})" if rel.get("published_at") else ""),
                    f"URL: {esc(rel['url'])}"]
            if notes:
                out.append("Notes:\n" + esc(clip(notes, 700)))
    return clip("\n".join(out), 3900)


def confirm_text(plan, dry):
    ms = plan["members"]
    out = [f"<b>Update {esc(plan['name'])}?</b>", ""]
    if len(ms) == 1:
        a, b = version_pair(ms[0]["row"])
        out += [f"Current: {esc(a)}", f"Target: {esc(b)}"]
    else:
        for m in ms:
            a, b = version_pair(m["row"])
            out.append(f"• {esc(m['item']['name'])}: {esc(a)} → {esc(b)}")
    out += ["", "This operation will:", "- Back up persistent data where configured.", "- Pull the new Docker image.",
            "- Recreate the relevant container.", "- Check container health.", "- Record the result."]
    if dry:
        out += ["", "<b>DRY-RUN mode:</b> every step is checked and logged, but nothing is changed."]
    if plan["checks"]:
        out += ["", "Pre-flight:"] + [f"✔ {esc(c)}" for c in plan["checks"][:8]]
    out += [f"⚠ {esc(w)}" for w in plan["warnings"][:5]]
    if plan["blockers"]:
        out += ["", "<b>Blocked:</b>"] + [f"✖ {esc(b)}" for b in plan["blockers"][:6]]
    return clip("\n".join(out), 3900)


def result_text(res, full=True):
    title = {"success": "completed and verified", "dry_run": "DRY RUN finished (nothing changed)", "failed": "FAILED",
             "unhealthy": "applied but UNHEALTHY", "blocked": "not started", "aborted": "aborted",
             "interrupted": "interrupted"}.get(res["status"], res["status"])
    out = [f"<b>{esc(res['name'])}: {title}</b>", "", esc(res["summary"])]
    if full and res.get("log"):
        out += ["", "<pre>" + esc(clip("\n".join(res["log"][-12:]), 1800)) + "</pre>"]
    if res.get("recovery"):
        out += ["", "<b>Recovery:</b>", "<pre>" + esc(clip(res["recovery"], 1200)) + "</pre>"]
    return clip("\n".join(out), 3900)


def status_text(ctx):
    ck, db = ctx.checker, ctx.db
    gh = ctx.checker.gh.rate
    nxt = ""
    last = db.get_setting("last_scan_ts")
    if last:
        nxt = when(float(last) + ctx.cfg["scan"]["interval_minutes"] * 60)
    up = int(time.time() - ctx.started)
    cur = ctx.engine.current
    size = os.path.getsize(db.path) // 1024 if os.path.exists(db.path) else 0
    lines = ["<b>Bot status</b>", "",
             f"Uptime: {up // 3600}h {up % 3600 // 60}m",
             f"Docker: {'connected, v' + str(ck.docker_version) if ck.docker_ok else ('UNREACHABLE' if ck.docker_ok is False else 'not checked yet')}",
             f"Mode: {'DRY-RUN' if ctx.cfg['dry_run'] else 'LIVE'}",
             f"Last scan: {when(last)} ({esc(db.get_setting('last_scan_trigger', '-'))}, {esc(db.get_setting('last_scan_duration', '?'))}s)",
             f"Result: {esc(db.get_setting('last_scan_summary', '-'))}", f"Next scan: ~{nxt or 'soon'}",
             f"GitHub API: {gh['remaining'] if gh['remaining'] is not None else '?'}/{gh['limit'] or '?'} requests left"
             + (" (token)" if ctx.checker.gh.token else " (unauthenticated)"),
             f"Operation: {'running ' + esc(cur['unit']) if cur else 'idle'}",
             f"Notifications: {'on' if ctx.notifier.flag('enabled') else 'off'}", f"Database: {size} KB"]
    return "\n".join(lines)


HELP = ("<b>Gnode Update Manager</b>\n\n/start – dashboard\n/scan – scan now\n/status – bot status\n"
        "/validate – check inventory repos, images and tags\n/help – this message\n\n"
        "Nothing is ever updated without your explicit confirmation. Custom containers are never auto-updated.")


# ------------------------------------------------------------------ auth
class Auth(BaseMiddleware):
    def __init__(self, allowed):
        self.allowed = set(allowed)

    async def __call__(self, handler, event, data):
        user = event.from_user
        msg = event if isinstance(event, Message) else event.message
        private = msg is None or msg.chat.type == "private"
        if not user or user.id not in self.allowed or not private:
            ev(log, "auth.rejected", logging.WARNING, user_id=getattr(user, "id", None))
            if private:
                if isinstance(event, CallbackQuery):
                    await event.answer("Unauthorized", show_alert=True)
                else:
                    await event.answer("Unauthorized.")
            return None
        return await handler(event, data)


# ------------------------------------------------------------------ execution helpers
async def run_update(ctx, msg, unit_id, vk, user_id):
    last = [0.0]

    async def progress(text):
        now = time.monotonic()
        if now - last[0] >= 2.0:
            last[0] = now
            await safe_edit(msg, "<pre>" + esc(clip(text, 3500)) + "</pre>")
    try:
        res = await ctx.engine.execute(unit_id, vk, user_id, progress)
    except Busy as e:
        await safe_edit(msg, f"⏳ {esc(e)}", kb([MAIN]))
        return None
    await safe_edit(msg, result_text(res), kb([("Update History", "hist"), MAIN]))
    await ctx.notifier.update_result(res)
    return res


async def bulk_plan(ctx):
    inc, exc = [], []
    for u in ctx.checker.units():
        if u["status"] != UPDATE_AVAILABLE or u["dismissed"]:
            continue
        if u["critical"]:
            exc.append((u, "database / security / critical infrastructure: update individually"))
            continue
        plan = await ctx.engine.preflight(u["id"])
        if plan["blockers"]:
            exc.append((u, plan["blockers"][0]))
        else:
            inc.append((u, plan))
    token = hashlib.sha1("|".join(f"{u['id']}:{u['vk']}" for u, _ in inc).encode()).hexdigest()[:10]
    return inc, exc, token


# ------------------------------------------------------------------ router
def build_router(ctx):
    r = Router()
    auth = Auth(ctx.cfg["allowed_user_ids"])
    r.message.outer_middleware(auth)
    r.callback_query.outer_middleware(auth)

    def unit_or_none(cb, uid):
        return ctx.checker.unit(uid)

    @r.message(CommandStart())
    async def start(m: Message):
        t, k = dashboard(ctx)
        await m.answer(t, reply_markup=k)

    @r.message(Command("help"))
    async def help_(m: Message):
        await m.answer(HELP)

    @r.message(Command("status"))
    async def status(m: Message):
        await m.answer(status_text(ctx), reply_markup=kb([MAIN]))

    @r.message(Command("scan"))
    async def scan(m: Message):
        wait = await m.answer("🔍 Scanning Docker, GitHub and registries…")
        try:
            res = await ctx.run_scan("manual")
            note = f"Scan finished in {res['duration']:.1f}s.\n\n"
        except (Busy, DockerError) as e:
            note = f"⚠ {esc(e)}\n\n"
        t, k = dashboard(ctx)
        await safe_edit(wait, note + t, k)

    @r.message(Command("validate"))
    async def validate(m: Message):
        wait = await m.answer("Validating inventory (GitHub repos, registry images and tags)…")
        await safe_edit(wait, await validate_text(), kb([MAIN]))

    async def validate_text():
        try:
            res = await ctx.checker.validate()
        except DockerError as e:
            return f"Docker error: {esc(e)}"
        icon = {"ok": "✅", "warn": "⚠️", "fail": "❌"}
        return clip("<b>Inventory validation</b>\n\n" + "\n".join(f"{icon[l]} <b>{esc(n)}</b>: {esc(clip(msg, 160))}" for l, n, msg in res), 3900)

    @r.callback_query(F.data == "main")
    async def main_(cb: CallbackQuery):
        await cb.answer()
        t, k = dashboard(ctx)
        await safe_edit(cb.message, t, k)

    @r.callback_query(F.data == "chk")
    async def chk(cb: CallbackQuery):
        await cb.answer("Scanning…")
        await safe_edit(cb.message, "🔍 Scanning Docker, GitHub and registries…")
        try:
            res = await ctx.run_scan("manual")
            note = f"Scan finished in {res['duration']:.1f}s.\n\n"
        except (Busy, DockerError) as e:
            note = f"⚠ {esc(e)}\n\n"
        t, k = dashboard(ctx)
        await safe_edit(cb.message, note + t, k)

    @r.callback_query(F.data.startswith("all:"))
    async def all_(cb: CallbackQuery):
        await cb.answer()
        us = ctx.checker.units()
        per, page = 8, max(0, int(cb.data.split(":")[1]))
        chunk = us[page * per:(page + 1) * per]
        lines = [f"<b>All services</b>  ({page * per + 1}-{page * per + len(chunk)} of {len(us)})", ""]
        for u in chunk:
            rows = [x for _, x in u["items"] if x]
            ver = ""
            if rows and u["status"] in (UP_TO_DATE, UPDATE_AVAILABLE, RELEASE_AVAILABLE):
                a, b = version_pair(rows[0])
                ver = f" – {esc(a)}" + (f" → {esc(b)}" if u["status"] != UP_TO_DATE else "")
            lines.append(f"{ICON[u['status']]} <b>{esc(u['name'])}</b>{ver}  <i>{SHORT[u['status']]}</i>")
        rows_ = [[(f"{ICON[u['status']]} {u['name']}", f"det:{u['id']}")] for u in chunk]
        nav = []
        if page > 0:
            nav.append(("« Prev", f"all:{page - 1}"))
        if (page + 1) * per < len(us):
            nav.append(("Next »", f"all:{page + 1}"))
        await safe_edit(cb.message, clip("\n".join(lines), 3900), kb(*rows_, *([nav] if nav else []), [MAIN]))

    @r.callback_query(F.data == "avail")
    async def avail(cb: CallbackQuery):
        await cb.answer()
        us = ctx.checker.units()
        upd = [u for u in us if u["status"] == UPDATE_AVAILABLE and not u["dismissed"]]
        rel = [u for u in us if u["status"] == RELEASE_AVAILABLE and not u["dismissed"]]
        if not upd and not rel:
            await safe_edit(cb.message, "No updates available right now. 🎉", kb([("Check Updates", "chk")], [MAIN]))
            return
        head = f"<b>Available updates: {len(upd)}</b>" + (f"\nGitHub release only (no Docker image yet): {len(rel)}" if rel else "")
        await safe_edit(cb.message, head, kb(*([[("Update All", "ual")]] if upd else []), [MAIN]))
        for u in (upd + rel)[:12]:
            await cb.message.answer(card_text(u), reply_markup=card_kb(u))
        if len(upd) + len(rel) > 12:
            await cb.message.answer(f"…and {len(upd) + len(rel) - 12} more (see All Services).")

    @r.callback_query(F.data.startswith("card:"))
    async def card(cb: CallbackQuery):
        await cb.answer()
        u = unit_or_none(cb, cb.data.split(":")[1])
        if u:
            await safe_edit(cb.message, card_text(u), card_kb(u))

    @r.callback_query(F.data.startswith("det:"))
    async def det(cb: CallbackQuery):
        await cb.answer()
        u = unit_or_none(cb, cb.data.split(":")[1])
        if not u:
            return await cb.answer("Unknown service", show_alert=True)
        buttons = [("« Back", f"card:{u['id']}")]
        for _, rr in u["items"]:
            if rr and rr.get("release") and rr["release"].get("url"):
                buttons.append(("Release page", rr["release"]["url"]))
                break
        await safe_edit(cb.message, details_text(u), kb(buttons))

    @r.callback_query(F.data.startswith("dis:"))
    async def dis(cb: CallbackQuery):
        _, uid, vk = cb.data.split(":")
        u = unit_or_none(cb, uid)
        if not u or u["vk"] != vk:
            return await cb.answer("This update changed; open Available Updates again.", show_alert=True)
        ctx.db.dismiss(uid, vk)
        ev(log, "ui.dismiss", unit=uid, version_key=vk)
        await cb.answer("Dismissed")
        await safe_edit(cb.message, f"<b>{esc(u['name'])}</b>\nDismissed. You will be notified again only when a newer version appears.",
                        kb([MAIN]))

    @r.callback_query(F.data.startswith("upd:"))
    async def upd(cb: CallbackQuery):
        await cb.answer("Checking…")
        uid = cb.data.split(":")[1]
        if not ctx.checker.unit(uid):
            return await cb.answer("Unknown service", show_alert=True)
        await safe_edit(cb.message, "Refreshing versions and running pre-flight checks…")
        try:
            await ctx.checker.scan(units={uid}, trigger="pre-update")
        except DockerError as e:
            return await safe_edit(cb.message, f"Docker error: {esc(e)}", kb([MAIN]))
        plan = await ctx.engine.preflight(uid)
        rows = []
        if not plan["blockers"]:
            rows.append([("Confirm Update", f"cfm:{uid}:{plan['vk']}"), ("Cancel", f"card:{uid}")])
        else:
            rows.append([("« Back", f"card:{uid}")])
        await safe_edit(cb.message, confirm_text(plan, ctx.cfg["dry_run"]), kb(*rows))

    @r.callback_query(F.data.startswith("cfm:"))
    async def cfm(cb: CallbackQuery):
        _, uid, vk = cb.data.split(":")
        if ctx.engine.busy:
            return await cb.answer("Another update is already running.", show_alert=True)
        await cb.answer("Starting…")
        ev(log, "ui.confirm", unit=uid, vk=vk, user=cb.from_user.id)
        await safe_edit(cb.message, "Starting…")
        await run_update(ctx, cb.message, uid, vk, cb.from_user.id)

    @r.callback_query(F.data == "ual")
    async def ual(cb: CallbackQuery):
        await cb.answer("Checking…")
        await safe_edit(cb.message, "Running pre-flight checks for all pending updates…")
        inc, exc, token = await bulk_plan(ctx)
        out = ["<b>Update All?</b>", ""]
        if inc:
            out.append("These services will be updated one after another (stops at the first failure):")
            for u, p in inc:
                for m in p["members"]:
                    a, b = version_pair(m["row"])
                    out.append(f"• {esc(m['item']['name'])}: {esc(a)} → {esc(b)}")
            out += ["", "Each service gets its own backup, pull, recreate and health check."]
            if ctx.cfg["dry_run"]:
                out.append("DRY-RUN mode: nothing will actually change.")
        else:
            out.append("Nothing eligible for bulk update.")
        if exc:
            out += ["", "<b>Not included (update individually):</b>"]
            out += [f"• {esc(u['name'])}: {esc(clip(why, 90))}" for u, why in exc]
        rows = ([[("Confirm Update All", f"ualc:{token}"), ("Cancel", "avail")]] if inc else [[("« Back", "avail")]])
        await safe_edit(cb.message, clip("\n".join(out), 3900), kb(*rows))

    @r.callback_query(F.data.startswith("ualc:"))
    async def ualc(cb: CallbackQuery):
        token = cb.data.split(":")[1]
        if ctx.engine.busy:
            return await cb.answer("Another update is already running.", show_alert=True)
        await cb.answer("Starting…")
        inc, _, tok = await bulk_plan(ctx)
        if tok != token or not inc:
            return await safe_edit(cb.message, "The list of updates changed. Review it again.", kb([("Update All", "ual"), MAIN]))
        lines = []
        for u, _p in inc:
            await safe_edit(cb.message, "<b>Update All</b>\n\n" + "\n".join(lines + [f"⏳ {esc(u['name'])}…"]))
            try:
                res = await ctx.engine.execute(u["id"], u["vk"], cb.from_user.id, None)
            except Busy as e:
                lines.append(f"⏳ {esc(e)}")
                break
            await ctx.notifier.update_result(res)
            lines.append(f"{'✅' if res['status'] in OK_STATES else '❌'} {esc(u['name'])}: {res['status']}")
            if res["status"] not in OK_STATES:
                lines.append("Stopped after the first failure.")
                break
        await safe_edit(cb.message, "<b>Update All finished</b>\n\n" + "\n".join(lines), kb([("Update History", "hist"), MAIN]))

    @r.callback_query(F.data == "hist")
    async def hist(cb: CallbackQuery):
        await cb.answer()
        ops = ctx.db.ops_recent(10)
        if not ops:
            return await safe_edit(cb.message, "No updates have been run yet.", kb([MAIN]))
        lines = ["<b>Update history</b>", ""]
        for o in ops:
            lines.append(f"#{o['id']} {when(o['started_at'])}\n{esc(o['name'])}: <b>{esc(o['status'])}</b>"
                         + (" (dry-run)" if o["dry_run"] else "") + (f"\n{esc(clip(o['from_version'] or '', 60))} → {esc(clip(o['to_version'] or '', 60))}" if o["from_version"] else ""))
        rows = [[(f"#{o['id']}", f"hop:{o['id']}") for o in ops[i:i + 5]] for i in range(0, len(ops), 5)]
        await safe_edit(cb.message, clip("\n\n".join(lines), 3900), kb(*rows, [MAIN]))

    @r.callback_query(F.data.startswith("hop:"))
    async def hop(cb: CallbackQuery):
        await cb.answer()
        o = ctx.db.op_get(int(cb.data.split(":")[1]))
        if not o:
            return
        txt = (f"<b>#{o['id']} {esc(o['name'])}</b>: {esc(o['status'])}\n{when(o['started_at'])}\n\n{esc(o['summary'])}\n\n"
               f"<pre>{esc(clip(o['log'][-2000:], 2000))}</pre>")
        await safe_edit(cb.message, clip(txt, 3900), kb([("« History", "hist"), MAIN]))

    def settings_view():
        f = ctx.notifier.flag
        yn = lambda v: "ON" if v else "OFF"
        text = ("<b>Settings</b>\n\n"
                f"Notifications: {yn(f('enabled'))}\nUpdate alerts: {yn(f('updates'))}\nError alerts: {yn(f('errors'))}\n"
                f"Scan interval: {ctx.cfg['scan']['interval_minutes']} min (config.json)\n"
                f"Mode: {'DRY-RUN' if ctx.cfg['dry_run'] else 'LIVE'} (set in config.json / DRY_RUN)\n"
                f"Backups: {esc(ctx.cfg['backup_dir'])}")
        return text, kb([(f"Notifications: {yn(f('enabled'))}", "set:enabled")],
                        [(f"Update alerts: {yn(f('updates'))}", "set:updates"), (f"Error alerts: {yn(f('errors'))}", "set:errors")],
                        [("Clear dismissed", "set:clear"), ("Validate inventory", "set:validate")], [MAIN])

    @r.callback_query(F.data == "set")
    async def set_(cb: CallbackQuery):
        await cb.answer()
        t, k = settings_view()
        await safe_edit(cb.message, t, k)

    @r.callback_query(F.data.startswith("set:"))
    async def set_act(cb: CallbackQuery):
        act = cb.data.split(":")[1]
        if act in ("enabled", "updates", "errors"):
            ctx.notifier.toggle(act)
            await cb.answer("Saved")
        elif act == "clear":
            ctx.db.clear_dismissed()
            await cb.answer("Dismissals cleared")
        elif act == "validate":
            await cb.answer("Validating…")
            await safe_edit(cb.message, "Validating inventory…")
            return await safe_edit(cb.message, await validate_text(), kb([("« Settings", "set"), MAIN]))
        t, k = settings_view()
        await safe_edit(cb.message, t, k)

    return r
