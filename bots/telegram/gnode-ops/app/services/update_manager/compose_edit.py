"""Controlled, reversible edits of the image tag in Compose files (or the .env variable the tag comes from).

Differences from the legacy module (each tested): files are read/written with `newline=""` so CRLF files stay CRLF;
symlinked files are edited in place (the link is kept, the target is replaced atomically); backups are private (0700/0600).
Only the single `image:` line (or the one .env variable) is ever changed; anything ambiguous raises EditError and nothing is written.
"""

from __future__ import annotations

import os
import re
import shutil
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from app.core.exceptions import ValidationError
from app.services.update_manager.versions import valid_tag

_VAR = re.compile(r"\$\{(\w+)(?::?-([^}]*))?\}")
Change = dict[str, Any]


class EditError(ValidationError):
    code = "compose_edit"


def _read(path: str | Path) -> list[str]:
    with open(path, encoding="utf-8", newline="") as fh:
        return fh.read().splitlines(keepends=True)


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _code(line: str) -> bool:
    s = line.strip()
    return bool(s) and not s.startswith("#")


def _locate(lines: list[str], service: str) -> tuple[int, re.Match[str]] | None:
    sidx = next((i for i, ln in enumerate(lines) if re.match(r"^services\s*:\s*(#.*)?$", ln.rstrip("\r\n"))), None)
    if sidx is None:
        return None
    child: int | None = None
    start: int | None = None
    end = len(lines)
    for i in range(sidx + 1, len(lines)):
        ln = lines[i].rstrip("\r\n")
        if not _code(ln):
            continue
        ind = _indent(ln)
        if ind == 0:
            end = i
            break
        if child is None:
            child = ind
        if ind == child:
            if start is not None:
                end = i
                break
            m = re.match(r"""^\s*(['"]?)([^'":\s]+)\1\s*:""", ln)
            if m and m.group(2) == service:
                start = i
    if start is None or child is None:
        return None
    for i in range(start + 1, end):
        ln = lines[i].rstrip("\r\n")
        m = re.match(r"^(\s+)image\s*:\s*(.*?)\s*(#.*)?$", ln)
        if m and _indent(ln) > child:
            return i, m
    return None


def plan_edit(files: Sequence[str], env_file: str | None, service: str, current_tag: str, target_tag: str) -> list[Change]:
    """Line changes needed to move `service` from `current_tag` to `target_tag` (empty if already there).

    Both tags must satisfy the Docker tag charset: a malicious/compromised registry must not be able to inject a
    newline or YAML fragment into the compose file through a crafted tag name."""
    for tag in (current_tag, target_tag):
        if not valid_tag(tag):
            raise EditError(f"refusing to edit compose files for invalid image tag {tag!r}")
    found: tuple[str, list[str], tuple[int, re.Match[str]]] | None = None
    for f in files:                       # later files override earlier ones
        lines = _read(f)
        loc = _locate(lines, service)
        if loc:
            found = (f, lines, loc)
    if not found:
        raise EditError("no literal `image:` line for this service (anchors/extends are not supported)")
    f, lines, (i, m) = found
    line = lines[i]
    val = m.group(2).strip().strip("'\"")
    if "@sha256:" in val:
        raise EditError("image is pinned by digest")
    exprs = list(_VAR.finditer(val))
    slash = val.rfind("/")
    if not exprs:
        ci = val.rfind(":")
        if ci < 0 or ci < slash:
            raise EditError("image has no tag")
        cur = val[ci + 1:]
        if cur == target_tag:
            return []
        if cur != current_tag:
            raise EditError(f"compose says tag {cur!r} but the container runs {current_tag!r}")
        return [{"path": f, "line": i, "old": line, "new": line.replace(val, val[:ci + 1] + target_tag, 1)}]
    if len(exprs) != 1:
        raise EditError("image uses several variables")
    e = exprs[0]
    if e.end() != len(val) or e.start() == 0 or val[e.start() - 1] != ":" or e.start() - 1 < slash:
        raise EditError("the variable is not the tag part of the image")
    var, default = e.group(1), e.group(2)
    if env_file and Path(env_file).is_file():
        pat = re.compile(r"^(\s*(?:export\s+)?" + re.escape(var) + r"\s*=\s*)(['\"]?)([^'\"#\r\n]*?)(\2)(\s*(?:#.*)?)(\r?\n?)$")
        for j, ln in enumerate(_read(env_file)):
            em = pat.match(ln)
            if em:
                cur = em.group(3).strip()
                if cur == target_tag:
                    return []
                if cur != current_tag:
                    raise EditError(f"{var} in .env is {cur!r} but the container runs {current_tag!r}")
                new = em.group(1) + em.group(2) + target_tag + em.group(4) + em.group(5) + em.group(6)
                return [{"path": env_file, "line": j, "old": ln, "new": new}]
    if default is not None:
        if default == target_tag:
            return []
        if default != current_tag:
            raise EditError(f"default of {var} is {default!r} but the container runs {current_tag!r}")
        expr = e.group(0)
        return [{"path": f, "line": i, "old": line, "new": line.replace(expr, expr[:-(len(default) + 1)] + target_tag + "}", 1)}]
    raise EditError(f"variable {var} is not set in .env and has no default")


