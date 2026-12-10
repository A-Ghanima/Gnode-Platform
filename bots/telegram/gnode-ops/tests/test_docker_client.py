from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.core.exceptions import DockerError, DockerUnavailable, ValidationError
from app.infrastructure.docker import DockerClient
from tests.fake_docker import FakeDocker, inspect_json


@pytest.fixture
def fake(tmp_path: Path) -> FakeDocker:
    return FakeDocker(tmp_path / "bin")


def client(f: FakeDocker, **kw: str) -> DockerClient:
    return DockerClient(binary=f.binary, **kw)


async def test_containers_parsed_from_inspect(fake: FakeDocker, tmp_path: Path) -> None:
    cfile = tmp_path / "docker-compose.yml"
    cfile.write_text("services: {}\n")
    fake.set("ps", "a\nb\n")
    fake.set("inspect", json.dumps([inspect_json("web", project="p", service="web", files=str(cfile), workdir=str(tmp_path), health="healthy")]))
    (c,) = await client(fake).containers()
    assert c.name == "web" and c.health == "healthy" and c.project == "p" and c.config_files == (str(cfile),) and c.ips == ("172.20.0.5",)
    ctx = client(fake).ctx_from(c)
    assert ctx.service == "web" and ctx.files == (str(cfile),)


async def test_ctx_from_refuses_non_compose_and_invisible_files(fake: FakeDocker, tmp_path: Path) -> None:
    fake.set("ps", "a\n")
    fake.set("inspect", json.dumps([inspect_json("x", project=None)]))
    (c,) = await client(fake).containers()
    with pytest.raises(DockerError, match="not created by Docker Compose"):
        client(fake).ctx_from(c)
    fake.set("inspect", json.dumps([inspect_json("x", files="/nonexistent/c.yml", workdir=str(tmp_path))]))
    (c,) = await client(fake).containers()
    with pytest.raises(DockerError, match="not visible"):
        client(fake).ctx_from(c)


async def test_compose_mutations_use_fixed_argv_and_only_the_allowed_verbs(fake: FakeDocker, tmp_path: Path) -> None:
    from app.infrastructure.docker import ComposeCtx
    ctx = ComposeCtx("proj", str(tmp_path), ("/a/c.yml",), ("/a/.env",), "web")
    fake.set("compose")
    c = client(fake)
    await c.compose_pull(ctx)
    await c.compose_up(ctx)
    pull, up = fake.calls()
    base = ["compose", "--project-name", "proj", "--project-directory", str(tmp_path), "--env-file", "/a/.env", "-f", "/a/c.yml"]
    assert pull == [*base, "pull", "web"] and up == [*base, "up", "-d", "--no-deps", "web"]
    for forbidden in ("down", "rm", "prune", "kill"):
        assert forbidden not in pull + up
    assert not any(hasattr(c, n) for n in ("compose_down", "prune", "run", "rm", "remove_volume"))


@pytest.mark.parametrize("bad", ["a b", "a;rm -rf /", "$(id)", "../x", "", "-rf", "a\nb", "a" * 200])
async def test_hostile_names_never_reach_docker(fake: FakeDocker, bad: str) -> None:
    c = client(fake)
    for call in (c.get(bad), c.container_action(bad, "restart"), c.logs(bad)):
        with pytest.raises(ValidationError):
            await call
    assert fake.calls() == []


async def test_container_action_is_limited_to_start_stop_restart(fake: FakeDocker) -> None:
    fake.set("restart")
    c = client(fake)
    await c.container_action("web", "restart")
    assert fake.calls() == [["restart", "web"]]
    for bad in ("rm", "kill", "exec", "restart; id", "pause"):
        with pytest.raises(ValidationError):
            await c.container_action("web", bad)


async def test_shell_metacharacters_in_values_are_passed_as_one_literal_argument(fake: FakeDocker) -> None:
    # exec_check takes inventory-defined argv; a metacharacter is just data because no shell is involved
    await client(fake).exec_check("web", ["echo", "a; touch /tmp/pwned && $(id)"])
    assert fake.calls() == [["exec", "web", "echo", "a; touch /tmp/pwned && $(id)"]]
    assert not Path("/tmp/pwned").exists()


async def test_child_env_is_clean_and_carries_only_docker_settings(fake: FakeDocker, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SECRET_CANARY", "do-not-leak")
    monkeypatch.setenv("TELEGRAM_TOKEN", "123456789:" + "x" * 35)
    fake.set("version", "27.0.1\n")
    await client(fake, docker_host="tcp://socket-proxy:2375", docker_config="/cfg").version()
    (env,) = fake.call_envs()
    assert env == {"DOCKER_HOST": "tcp://socket-proxy:2375", "DOCKER_CONFIG": "/cfg"}


async def test_errors_are_classified_and_redacted(fake: FakeDocker) -> None:
    fake.set("pull", rc=1, err="Error response from daemon: unauthorized: password=hunter2hunter2")
    with pytest.raises(DockerError) as ei:
        await client(fake).pull_image("ghcr.io/acme/web:1.2.3")
    assert "hunter2hunter2" not in str(ei.value)
    fake.set("version", rc=1, err="Cannot connect to the Docker daemon at unix:///var/run/docker.sock")
    with pytest.raises(DockerUnavailable):
        await client(fake).version()


async def test_timeout_kills_the_process(fake: FakeDocker) -> None:
    fake.set("version", sleep=30)
    with pytest.raises(DockerError, match="timed out"):
        await client(fake)._d("version", timeout=0.5)


async def test_missing_binary_is_reported_cleanly(tmp_path: Path) -> None:
    with pytest.raises(DockerUnavailable, match="not found"):
        await DockerClient(binary=str(tmp_path / "nope")).version()


async def test_logs_are_bounded_and_redacted(fake: FakeDocker) -> None:
    fake.set("logs", out="started\nTOKEN=abcdefghijklmnop1234\n")
    out = await client(fake).logs("web", tail=99999)
    assert "abcdefghijklmnop1234" not in out and fake.calls()[0][:3] == ["logs", "--tail", "500"]


async def test_image_ref_validation(fake: FakeDocker) -> None:
    with pytest.raises(ValidationError):
        await client(fake).pull_image("img; id")
    fake.set("image inspect", rc=1)
    assert await client(fake).image_info("nginx:alpine") is None
