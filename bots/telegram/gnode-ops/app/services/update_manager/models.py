"""Data model of the update engine. Inventory items and scan results come from outside (inventory.json, the version checker);
plans are built by the engine and are what a confirmation is bound to."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from app.infrastructure.docker import ComposeCtx, ContainerInfo

UPDATE_AVAILABLE = "UPDATE_AVAILABLE"
Change = dict[str, Any]


@dataclass(frozen=True)
class InventoryItem:
    id: str
    name: str
    image: str
    kind: str = "service"                    # service | base_image | custom
    critical: bool = False
    stateful: bool = False
    update_policy: str = "manual"            # manual | never
    backup_target: str | None = None         # id of a backup target (config/backup_targets.json) used for the pre-update backup
    backup_exempt: bool = False              # deliberate opt-out for a stateful item (shown as a warning)
    verify: dict[str, Any] = field(default_factory=dict)
    verify_by_service: dict[str, dict[str, Any]] = field(default_factory=dict)
    max_major_step: int | None = None
    notes: str = ""
    # tracking (used by the checker, not by the update engine)
    group: str = ""                          # unit id: items of one upstream are shown and updated together
    group_name: str = ""
    category: str = ""
    github: str | None = None
    github_mode: str = "releases"
    tag_regex: str | None = None
    max_pages: int = 3
    registry_tags: dict[str, Any] | None = None
    version_probe: dict[str, Any] | None = None
    containers: tuple[str, ...] = ()         # exact container names, or "project/service" selectors (never bare service names)
    project: str | None = None               # explicit Compose project selector (with `service`, unambiguous matching)
    service: str | None = None               # explicit Compose service selector (with `project`)


@dataclass(frozen=True)
class ItemStatus:
    status: str
    installed_tag: str | None = None
    target_tag: str | None = None
    pinned: bool = False
    installed_version: str | None = None
    latest_version: str | None = None
    expected_digest: str | None = None       # registry manifest digest of the target, resolved by the checker at scan time


@dataclass(frozen=True)
class Unit:
    id: str
    name: str
    vk: str                                   # fingerprint of the available update; changes when a newer one appears
    items: tuple[tuple[InventoryItem, ItemStatus | None], ...]

    @property
    def critical(self) -> bool:
        return any(it.critical for it, _ in self.items)


class UnitProvider(Protocol):
    """Implemented by the version checker. The engine never decides *whether* an update exists, only how to apply it safely."""

    def unit(self, unit_id: str) -> Unit | None: ...
    def candidates(self) -> list[Unit]: ...
    def match(self, item: InventoryItem, containers: list[ContainerInfo]) -> list[ContainerInfo]: ...
    async def rescan(self, unit_ids: set[str], trigger: str) -> None: ...


@dataclass
class UpdateSettings:
    dry_run: bool = True
    backup_dir: Path = Path("/data/update-backups")
    pull_timeout_seconds: int = 900
    up_timeout_seconds: int = 300
    health_timeout_seconds: int = 180
    settle_seconds: int = 20
    min_free_bytes: int = 2_000_000_000
    pin_days: int = 7                         # a pre-update backup stays pinned this long after a verified success
    gnode_root: Path | None = None            # when set, label-supplied compose/env/workdir paths must live under it
    self_container_name: str | None = None    # the bot's own container: never updated by the engine
    compose_backup_keep: int = 20             # compose-backup directories retained (<=0 disables pruning)


@dataclass
class TargetPlan:
    container: ContainerInfo
    ctx: ComposeCtx
    changes: list[Change]
    env_files: list[str]
    resolved: str = ""
    expected_digest: str | None = None       # digest the pull must produce, bound into the plan hash
    file_hashes: tuple[tuple[str, str], ...] = ()   # (path, sha256 of full contents) for every compose/env file


@dataclass
class MemberPlan:
    item: InventoryItem
    status: ItemStatus
    mode: str                                 # pull_only | pinned | floating
    cur: str | None
    target: str | None
    targets: list[TargetPlan] = field(default_factory=list)
    expected_digest: str | None = None


@dataclass
class UpdatePlan:
    unit_id: str
    name: str = ""
    vk: str = ""
    critical: bool = False
    dry_run: bool = True
    members: list[MemberPlan] = field(default_factory=list)
    blockers: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    checks: list[str] = field(default_factory=list)
    plan_hash: str = ""

    @property
    def ok(self) -> bool:
        return not self.blockers


@dataclass(frozen=True)
class UpdateResult:
    op_id: int
    unit_id: str
    name: str
    status: str                               # success | partial | failed | blocked | aborted | dry_run
    summary: str
    recovery: str | None
    dry_run: bool
    from_version: str
    to_version: str
    log: tuple[str, ...]