def _write_atomic(path: str, lines: list[str]) -> None:
    real = os.path.realpath(path)          # keep symlinks: replace the target, not the link
    st = os.stat(real)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(real), prefix=".gnode-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write("".join(lines))
            fh.flush()
            os.fsync(fh.fileno())
        shutil.copymode(real, tmp)
        try:
            os.chown(tmp, st.st_uid, st.st_gid)   # preserve ownership where we are allowed to (root / same owner)
        except (PermissionError, OSError):
            pass                                   # unprivileged bot editing its own files: ownership is already the bot's
        os.replace(tmp, real)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def apply_changes(changes: Sequence[Change]) -> list[str]:
    """Apply planned line changes. If any file changed since planning, nothing further is written and the already
    written files are put back, so the result is all-or-nothing."""
    done: list[tuple[str, list[str]]] = []
    touched: list[str] = []
    try:
        for c in changes:
            if "\n" in str(c["new"]).rstrip("\r\n") or "\r" in str(c["new"]).rstrip("\r\n"):
                raise EditError(f"{c['path']}: refusing a change that contains an embedded newline")
            lines = _read(c["path"])
            if not 0 <= int(c["line"]) < len(lines):
                raise EditError(f"{c['path']} changed since it was planned (line {c['line']} is gone)")
            if lines[c["line"]] == c["old"]:
                original = list(lines)
                lines[c["line"]] = c["new"]
                _write_atomic(c["path"], lines)
                done.append((c["path"], original))
                touched.append(c["path"])
            elif lines[c["line"]] != c["new"]:
                raise EditError(f"{c['path']} changed since it was planned")
    except BaseException as exc:
        rollback_errors: list[str] = []
        for path, original in reversed(done):
            try:
                _write_atomic(path, original)
            except OSError as e:                     # never mask the original failure, but never hide a failed rollback
                rollback_errors.append(f"{path}: {e}")
        if rollback_errors:
            raise EditError(f"compose edit failed ({exc}) and rolling back also failed for: {'; '.join(rollback_errors)}") from exc
        raise
    return touched


def backup_files(paths: Sequence[str], dest: str | Path) -> list[tuple[str, str]]:
    d = Path(dest)
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    d.chmod(0o700)
    out: list[tuple[str, str]] = []
    for n, p in enumerate(paths):
        b = d / f"{n}-{os.path.basename(p)}"
        shutil.copy2(p, b)
        b.chmod(0o600)
        out.append((p, str(b)))
    return out


def restore(pairs: Sequence[tuple[str, str]]) -> None:
    """Put every backed-up file back. All files are attempted; failures are reported together (EditError) so the
    caller can keep and surface the recovery plan instead of silently leaving a half-restored tree."""
    errors: list[str] = []
    for orig, bak in pairs:
        try:
            with open(bak, encoding="utf-8", newline="") as fh:
                _write_atomic(orig, fh.read().splitlines(keepends=True))
        except OSError as e:
            errors.append(f"{orig} (from {bak}): {e}")
    if errors:
        raise EditError("could not restore compose/env file(s): " + "; ".join(errors))
