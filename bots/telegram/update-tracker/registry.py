"""Minimal async registry client: Docker Hub, GHCR, GCR (anonymous bearer-token auth)."""
import asyncio
import hashlib
import json
import re
import time

import aiohttp

ACCEPT = ", ".join([
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
])


class RegistryError(Exception):
    pass


class NotFound(RegistryError):
    pass


def split_ref(ref):
    """'jc21/x:2.1' -> (host, repo, tag|None, digest|None). Docker Hub is 'docker.io'."""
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


def canon(ref):
    h, r, _, _ = split_ref(ref)
    return f"{h}/{r}"


class RegistryClient:
    def __init__(self, session, timeout=20, max_tag_pages=10, dockerhub_auth=None):
        self.s = session
        self.timeout = aiohttp.ClientTimeout(total=timeout)
        self.max_pages = max_tag_pages
        self.hub_auth = dockerhub_auth  # (user, token) or None
        self._tokens = {}
        self._tags = {}

    async def _token(self, host, repo, challenge):
        params = dict(re.findall(r'(\w+)="([^"]*)"', challenge))
        realm = params.get("realm")
        if not realm:
            raise RegistryError(f"{host}: auth challenge without realm")
        q = {"scope": params.get("scope") or f"repository:{repo}:pull"}
        if params.get("service"):
            q["service"] = params["service"]
        auth = aiohttp.BasicAuth(*self.hub_auth) if (host == "docker.io" and self.hub_auth) else None
        try:
            async with self.s.get(realm, params=q, auth=auth, timeout=self.timeout) as r:
                if r.status != 200:
                    raise RegistryError(f"{host}: token endpoint HTTP {r.status}")
                j = await r.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            raise RegistryError(f"{host}: token request failed: {type(e).__name__}") from e
        tok = j.get("token") or j.get("access_token")
        if not tok:
            raise RegistryError(f"{host}: no token in auth response")
        self._tokens[(host, repo)] = (tok, time.time() + max(int(j.get("expires_in", 60)) - 10, 10))

    async def _fetch(self, method, host, repo, path, accept=None):
        base = "registry-1.docker.io" if host == "docker.io" else host
        url = path if path.startswith("http") else f"https://{base}{path}"
        for attempt in range(2):
            headers = {"User-Agent": "gnode-update-tracker"}
            if accept:
                headers["Accept"] = accept
            tok = self._tokens.get((host, repo))
            if tok and tok[1] > time.time():
                headers["Authorization"] = f"Bearer {tok[0]}"
            challenge = ""
            try:
                async with self.s.request(method, url, headers=headers, timeout=self.timeout) as r:
                    if r.status == 401 and attempt == 0:
                        challenge = r.headers.get("WWW-Authenticate", "")
                        await r.read()
                    else:
                        body = await r.read() if method == "GET" else b""
                        if r.status == 404:
                            raise NotFound(f"{host}/{repo}: not found")
                        if r.status == 429:
                            raise RegistryError(f"{host}: rate limited (HTTP 429)")
                        if r.status >= 400:
                            raise RegistryError(f"{host}/{repo}: HTTP {r.status}")
                        return r.status, r.headers.copy(), body
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                raise RegistryError(f"{host}: {type(e).__name__}: {e}") from e
            if not challenge.lower().startswith("bearer"):
                raise RegistryError(f"{host}/{repo}: unauthorized")
            await self._token(host, repo, challenge)
        raise RegistryError(f"{host}/{repo}: unauthorized")

    async def manifest_digest(self, image, tag):
        host, repo, _, _ = split_ref(image)
        _, h, _ = await self._fetch("HEAD", host, repo, f"/v2/{repo}/manifests/{tag}", ACCEPT)
        d = h.get("Docker-Content-Digest")
        if d:
            return d
        _, h, body = await self._fetch("GET", host, repo, f"/v2/{repo}/manifests/{tag}", ACCEPT)
        return h.get("Docker-Content-Digest") or "sha256:" + hashlib.sha256(body).hexdigest()

    async def tag_exists(self, image, tag):
        try:
            await self.manifest_digest(image, tag)
            return True
        except NotFound:
            return False

    async def list_tags(self, image):
        host, repo, _, _ = split_ref(image)
        ck = (host, repo)
        c = self._tags.get(ck)
        if c and c[0] > time.time():
            return c[1]
        tags, path = [], f"/v2/{repo}/tags/list?n=1000"
        for _ in range(self.max_pages):
            _, h, body = await self._fetch("GET", host, repo, path)
            tags += json.loads(body).get("tags") or []
            m = re.search(r'<([^>]+)>;\s*rel="next"', h.get("Link", ""))
            if not m:
                break
            path = m.group(1)
        self._tags[ck] = (time.time() + 600, tags)
        return tags
