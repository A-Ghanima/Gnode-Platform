"""Image reference parsing (pure)."""

from __future__ import annotations


def split_ref(ref: str) -> tuple[str, str, str | None, str | None]:
    """'jc21/x:2.1' -> (host, repo, tag|None, digest|None). Docker Hub is 'docker.io'; official images get 'library/'."""
    digest = None
    if "@" in ref:
        ref, digest = ref.split("@", 1)
    tag = None
    if ":" in ref.rsplit("/", 1)[-1]:
        ref, tag = ref.rsplit(":", 1)
    parts = ref.split("/", 1)
    if len(parts) > 1 and ("." in parts[0] or ":" in parts[0] or parts[0] == "localhost"):
        host, repo = parts
    else:
        host, repo = "docker.io", ref
    if host in ("index.docker.io", "registry-1.docker.io"):
        host = "docker.io"
    if host == "docker.io" and "/" not in repo:
        repo = "library/" + repo
    return host, repo, tag, digest


def canon(ref: str) -> str:
    h, r, _, _ = split_ref(ref)
    return f"{h}/{r}"
