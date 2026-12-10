from __future__ import annotations

import os
from pathlib import Path

import pytest

from app.services.update_manager import compose_edit as ce
from app.services.update_manager.versions import (
    candidates,
    in_track,
    is_pinned,
    is_prerelease,
    key,
    newer_same_style,
    nums,
    split_tag,
)

# ------------------------------------------------------------------ versions (C-8)


def test_c8_final_release_sorts_after_its_own_prereleases() -> None:
    assert key("1.2.3-rc1") < key("1.2.3")          # legacy bug: (1,2,3,1) > (1,2,3,0)
    assert key("v1.2.3-beta.2") < key("v1.2.3")
    assert key("1.2.3-alpha") < key("1.2.3-beta") < key("1.2.3-rc1") < key("1.2.3")
    assert key("1.2.3-rc1") < key("1.2.3-rc2")
    assert key("1.2.4-rc1") > key("1.2.3")          # a newer line's prerelease is still newer than the older final


def test_numeric_not_lexical_ordering() -> None:
    assert key("1.10.0") > key("1.9.0") and key("2.0.0") > key("1.99.99") and key("1.2.3.4") > key("1.2.3")


@pytest.mark.parametrize("tag,pre", [("1.2.3-rc1", True), ("1.2.3-beta.1", True), ("v2.0.0-alpha", True), ("1.2.3-snapshot", True),
                                     ("1.2.3", False), ("1.2.3-alpine", False), ("1.2.3-bookworm", False), ("latest", False), ("1.2.3-debian-12", False)])
def test_prerelease_detection_ignores_variants(tag: str, pre: bool) -> None:
    assert is_prerelease(tag) is pre


def test_prerelease_never_offered_to_a_final_install() -> None:
    tags = ["1.2.3", "1.2.4-rc1", "1.2.4", "1.3.0-beta.1", "1.2.4-alpine", "garbage"]
    assert newer_same_style(tags, "1.2.3") == ["1.2.4"]


def test_prerelease_install_can_move_to_newer_prerelease_or_final() -> None:
    assert newer_same_style(["1.2.4-rc1", "1.2.4-rc2", "1.2.4", "1.2.4-alpine"], "1.2.4-rc1") == ["1.2.4-rc2", "1.2.4"]


def test_style_must_match() -> None:
    assert newer_same_style(["v1.2.4", "1.2.4", "1.2.4-alpine", "1.2.4.1"], "1.2.3-alpine") == ["1.2.4-alpine"]
    assert newer_same_style(["1.3.0"], "latest") == []


def test_helpers() -> None:
    assert split_tag("v1.2.3-alpine") == ("v", "1.2.3", "-alpine") and split_tag("latest") is None and split_tag("1.2") is None
    assert candidates("v1.2.3", "release-1.4.0") == ["v1.4.0", "1.4.0"]
    assert in_track("10.11", "10.11.5") and not in_track("10.11", "10.12.0") and in_track("alpine", "9.9")
    assert is_pinned("1.2.3") and not is_pinned("latest") and is_pinned("latest", {"regex": "^lat"})
    assert nums(None) == ()


# ------------------------------------------------------------------ compose_edit

COMPOSE = """services:
  web:
    image: ghcr.io/acme/web:1.2.3   # keep
    ports: ["80:80"]
  db:
    image: "mariadb:${DB_TAG:-10.11}"
  other:
    image: acme/other:1
"""


def write(p: Path, text: str) -> str:
    p.write_text(text, newline="")
    return str(p)


def test_literal_tag_edit_changes_only_that_line_and_keeps_the_comment(tmp_path: Path) -> None:
    f = write(tmp_path / "docker-compose.yml", COMPOSE)
    ch = ce.plan_edit([f], None, "web", "1.2.3", "1.2.4")
    assert len(ch) == 1 and ch[0]["new"].strip() == "image: ghcr.io/acme/web:1.2.4   # keep"
    ce.apply_changes(ch)
    assert Path(f).read_text() == COMPOSE.replace("web:1.2.3", "web:1.2.4")


def test_refuses_when_compose_disagrees_with_the_running_tag(tmp_path: Path) -> None:
    f = write(tmp_path / "c.yml", COMPOSE)
    with pytest.raises(ce.EditError, match=r"runs '1\.2\.0'"):
        ce.plan_edit([f], None, "web", "1.2.0", "1.2.4")


def test_already_at_target_is_a_noop(tmp_path: Path) -> None:
    f = write(tmp_path / "c.yml", COMPOSE)
    assert ce.plan_edit([f], None, "web", "1.2.2", "1.2.3") == []


