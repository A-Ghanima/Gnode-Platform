"""Controlled, reversible edits of the image tag in Compose files (or the .env variable it uses)."""
import os
import re
import shutil
import tempfile
from pathlib import Path

_VAR = re.compile(r"\$\{(\w+)(?::?-([^}]*))?\}")


class EditError(Exception):
    pass


def _indent(line):
    return len(line) - len(line.lstrip(" "))


def _code(line):
    s = line.strip()
    return bool(s) and not s.startswith("#")


def _locate(lines, service):
    sidx = next((i for i, l in enumerate(lines) if re.match(r"^services\s*:\s*(#.*)?$", l.rstrip("\r\n"))), None)
    if sidx is None:
        return None
    child = start = None
    end = len(lines)
    for i in range(sidx + 1, len(lines)):
        l = lines[i].rstrip("\r\n")
        if not _code(l):
            continue
        ind = _indent(l)
        if ind == 0:
            end = i
            break
        if child is None:
            child = ind
        if ind == child:
            if start is not None:
                end = i
                break
            m = re.match(r"""^\s*(['"]?)([^'":\s]+)\1\s*:""", l)
            if m and m.group(2) == service:
                start = i
    if start is None:
        return None
    for i in range(start + 1, end):
        l = lines[i].rstrip("\r\n")
        m = re.match(r"^(\s+)image\s*:\s*(.*?)\s*(#.*)?$", l)
        if m and _indent(l) > child:
            return i, m
    return None


def plan_edit(files, env_file, service, current_tag, target_tag):
    """Return a list of line changes (empty if already at target). Raises EditError if unsafe."""
    found = None
    for f in files:  # later files override earlier ones
        lines = Path(f).read_text().splitlines(keepends=True)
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
        new = line.replace(val, val[:ci + 1] + target_tag, 1)
        return [{"path": f, "line": i, "old": line, "new": new}]
    if len(exprs) != 1:
        raise EditError("image uses several variables")
    e = exprs[0]
    if e.end() != len(val) or e.start() == 0 or val[e.start() - 1] != ":" or e.start() - 1 < slash:
        raise EditError("the variable is not the tag part of the image")
    var, default = e.group(1), e.group(2)
    if env_file and Path(env_file).is_file():
        elines = Path(env_file).read_text().splitlines(keepends=True)
        pat = re.compile(r"^(\s*(?:export\s+)?" + re.escape(var) + r"\s*=\s*)(['\"]?)([^'\"#\r\n]*?)(\2)(\s*(?:#.*)?)(\r?\n?)$")
        for j, l in enumerate(elines):
            em = pat.match(l)
            if em:
                cur = em.group(3).strip()
                if cur == target_tag:
                    return []
                if cur != current_tag:
                    raise EditError(f"{var} in .env is {cur!r} but the container runs {current_tag!r}")
                new = em.group(1) + em.group(2) + target_tag + em.group(4) + em.group(5) + em.group(6)
                return [{"path": env_file, "line": j, "old": l, "new": new}]
    if default is not None:
        if default == target_tag:
            return []
        if default != current_tag:
            raise EditError(f"default of {var} is {default!r} but the container runs {current_tag!r}")
        expr = e.group(0)
        new = line.replace(expr, expr[:-(len(default) + 1)] + target_tag + "}", 1)
        return [{"path": f, "line": i, "old": line, "new": new}]
    raise EditError(f"variable {var} is not set in .env and has no default")


def _write_atomic(path, lines):
    d = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tracker-")
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write("".join(lines))
        shutil.copymode(path, tmp)
        os.replace(tmp, path)
    except Exception:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def apply_changes(changes):
    touched = []
    for c in changes:
        lines = Path(c["path"]).read_text().splitlines(keepends=True)
        if lines[c["line"]] == c["old"]:
            lines[c["line"]] = c["new"]
            _write_atomic(c["path"], lines)
            touched.append(c["path"])
        elif lines[c["line"]] != c["new"]:
            raise EditError(f"{c['path']} changed since it was planned")
    return touched


def backup_files(paths, dest):
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    out = []
    for n, p in enumerate(paths):
        b = dest / f"{n}-{os.path.basename(p)}"
        shutil.copy2(p, b)
        out.append((p, str(b)))
    return out


def restore(pairs):
    for orig, bak in pairs:
        shutil.copy2(bak, orig)
