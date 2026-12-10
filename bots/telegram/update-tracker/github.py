"""GitHub release lookup with ETag caching and rate-limit handling."""
import asyncio
import re
import time
from urllib.parse import urlencode

import aiohttp

import logutil
from versions import dotted, key, nums, strip_v

import logging
log = logging.getLogger("github")


class GitHubError(Exception):
    pass


class NotFoundError(GitHubError):
    pass


class GitHubClient:
    def __init__(self, session, db, cfg, token=None):
        self.s, self.db, self.token = session, db, token
        self.base = cfg["api_url"].rstrip("/")
        self.ttl = cfg["cache_ttl_minutes"] * 60
        self.timeout = aiohttp.ClientTimeout(total=cfg["timeout_seconds"])
        self.min_remaining = cfg["min_remaining"]
        self.rate = {"limit": None, "remaining": None, "reset": None}

    def _track(self, h):
        for k in ("limit", "remaining", "reset"):
            v = h.get(f"X-RateLimit-{k.capitalize()}")
            if v is not None:
                self.rate[k] = int(v)

    async def _get(self, path, params=None):
        qs = urlencode(sorted((params or {}).items()))
        ck = f"{path}?{qs}"
        cached = self.db.cache_get(ck)
        if cached and time.time() - cached["fetched_at"] < self.ttl:
            return cached["body"]
        rem, reset = self.rate["remaining"], self.rate["reset"]
        if rem is not None and rem <= self.min_remaining and reset and time.time() < reset:
            if cached:
                return cached["body"]
            raise GitHubError(f"rate limit exhausted until {time.strftime('%H:%M UTC', time.gmtime(reset))}")
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
                   "User-Agent": "gnode-update-tracker"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if cached and cached["etag"]:
            headers["If-None-Match"] = cached["etag"]
        try:
            async with self.s.get(self.base + path, headers=headers, params=params, timeout=self.timeout) as r:
                self._track(r.headers)
                logutil.ev(log, "github.response", path=path, status=r.status, remaining=self.rate["remaining"])
                if r.status == 304 and cached:
                    self.db.cache_touch(ck)
                    return cached["body"]
                if r.status == 200:
                    body = await r.json()
                    self.db.cache_put(ck, r.headers.get("ETag"), body)
                    return body
                if r.status == 404:
                    raise NotFoundError("repository or release not found")
                if r.status in (403, 429):
                    if cached:
                        return cached["body"]
                    raise GitHubError(f"HTTP {r.status} (rate limited or forbidden)")
                raise GitHubError(f"HTTP {r.status}")
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            if cached:
                return cached["body"]
            raise GitHubError(f"{type(e).__name__}: {e}") from e

    @staticmethod
    def _rel(r):
        tag = r["tag_name"]
        return {"tag": tag, "version": dotted(tag) or strip_v(tag), "name": r.get("name") or tag,
                "published_at": r.get("published_at"), "body": (r.get("body") or "")[:3000],
                "url": r.get("html_url"), "prerelease": bool(r.get("prerelease"))}

    async def latest_release(self, repo, mode="releases", tag_regex=None, max_pages=3):
        rx = re.compile(tag_regex) if tag_regex else None
        if mode == "releases":
            try:
                if rx is None:
                    return self._rel(await self._get(f"/repos/{repo}/releases/latest"))
                lst = await self._get(f"/repos/{repo}/releases", {"per_page": "50"})
                ok = [r for r in lst if not r.get("draft") and not r.get("prerelease") and rx.search(r["tag_name"])]
                if ok:
                    return self._rel(max(ok, key=lambda r: key(r["tag_name"])))
            except NotFoundError:
                pass
        best = None
        for page in range(1, max_pages + 1):
            lst = await self._get(f"/repos/{repo}/tags", {"per_page": "100", "page": str(page)})
            for t in lst:
                n = t["name"]
                if (rx and not rx.search(n)) or not nums(n):
                    continue
                if best is None or key(n) > key(best):
                    best = n
            if len(lst) < 100:
                break
        if best:
            return {"tag": best, "version": dotted(best) or strip_v(best), "name": best, "published_at": None, "body": "",
                    "url": f"https://github.com/{repo}/releases/tag/{best}", "prerelease": False}
        raise GitHubError("no release or matching tag found")