def test_env_variable_is_edited_instead_of_compose(tmp_path: Path) -> None:
    f = write(tmp_path / "c.yml", COMPOSE)
    env = write(tmp_path / ".env", "A=1\nDB_TAG=10.11  # db\nB=2\n")
    ch = ce.plan_edit([f], env, "db", "10.11", "10.12")
    assert ch[0]["path"] == env
    ce.apply_changes(ch)
    assert Path(env).read_text() == "A=1\nDB_TAG=10.12  # db\nB=2\n" and Path(f).read_text() == COMPOSE


def test_default_in_compose_is_edited_when_env_lacks_the_variable(tmp_path: Path) -> None:
    f = write(tmp_path / "c.yml", COMPOSE)
    ch = ce.plan_edit([f], None, "db", "10.11", "10.12")
    ce.apply_changes(ch)
    assert "${DB_TAG:-10.12}" in Path(f).read_text()


@pytest.mark.parametrize("image,msg", [("img@sha256:" + "a" * 64, "digest"), ("img", "no tag"), ("a/b:${X}-${Y}", "several"), ("a/${X}:1", "not the tag"),
                                       ("a/b:${X}", "not set")])
def test_unsafe_image_expressions_are_refused(tmp_path: Path, image: str, msg: str) -> None:
    f = write(tmp_path / "c.yml", f"services:\n  s:\n    image: {image}\n")
    with pytest.raises(ce.EditError, match=msg):
        ce.plan_edit([f], None, "s", "1", "2")


def test_service_without_image_line_or_unknown_service(tmp_path: Path) -> None:
    f = write(tmp_path / "c.yml", "services:\n  s:\n    build: .\n")
    with pytest.raises(ce.EditError, match="no literal"):
        ce.plan_edit([f], None, "s", "1", "2")
    with pytest.raises(ce.EditError, match="no literal"):
        ce.plan_edit([f], None, "ghost", "1", "2")


def test_crlf_line_endings_are_preserved(tmp_path: Path) -> None:
    f = write(tmp_path / "c.yml", COMPOSE.replace("\n", "\r\n"))
    ce.apply_changes(ce.plan_edit([f], None, "web", "1.2.3", "1.2.4"))
    raw = Path(f).read_bytes()
    assert b"web:1.2.4" in raw and raw.count(b"\r\n") == COMPOSE.count("\n") and b"\n" not in raw.replace(b"\r\n", b"")


def test_symlinked_compose_file_stays_a_symlink(tmp_path: Path) -> None:
    real = Path(write(tmp_path / "real.yml", COMPOSE))
    link = tmp_path / "link.yml"
    link.symlink_to(real)
    ce.apply_changes(ce.plan_edit([str(link)], None, "web", "1.2.3", "1.2.4"))
    assert link.is_symlink() and "web:1.2.4" in real.read_text()


def test_file_mode_is_preserved(tmp_path: Path) -> None:
    f = write(tmp_path / ".env", "T=1\n")
    os.chmod(f, 0o600)
    c = ce.plan_edit([write(tmp_path / "c.yml", "services:\n  s:\n    image: a:${T}\n")], f, "s", "1", "2")
    ce.apply_changes(c)
    assert oct(os.stat(f).st_mode & 0o777) == "0o600"


def test_apply_is_all_or_nothing_and_detects_concurrent_edits(tmp_path: Path) -> None:
    a = write(tmp_path / "a.yml", COMPOSE)
    env = write(tmp_path / ".env", "DB_TAG=10.11\n")
    changes = ce.plan_edit([a], None, "web", "1.2.3", "1.2.4") + ce.plan_edit([a], env, "db", "10.11", "10.12")
    Path(env).write_text("DB_TAG=10.99\n")                   # someone edits .env after planning
    with pytest.raises(ce.EditError, match="changed since"):
        ce.apply_changes(changes)
    assert Path(a).read_text() == COMPOSE                     # the first (successful) write was rolled back


def test_backup_and_restore_round_trip_with_private_permissions(tmp_path: Path) -> None:
    f = write(tmp_path / "c.yml", COMPOSE)
    pairs = ce.backup_files([f], tmp_path / "bk" / "compose")
    ce.apply_changes(ce.plan_edit([f], None, "web", "1.2.3", "1.2.4"))
    ce.restore(pairs)
    assert Path(f).read_text() == COMPOSE
    assert oct((tmp_path / "bk" / "compose").stat().st_mode & 0o777) == "0o700" and oct(Path(pairs[0][1]).stat().st_mode & 0o777) == "0o600"
