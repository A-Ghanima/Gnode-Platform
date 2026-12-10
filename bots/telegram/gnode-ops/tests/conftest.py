from __future__ import annotations

import time
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import pytest

from app.core.permissions import Actor, Role
from app.infrastructure.database.db import Database


class FakeClock:
    def __init__(self, start: float = 1_800_000_000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[Database]:
    d = Database(tmp_path / "data" / "test.db")
    await d.start()
    yield d
    await d.close()


def make_actor(role: Role, uid: int = 100) -> Actor:
    return Actor(uid, role, f"u{uid}")


@pytest.fixture
def actor() -> Callable[..., Actor]:
    return make_actor


@pytest.fixture
def real_clock() -> Callable[[], float]:
    return time.time
