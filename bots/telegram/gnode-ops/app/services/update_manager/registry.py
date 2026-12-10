"""Minimal async registry client (Docker Hub, GHCR, GCR, others speaking the v2 API) with bearer-token auth.

C-9: the legacy client was anonymous, so checks failed for private GHCR images even though `docker pull` worked. Credentials
can now be supplied per registry host (from environment variables, never from a file this code prints).

SSRF / credential-leak rules (rc2): the `WWW-Authenticate` realm and any `Link: rel="next"` URL are
registry-controlled input. A realm must be https on the registry host itself or a known auth host for
it (docker.io -> auth.docker.io); pagination must stay on the registry origin; redirects are not
followed; Authorization/Basic headers are therefore never sent to a different origin. Response bodies
are streamed with a hard cap. The only exception is an explicit `base_override` (tests), where the
override origin itself is the allow-list.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import time
from collections.abc import Mapping
from typing import Any
from urllib.parse import urljoin, urlsplit

import aiohttp

from app.core.exceptions import GnodeError
from app.core.redaction import redact
from app.services.update_manager.refs import split_ref

MAX_BODY = 4_000_000        # tags list / manifest ceiling, streamed
MAX_TOKEN_BODY = 65_536
# Known token-endpoint hosts per registry host (in addition to the registry host itself).
_AUTH_HOSTS: dict[str, frozenset[str]] = {
    "docker.io": frozenset({"auth.docker.io"}),
    "registry-1.docker.io": frozenset({"auth.docker.io"}),
    "ghcr.io": frozenset({"ghcr.io"}),
    "gcr.io": frozenset({"gcr.io", "oauth2.googleapis.com"}),
    "quay.io": frozenset({"quay.io"}),
}
_HOST_RE = re.compile(r"^[a-z0-9]([a-z0-9.-]*[a-z0-9])?(:\d{1,5})?$")
_REPO_RE = re.compile(r"^[a-z0-9]+([._/-][a-z0-9]+)*$")
_TAG_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")

ACCEPT = ", ".join([
    "application/vnd.oci.image.index.v1+json", "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.manifest.v1+json", "application/vnd.docker.distribution.manifest.v2+json",
])


class RegistryError(GnodeError):
    code = "registry"


class RegistryNotFound(RegistryError):
    code = "registry_not_found"


class RegistryClient:
    def __init__(self, session: aiohttp.ClientSession, timeout: float = 20, max_tag_pages: int = 10,
                 credentials: Mapping[str, tuple[str, str]] | None = None, base_override: Mapping[str, str] | None = None) -> None:
        self.s = session
        self.timeout = aiohttp.ClientTimeout(total=timeout)
        self.max_pages = max_tag_pages
        self.creds = dict(credentials or {})
        self.base_override = dict(base_override or {})      # tests: host -> "http://127.0.0.1:port"
        self._tokens: dict[tuple[str, str], tuple[str, float]] = {}
        self._tags: dict[tuple[str, str], tuple[float, list[str]]] = {}

    def _base(self, host: str) -> str:
        if host in self.base_override:
            return self.base_override[host]
        return "https://registry-1.docker.io" if host == "docker.io" else f"https://{host}"

    @staticmethod
    def _origin(url: str) -> tuple[str, str, int | None]:
        u = urlsplit(url)
        return (u.scheme.lower(), (u.hostname or "").lower(), u.port)

    @staticmethod
    async def _read_capped(r: aiohttp.ClientResponse, cap: int) -> bytes:
        body = bytearray()
        async for chunk in r.content.iter_chunked(65536):
            body += chunk
            if len(body) > cap:
                raise RegistryError(f"registry response exceeded {cap} bytes")
        return bytes(body)

    def _validate_host_repo_tag(self, host: str, repo: str, tag: str | None = None) -> None:
        if not _HOST_RE.match(host) or ".." in host:
            raise RegistryError(f"invalid registry host {host!r}")
        if not _REPO_RE.match(repo):
            raise RegistryError(f"invalid repository name {repo!r}")
        if tag is not None and not _TAG_RE.match(tag):
            raise RegistryError(f"invalid image tag {tag!r}")

    def _validate_realm(self, host: str, realm: str) -> str:
        """Return the realm URL if it is safe to send credentials to, else raise."""
        u = urlsplit(realm)
        if u.username or u.password:
            raise RegistryError(f"{host}: auth realm with embedded credentials refused")
        if host in self.base_override:
            if self._origin(realm) != self._origin(self.base_override[host]):
                raise RegistryError(f"{host}: auth realm is not on the configured registry origin; refused")
            return realm
        if u.scheme.lower() != "https":
            raise RegistryError(f"{host}: auth realm is not https; refused")
        realm_host = (u.hostname or "").lower()
        try:
            ipaddress.ip_address(realm_host)
        except ValueError:
            pass
        else:
            raise RegistryError(f"{host}: auth realm is an IP literal; refused")
        allowed = {host, f"auth.{host}"} | set(_AUTH_HOSTS.get(host, frozenset()))
        if realm_host not in allowed:
            raise RegistryError(f"{host}: auth realm host {realm_host!r} is not an allowed auth host; refused")
        return realm

    def _validate_next(self, host: str, current_path: str, nxt: str) -> str:
        """Pagination must stay on the registry origin; returns a path (never an absolute URL)."""
        base = self._base(host)
        absolute = urljoin(base + current_path, nxt)
        if self._origin(absolute) != self._origin(base):
            raise RegistryError(f"{host}: pagination Link points to a different origin; refused")
        u = urlsplit(absolute)
        if not u.path.startswith("/v2/"):
            raise RegistryError(f"{host}: pagination Link path is not a registry path; refused")
        return u.path + (f"?{u.query}" if u.query else "")

    async def _token(self, host: str, repo: str, challenge: str) -> None:
        params = dict(re.findall(r'(\w+)="([^"]*)"', challenge))
        realm_raw = params.get("realm")
        if not realm_raw:
            raise RegistryError(f"{host}: auth challenge without realm")
        realm = self._validate_realm(host, realm_raw)
        q = {"scope": params.get("scope") or f"repository:{repo}:pull"}
        if params.get("service"):
            q["service"] = params["service"]
        cred = self.creds.get(host)
        hdrs = {"Authorization": aiohttp.encode_basic_auth(*cred)} if cred else None
        try:
            async with self.s.get(realm, params=q, headers=hdrs, timeout=self.timeout, allow_redirects=False) as r:
                if r.status != 200:
                    raise RegistryError(f"{host}: token endpoint HTTP {r.status}" + (" (credentials rejected)" if cred and r.status in (401, 403) else ""))
                j = json.loads(await self._read_capped(r, MAX_TOKEN_BODY))
        except (aiohttp.ClientError, TimeoutError) as e:
            raise RegistryError(f"{host}: token request failed: {type(e).__name__}") from e
        if not isinstance(j, dict):
            raise RegistryError(f"{host}: malformed auth response")
        tok = j.get("token") or j.get("access_token")
        if not tok:
            raise RegistryError(f"{host}: no token in auth response")
        try:
            expires = int(j.get("expires_in", 60))
        except (TypeError, ValueError):
            expires = 60
        self._tokens[(host, repo)] = (str(tok), time.time() + max(min(expires, 3600) - 10, 10))

    async def _fetch(self, method: str, host: str, repo: str, path: str, accept: str | None = None) -> tuple[int, Any, bytes]:
        if path.startswith(("http://", "https://")):
            # Absolute URLs only ever arrive via pagination, already validated; re-check anyway
            # so a bearer token can never be sent to a different origin.
            if self._origin(path) != self._origin(self._base(host)):
                raise RegistryError(f"{host}: refusing to send credentials to a different origin")
            url = path
        elif path.startswith("/"):
            url = f"{self._base(host)}{path}"
        else:
            raise RegistryError(f"{host}: invalid registry path")
        for attempt in range(2):
            headers = {"User-Agent": "gnode-ops"}
            if accept:
                headers["Accept"] = accept
            tok = self._tokens.get((host, repo))
            if tok and tok[1] > time.time():
                headers["Authorization"] = f"Bearer {tok[0]}"
            challenge = ""
            try:
                async with self.s.request(method, url, headers=headers, timeout=self.timeout, allow_redirects=False) as r:
                    if r.status == 401 and attempt == 0:
                        challenge = r.headers.get("WWW-Authenticate", "")
                        await self._read_capped(r, MAX_TOKEN_BODY)
                    else:
                        body = await self._read_capped(r, MAX_BODY) if method == "GET" else b""
                        if r.status == 404:
                            raise RegistryNotFound(f"{host}/{repo}: not found")
                        if r.status == 429:
                            raise RegistryError(f"{host}: rate limited (HTTP 429)")
                        if r.status >= 400:
                            raise RegistryError(f"{host}/{repo}: HTTP {r.status}")
                        return r.status, r.headers.copy(), body
            except (aiohttp.ClientError, TimeoutError) as e:
                raise RegistryError(redact(f"{host}: {type(e).__name__}: {e}")) from e
            if not challenge.lower().startswith("bearer"):
                raise RegistryError(f"{host}/{repo}: unauthorized" + ("" if host in self.creds else " (no credentials configured for this registry)"))
            await self._token(host, repo, challenge)
        raise RegistryError(f"{host}/{repo}: unauthorized")

    async def manifest_digest(self, image: str, tag: str) -> str:
        host, repo, _, _ = split_ref(image)
        self._validate_host_repo_tag(host, repo, tag)
        _, h, _ = await self._fetch("HEAD", host, repo, f"/v2/{repo}/manifests/{tag}", ACCEPT)
        d = h.get("Docker-Content-Digest")
        if d:
            return str(d)
        _, h, body = await self._fetch("GET", host, repo, f"/v2/{repo}/manifests/{tag}", ACCEPT)
        return str(h.get("Docker-Content-Digest") or "sha256:" + hashlib.sha256(body).hexdigest())

    async def tag_exists(self, image: str, tag: str) -> bool:
        try:
            await self.manifest_digest(image, tag)
            return True
        except RegistryNotFound:
            return False

    async def list_tags(self, image: str) -> list[str]:
        host, repo, _, _ = split_ref(image)
        self._validate_host_repo_tag(host, repo)
        ck = (host, repo)
        c = self._tags.get(ck)
        if c and c[0] > time.time():
            return c[1]
        tags: list[str] = []
        path = f"/v2/{repo}/tags/list?n=1000"
        for _ in range(self.max_pages):
            _, h, body = await self._fetch("GET", host, repo, path)
            parsed = json.loads(body)
            page = parsed.get("tags") if isinstance(parsed, dict) else None
            tags += [t for t in (page or []) if isinstance(t, str) and _TAG_RE.match(t)]
            m = re.search(r'<([^>]+)>;\s*rel="next"', h.get("Link", ""))
            if not m:
                break
            path = self._validate_next(host, path, m.group(1))
        self._tags[ck] = (time.time() + 600, tags)
        return tags


