"""Tag / version helpers (pure functions, no I/O). Ported from the legacy tracker with fix C-8.

C-8: the legacy `key()` took the first ten numbers found anywhere in the string, so `1.2.3-rc1` -> (1,2,3,1) sorted AFTER
`1.2.3` -> (1,2,3,0) and a release candidate could be offered as an update. Here a final release always sorts after its own
prereleases, and prereleases are never candidates for an installation that runs a final release.

Audit fixes: a non-numeric prefix does not hide the version (`release-1.2.3-rc1` is a prerelease of 1.2.3 and sorts before
it), numbers in the variant suffix count (`1.2.3-alpine3.19` < `1.2.3-alpine3.20`), keys are never truncated to a fixed
number of components, and `in_track('v7', ...)` follows the 7.x track instead of matching everything.
"""

from __future__ import annotations

import re
from typing import Any

_NUM = re.compile(r"\d+")
_DOTTED = re.compile(r"\d+(?:\.\d+)+")
# First numeric core anywhere: 'v1.2.3', 'release-1.2.3-rc1' and 'alpine3.19' all have one; 'latest' does not.
_CORE_SEARCH = re.compile(r"\d+(?:\.\d+)*")
_TOKEN = re.compile(r"([A-Za-z]+)(\d*)")
SEMVER_TAG = re.compile(r"^(?P<p>v?)(?P<v>\d+(?:\.\d+){2,})(?P<s>(?:[-_+][A-Za-z0-9._+-]*)?)$")
TAG_RE = re.compile(r"^[\w][\w.-]{0,127}$")
# lower rank = earlier in the life cycle. 'latest', 'alpine', 'bookworm', ... are variants, not prereleases.
_PRE_RANK = {"dev": 1, "snapshot": 1, "nightly": 1, "canary": 1, "unstable": 1, "alpha": 2, "a": 2, "beta": 3, "b": 3,
             "preview": 4, "pre": 4, "milestone": 4, "m": 4, "rc": 5, "candidate": 5}
# A prerelease marker plus its own numbers: '-rc1', '-beta.2', '_alpha.1.2'.
_PRE_SEARCH = re.compile(r"(?<![A-Za-z])([A-Za-z]+)((?:[._-]?\d+)*)")

VersionKey = tuple[tuple[int, ...], int, int, tuple[int, ...], tuple[int, ...]]


def valid_tag(tag: str | None) -> bool:
    """Docker tag charset. Anything else (newline/YAML injection from a malicious registry, spaces, ':') is refused."""
    return bool(tag) and TAG_RE.match(tag or "") is not None


def nums(s: str | None) -> tuple[int, ...]:
    return tuple(int(x) for x in _NUM.findall(s or ""))


def _core(text: str) -> tuple[tuple[int, ...], str] | None:
    """(core numbers, text after the core) for the first numeric core in `text`, or None if there is none."""
    m = _CORE_SEARCH.search(text)
    if not m:
        return None
    return tuple(int(x) for x in m.group(0).split(".")), text[m.end():]


def _pre_info(rest: str) -> tuple[int, tuple[int, ...]] | None:
    for word, tail in _PRE_SEARCH.findall(rest):
        rank = _PRE_RANK.get(word.lower())
        if rank is not None:
            return rank, nums(tail)
    return None


_MARKER = re.compile(r"[-_+.]?([A-Za-z]+)((?:[._-]?\d+)*)")


def _variant(suffix: str) -> str:
    """The image-variant part of a tag suffix: '-rc1-alpine3.19' -> '-alpine3.19', '-rc2' -> ''."""
    return _MARKER.sub(lambda m: "" if m.group(1).lower() in _PRE_RANK else m.group(0), suffix, count=0)


def is_prerelease(tag: str | None) -> bool:
    found = _core(tag or "")
    return found is not None and _pre_info(found[1]) is not None


def key(s: str | None) -> VersionKey:
    """Sort key. Final releases sort after their own prereleases; numeric parts compare numerically (1.10 > 1.9);
    variant-suffix numbers break ties (alpine3.19 < alpine3.20). No component is ever truncated away."""
    found = _core(s or "")
    if found is None:
        return ((), 1, 0, (), ())
    core, rest = found
    while len(core) > 1 and core[-1] == 0:      # 1.2 == 1.2.0, but 1.2.3.4 > 1.2.3 (no fixed-width truncation)
        core = core[:-1]
    pre = _pre_info(rest)
    suffix_nums = nums(_variant(rest))
    if pre is None:
        return (core, 1, 0, (), suffix_nums)
    return (core, 0, pre[0], pre[1], suffix_nums)


def split_tag(tag: str | None) -> tuple[str, str, str] | None:
    """'v1.2.3-alpine' -> ('v', '1.2.3', '-alpine'); None for floating tags."""
    m = SEMVER_TAG.match(tag or "")
    return (m["p"], m["v"], m["s"]) if m else None


def strip_v(s: str | None) -> str:
    return re.sub(r"^[vV](?=\d)", "", s or "")


def dotted(s: str | None) -> str | None:
    m = _DOTTED.search(s or "")
    return m.group(0) if m else None


def candidates(current_tag: str | None, latest_tag: str | None) -> list[str]:
    """Docker tags that would correspond to a GitHub release tag, in the current tag's style."""
    cs, lv = split_tag(current_tag), dotted(latest_tag)
    if not cs or not lv:
        return []
    p, _, s = cs
    return [t for t in dict.fromkeys([f"{p}{lv}{s}", f"{'' if p else 'v'}{lv}{s}"]) if valid_tag(t)]


def newer_same_style(tags: list[str], current: str) -> list[str]:
    """Tags newer than `current` in the same style (prefix, suffix, number of components). Prereleases are excluded
    unless the installed version is itself a prerelease."""
    cs = split_tag(current)
    if not cs:
        return []
    n = len(cs[1].split("."))
    cur_pre = is_prerelease(current)
    out: list[str] = []
    for t in tags:
        if not valid_tag(t):
            continue
        ts = split_tag(t)
        if not ts or ts[0] != cs[0] or len(ts[1].split(".")) != n or key(t) <= key(current):
            continue
        if not cur_pre and is_prerelease(t):
            continue
        if _variant(ts[2]) != _variant(cs[2]):      # '-alpine' must stay '-alpine'; only the prerelease marker may differ
            continue
        out.append(t)
    return out


def is_pinned(tag: str | None, rule: dict[str, Any] | None = None) -> bool:
    if rule and re.search(rule["regex"], tag or ""):
        return True
    return split_tag(tag) is not None


def in_track(tag: str | None, version: str | None) -> bool:
    """True if `version` belongs to the numeric track a floating tag follows ('7-alpine'/'v7' -> 7.x, '10.11' -> 10.11.x).
    A tag with no numeric track at all ('alpine', 'latest') follows everything."""
    m = re.match(r"[vV]?(\d+(?:\.\d+)*)", tag or "")
    if not m:
        return True
    t = nums(m.group(1))
    return nums(version)[: len(t)] == t
