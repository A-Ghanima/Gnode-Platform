"""Static guarantees about the code base itself: what must never appear, and which layer may import which."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
APP = ROOT / "app"
FILES = sorted(p for p in APP.rglob("*.py"))

# Modules that are allowed to start processes. Everything else must go through them.
SUBPROCESS_ALLOWED = {
    "app/infrastructure/docker/client.py",        # fixed-argv docker CLI
    "app/services/backup_manager/dumpers.py",     # fixed-argv mysqldump / pg_dump / sqlite3-free dumpers
}
FORBIDDEN_CALLS = {"os.system", "os.popen", "os.execl", "os.execv", "os.execvp", "asyncio.create_subprocess_shell", "eval", "exec",
                   "pickle.load", "pickle.loads", "marshal.loads", "subprocess.getoutput", "subprocess.getstatusoutput", "yaml.load",
                   "ssl._create_unverified_context", "tempfile.mktemp"}
LAYERS = {"app/core": set(), "app/infrastructure": {"app.core"},
          "app/services": {"app.core", "app.infrastructure"},
          "app/scheduler": {"app.core", "app.infrastructure"},
          "app/bot": {"app.core", "app.infrastructure", "app.services", "app.scheduler"}}


def dotted(node: ast.AST) -> str:
    if isinstance(node, ast.Attribute):
        return f"{dotted(node.value)}.{node.attr}"
    if isinstance(node, ast.Name):
        return node.id
    return ""


def trees() -> list[tuple[str, ast.Module]]:
    return [(p.relative_to(ROOT).as_posix(), ast.parse(p.read_text(encoding="utf-8"))) for p in FILES]


def test_scan_actually_sees_the_code() -> None:
    assert len(FILES) > 40


def test_no_dangerous_calls_anywhere() -> None:
    bad = []
    for name, tree in trees():
        for n in ast.walk(tree):
            if isinstance(n, ast.Call):
                fn = dotted(n.func)
                if fn in FORBIDDEN_CALLS:
                    bad.append(f"{name}:{n.lineno} {fn}")
                for kw in n.keywords:
                    if kw.arg == "shell" and not (isinstance(kw.value, ast.Constant) and kw.value.value is False):
                        bad.append(f"{name}:{n.lineno} shell={ast.unparse(kw.value)}")
                    if kw.arg in ("verify", "verify_ssl", "ssl") and isinstance(kw.value, ast.Constant) and kw.value.value is False:
                        bad.append(f"{name}:{n.lineno} TLS verification disabled")
    assert not bad, bad


def test_processes_are_started_only_from_the_two_audited_modules() -> None:
    users = set()
    for name, tree in trees():
        for n in ast.walk(tree):
            if isinstance(n, ast.Call) and dotted(n.func) in ("asyncio.create_subprocess_exec", "subprocess.run", "subprocess.Popen",
                                                                "subprocess.check_output", "subprocess.call", "subprocess.check_call"):
                users.add(name)
    assert users <= SUBPROCESS_ALLOWED, users - SUBPROCESS_ALLOWED
    assert users, "the scan found no subprocess users: the test is blind"


def test_subprocess_arguments_are_never_f_strings_or_concatenations_of_one_string() -> None:
    """argv must be a list/tuple (or a name bound to one), never a single formatted command string."""
    bad = []
    for name in SUBPROCESS_ALLOWED:
        tree = ast.parse((ROOT / name).read_text(encoding="utf-8"))
        for n in ast.walk(tree):
            if isinstance(n, ast.Call) and dotted(n.func) == "asyncio.create_subprocess_exec" and n.args:
                first = n.args[0]
                if isinstance(first, ast.JoinedStr) or (isinstance(first, ast.BinOp) and isinstance(first.op, ast.Add | ast.Mod)):
                    bad.append(f"{name}:{n.lineno}")
    assert not bad, bad


def test_layer_dependencies_point_inward() -> None:
    bad = []
    for name, tree in trees():
        layer = next((k for k in LAYERS if name.startswith(k + "/") or name == k + ".py"), None)
        if layer is None:
            continue
        for n in ast.walk(tree):
            if isinstance(n, ast.ImportFrom) and n.level:
                pkg = name[:-3].replace("/", ".").rsplit(".", n.level)[0]
                mods = [pkg + ("." + n.module if n.module else "")]
            elif isinstance(n, ast.ImportFrom) and n.module:
                mods = [n.module]
            elif isinstance(n, ast.Import):
                mods = [a.name for a in n.names]
            else:
                mods = []
            for m in mods:
                if not m.startswith("app."):
                    continue
                own = layer.replace("/", ".")
                if m == own or m.startswith(own + ".") or any(m == a or m.startswith(a + ".") for a in LAYERS[layer]):
                    continue
                bad.append(f"{name}: imports {m}")
    assert not bad, bad


def test_the_bot_layer_cannot_reach_processes_or_the_docker_cli() -> None:
    bad = []
    for name, tree in trees():
        if not name.startswith("app/bot/"):
            continue
        for n in ast.walk(tree):
            if isinstance(n, ast.Import) and any(a.name.split(".")[0] in ("subprocess", "os", "shutil") for a in n.names):
                bad.append(f"{name}:{n.lineno} {ast.unparse(n)}")
            if isinstance(n, ast.ImportFrom) and n.module in ("subprocess", "os", "shutil", "asyncio.subprocess"):
                bad.append(f"{name}:{n.lineno} {ast.unparse(n)}")
            if isinstance(n, ast.ImportFrom) and n.module == "app.infrastructure.docker.client":
                names = {a.name for a in n.names}
                if names - {"ContainerInfo"}:
                    bad.append(f"{name}:{n.lineno} may only import ContainerInfo from the docker client")
    assert not bad, bad


def test_no_hard_coded_secrets_in_the_repository() -> None:
    pat = re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b|ghp_[A-Za-z0-9]{36}|-----BEGIN [A-Z ]*PRIVATE KEY-----|AKIA[0-9A-Z]{16}")
    hits = []
    roots = [ROOT / r for r in ("app", "config", "docs", "scripts", ".github")]
    roots += [ROOT / f for f in ("README.md", "CHANGELOG.md", ".env.example", "docker-compose.yml",
                                 "docker-compose.hostnet.yml", "Dockerfile", "pyproject.toml")]
    for root in roots:
        candidates = root.rglob("*") if root.is_dir() else [root]
        for p in candidates:
            if p.is_file() and p.suffix in {".py", ".json", ".md", ".yml", ".yaml", ".sh", ".example", ".toml", ""}:
                if pat.search(p.read_text(encoding="utf-8", errors="ignore")):
                    hits.append(p.relative_to(ROOT).as_posix())
    assert not hits, hits


def test_every_sql_statement_in_services_is_parameterised() -> None:
    """f-strings that build SQL may only interpolate the fixed fragments the code controls (WHERE builders, placeholder lists)."""
    # reviewed one by one: `where` comes from AuditManager._filters (fixed column names, values bound as ?), `marks` and the join are
    # strings of "?" placeholders, `cache` iterates a literal tuple in the importer, and `lacking` is a fixed
    # NOT EXISTS fragment per channel with destinations bound as ?. Only strings that *start* as SQL count.
    allowed = re.compile(r"\{(where|marks|cache|lacking|placeholders|','\.join\('\?' \* len\([^)]+\)\)?)\}")
    bad = []
    for name, tree in trees():
        for n in ast.walk(tree):
            if isinstance(n, ast.JoinedStr):
                text = "".join(v.value if isinstance(v, ast.Constant) else "{" + ast.unparse(v.value) + "}" for v in n.values if isinstance(v, ast.Constant | ast.FormattedValue))
                if re.match(r"(?is)\s*(select|insert into|update|delete from)\b.*\b(from|set|values|where)\b", text):
                    stripped = allowed.sub("", text)
                    if "{" in stripped:
                        bad.append(f"{name}:{n.lineno} {text[:80]}")
    assert not bad, bad


@pytest.mark.parametrize("path", ["Dockerfile", "docker-compose.yml"])  # the opt-in docker-compose.hostnet.yml is deliberately not held to this
def test_deployment_files_follow_hardening_rules(path: str) -> None:
    p = ROOT / path
    assert p.exists(), f"{path} missing"
    text = p.read_text()
    if path == "Dockerfile":
        assert re.search(r"(?m)^USER\s+(?!root\b)\S+", text), "container must not run as root"
        assert "latest" not in re.findall(r"(?m)^FROM\s+(\S+)", text)[0].split(":")[-1:], "pin the base image"
    else:
        for needle in ("no-new-privileges", "read_only: true", "cap_drop", "healthcheck", "mem_limit"):
            assert needle in text, needle
        assert "privileged: true" not in text and "network_mode: host" not in text


def test_only_the_bot_layer_imports_aiogram() -> None:
    bad = []
    for name, tree in trees():
        if name.startswith("app/bot/"):
            continue
        for n in ast.walk(tree):
            mods = [n.module] if isinstance(n, ast.ImportFrom) and n.module else [a.name for a in n.names] if isinstance(n, ast.Import) else []
            if any(m.split(".")[0] == "aiogram" for m in mods):
                bad.append(f"{name}:{n.lineno}")
    assert not bad, bad
