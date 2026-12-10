"""Tag / version helpers (pure functions, no I/O)."""
import re

_NUM = re.compile(r"\d+")
_DOTTED = re.compile(r"\d+(?:\.\d+)+")
SEMVER_TAG = re.compile(r"^(?P<p>v?)(?P<v>\d+(?:\.\d+){2,})(?P<s>(?:[-_+][A-Za-z0-9._+-]*)?)$")
_W = 10


def nums(s):
    return tuple(int(x) for x in _NUM.findall(s or ""))


def key(s):
    t = nums(s)[:_W]
    return t + (0,) * (_W - len(t))


def split_tag(tag):
    """'v1.2.3-alpine' -> ('v', '1.2.3', '-alpine'); None for floating tags."""
    m = SEMVER_TAG.match(tag or "")
    return (m["p"], m["v"], m["s"]) if m else None


def strip_v(s):
    return re.sub(r"^[vV](?=\d)", "", s or "")


def dotted(s):
    m = _DOTTED.search(s or "")
    return m.group(0) if m else None


def candidates(current_tag, latest_tag):
    """Docker tags that would correspond to a GitHub release tag, in the current tag's style."""
    cs, lv = split_tag(current_tag), dotted(latest_tag)
    if not cs or not lv:
        return []
    p, _, s = cs
    return list(dict.fromkeys([f"{p}{lv}{s}", f"{'' if p else 'v'}{lv}{s}"]))


def newer_same_style(tags, current):
    cs = split_tag(current)
    if not cs:
        return []
    n = len(cs[1].split("."))
    out = []
    for t in tags:
        ts = split_tag(t)
        if ts and ts[0] == cs[0] and ts[2] == cs[2] and len(ts[1].split(".")) == n and key(t) > key(current):
            out.append(t)
    return out


def is_pinned(tag, rule=None):
    if rule and re.search(rule["regex"], tag or ""):
        return True
    return split_tag(tag) is not None


def in_track(tag, version):
    """True if `version` belongs to the numeric track a floating tag follows ('7-alpine' -> 7.x, '10.11' -> 10.11.x)."""
    m = re.match(r"\d+(?:\.\d+)*", tag or "")
    if not m:
        return True
    t = nums(m.group(0))
    return nums(version)[: len(t)] == t
