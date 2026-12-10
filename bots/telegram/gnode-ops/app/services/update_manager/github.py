"""GitHub release lookup with ETag caching (table `http_cache`) and rate-limit handling.

The repo slug is validated (no `..`/path traversal with the token attached), redirects are
not followed, and response bodies are streamed with a hard cap before caching/parsing.
"""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

import aiohttp

from app.core.exceptions import GnodeError
from app.core.redaction import ev, redact
from app.infrastructure.database.db import Database
from app.services.update_manager.versions import dotted, is_prerelease, key, nums, strip_v

log = logging.getLogger("github")

MAX_BODY = 2_000_000
_OWNER_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
_REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")


def validate_repo(repo: str) -> str:
    """owner/repo only; rejects `..`, extra path segments and anything needing escaping."""
    parts = repo.split("/") if isinstance(repo, str) else []
    if len(parts) != 2 or not _OWNER_RE.match(parts[0]) or not _REPO_RE.match(parts[1]) or ".." in parts[1]:
        raise GitHubError(f"invalid GitHub repository {repo!r} (expected owner/repo)")
    return f"{quote(parts[0], safe='')}/{quote(parts[1], safe='')}"


class GitHubError(GnodeError):
    code = "github"


class GitHubNotFound(GitHubError):
    code = "github_not_found"


class GitHubClient:
    def __init__(self, session: aiohttp.ClientSession, db: Database, *, api_url: str = "https://api.github.com", token: str | None = None,
                 cache_ttl_minutes: int = 30, timeout_seconds: float = 20, min_remaining: int = 5) -> None:
        self.s, self.db, self.token = session, db, token
        u = urlsplit(api_url)
        loopback = u.hostname in ("127.0.0.1", "localhost", "::1")
        if u.scheme != "https" and not (u.scheme == "http" and loopback):
            raise GitHubError("GitHub API URL must be https (http only for loopback tests); the token is never sent in plaintext")
        self.base = api_url.rstrip("/")
        self.ttl = cache_ttl_minutes * 60
        self.timeout = aiohttp.ClientTimeout(total=timeout_seconds)
        self.min_remaining = min_remaining
        self.rate: dict[str, int | None] = {"limit": None, "remaining": None, "reset": None}

    def _track(self, h: Any) -> None:
        for k in ("limit", "remaining", "reset"):
            v = h.get(f"X-RateLimit-{k.capitalize()}")
            if v is not None:
                try:
                    self.rate[k] = int(v)
                except (TypeError, ValueError):
                    pass

    async def _cache_get(self, ck: str) -> dict[str, Any] | None:
        return await self.db.fetchone("SELECT etag, body, fetched_at FROM http_cache WHERE key=?", (ck,))

    async def _get(self, path: str, params: dict[str, str] | None = None) -> Any:
        ck = f"gh:{path}?{urlencode(sorted((params or {}).items()))}"
        cached = await self._cache_get(ck)
        if cached and time.time() - cached["fetched_at"] < self.ttl:
            return json.loads(cached["body"])
        rem, reset = self.rate["remaining"], self.rate["reset"]
        if rem is not None and rem <= self.min_remaining and reset and time.time() < reset:
            if cached:
                return json.loads(cached["body"])
            raise GitHubError(f"rate limit exhausted until {time.strftime('%H:%M UTC', time.gmtime(reset))}")
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "gnode-ops"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if cached and cached["etag"]:
            headers["If-None-Match"] = cached["etag"]
        try:
            async with self.s.get(self.base + path, headers=headers, params=params, timeout=self.timeout,
                                  allow_redirects=False) as r:
                self._track(r.headers)
                ev(log, "github.response", path=path, status=r.status, remaining=self.rate["remaining"])
                if r.status == 304 and cached:
                    await self.db.execute("UPDATE http_cache SET fetched_at=? WHERE key=?", (time.time(), ck))
                    return json.loads(cached["body"])
                if r.status == 200:
                    raw = bytearray()
                    async for chunk in r.content.iter_chunked(65536):
                        raw += chunk
                        if len(raw) > MAX_BODY:
                            raise GitHubError(f"GitHub response exceeded {MAX_BODY} bytes")
                    body = json.loads(bytes(raw))
                    await self.db.execute(
                        "INSERT INTO http_cache(key,etag,body,fetched_at) VALUES (?,?,?,?) "
                        "ON CONFLICT(key) DO UPDATE SET etag=excluded.etag, body=excluded.body, fetched_at=excluded.fetched_at",
                        (ck, r.headers.get("ETag"), json.dumps(body), time.time()))
                    return body
                if r.status == 404:
                    raise GitHubNotFound("repository or release not found")
                if r.status in (403, 429):
                    if cached:
                        return json.loads(cached["body"])
                    raise GitHubError(f"HTTP {r.status} (rate limited or forbidden)")
                raise GitHubError(f"HTTP {r.status}")
        except (aiohttp.ClientError, TimeoutError) as e:
            if cached:
                return json.loads(cached["body"])
            raise GitHubError(redact(f"{type(e).__name__}: {e}")) from e

    @staticmethod
    def _rel(r: dict[str, Any]) -> dict[str, Any]:
        tag = r["tag_name"]
        return {"tag": tag, "version": dotted(tag) or strip_v(tag), "name": r.get("name") or tag, "published_at": r.get("published_at"),
                "body": (r.get("body") or "")[:3000], "url": r.get("html_url"), "prerelease": bool(r.get("prerelease"))}

    async def latest_release(self, repo: str, mode: str = "releases", tag_regex: str | None = None, max_pages: int = 3) -> dict[str, Any]:
        repo = validate_repo(repo)
        if mode not in ("releases", "tags"):
            raise GitHubError(f"unknown github mode {mode!r}")
        max_pages = max(1, min(int(max_pages), 10))
        try:
            rx = re.compile(tag_regex) if tag_regex else None
        except re.error as e:
            raise GitHubError(f"invalid tag_regex: {e}") from e
        if mode == "releases":
            try:
                if rx is None:
                    return self._rel(await self._get(f"/repos/{repo}/releases/latest"))
                lst = await self._get(f"/repos/{repo}/releases", {"per_page": "50"})
                ok = [r for r in lst if not r.get("draft") and not r.get("prerelease") and not is_prerelease(r["tag_name"])
                      and rx.search(r["tag_name"])]
                if ok:
                    return self._rel(max(ok, key=lambda r: key(r["tag_name"])))
            except GitHubNotFound:
                pass
        best: str | None = None
        for page in range(1, max_pages + 1):
            lst = await self._get(f"/repos/{repo}/tags", {"per_page": "100", "page": str(page)})
            for t in lst:
                n = t["name"]
                if (rx and not rx.search(n)) or not nums(n) or is_prerelease(n):      # C-8: prerelease tags are never "latest"
                    continue
                if best is None or key(n) > key(best):
                    best = n
            if len(lst) < 100:
                break
        if best:
            return {"tag": best, "version": dotted(best) or strip_v(best), "name": best, "published_at": None, "body": "",
                    "url": f"https://github.com/{repo}/releases/tag/{best}", "prerelease": False}
        raise GitHubError("no release or matching tag found")
