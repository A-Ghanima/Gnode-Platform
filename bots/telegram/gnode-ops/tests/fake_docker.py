"""A fake `docker` executable for tests: records argv (one JSON line per call) and answers from a JSON script file.
The script maps a key (the first N argv words joined by space) to {"rc": int, "out": str, "err": str}. The longest matching prefix wins."""

from __future__ import annotations

import json
import stat
from pathlib import Path

SCRIPT = '''#!/usr/bin/env python3
import json, os, sys, time
d = os.environ.get("FAKE_DOCKER_DIR") or os.path.dirname(os.path.abspath(__file__))
args = sys.argv[1:]
with open(os.path.join(d, "calls.jsonl"), "a") as f:
    f.write(json.dumps({"argv": args, "env": {k: v for k, v in os.environ.items() if k in ("DOCKER_HOST", "DOCKER_CONFIG", "SECRET_CANARY")}}) + "\\n")
resp = json.load(open(os.path.join(d, "script.json")))
best = None
for k in resp:
    ks = k.split(" ")
    if args[:len(ks)] == ks and (best is None or len(ks) > len(best.split(" "))):
        best = k
r = resp.get(best, {"rc": 0, "out": "", "err": ""}) if best else {"rc": 1, "out": "", "err": "fake docker: no script for " + " ".join(args)}
if r.get("sleep"):
    time.sleep(r["sleep"])
sys.stdout.write(r.get("out", "")); sys.stderr.write(r.get("err", ""))
sys.exit(r.get("rc", 0))
'''


class FakeDocker:
    def __init__(self, root: Path) -> None:
        self.dir = root
        self.dir.mkdir(parents=True, exist_ok=True)
        self.binary = str(self.dir / "docker")
        (self.dir / "docker").write_text(SCRIPT)
        (self.dir / "docker").chmod((self.dir / "docker").stat().st_mode | stat.S_IEXEC)
        self.responses: dict[str, dict[str, object]] = {}
        self.save()
        (self.dir / "calls.jsonl").write_text("")

    def set(self, key: str, out: str = "", rc: int = 0, err: str = "", sleep: float = 0) -> None:
        self.responses[key] = {"rc": rc, "out": out, "err": err, "sleep": sleep}
        self.save()

    def save(self) -> None:
        (self.dir / "script.json").write_text(json.dumps(self.responses))

    def calls(self) -> list[list[str]]:
        return [json.loads(line)["argv"] for line in (self.dir / "calls.jsonl").read_text().splitlines() if line]

    def call_envs(self) -> list[dict[str, str]]:
        return [json.loads(line)["env"] for line in (self.dir / "calls.jsonl").read_text().splitlines() if line]


def inspect_json(name: str, *, image_id: str = "sha256:" + "a" * 64, image_ref: str = "img:1", running: bool = True, health: str | None = None,
                 project: str | None = "p", service: str | None = "s", files: str = "", workdir: str = "", env_files: str = "",
                 restart_count: int = 0, started: str = "2026-12-01T00:00:00.000000000Z", mounts: list[dict[str, str]] | None = None,
                 state: str = "running") -> dict[str, object]:
    labels: dict[str, str] = {}
    if project:
        labels = {"com.docker.compose.project": project, "com.docker.compose.service": service or "",
                  "com.docker.compose.project.config_files": files, "com.docker.compose.project.working_dir": workdir,
                  "com.docker.compose.project.environment_file": env_files}
    st: dict[str, object] = {"Status": state, "Running": running, "Restarting": state == "restarting", "StartedAt": started}
    if health:
        st["Health"] = {"Status": health}
    return {"Id": "c" * 64, "Name": "/" + name, "Image": image_id, "RestartCount": restart_count,
            "Config": {"Image": image_ref, "Labels": labels}, "State": st,
            "Mounts": mounts if mounts is not None else [{"Type": "volume", "Destination": "/data"}],
            "NetworkSettings": {"Networks": {"n": {"IPAddress": "172.20.0.5"}}}}
