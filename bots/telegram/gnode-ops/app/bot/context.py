from __future__ import annotations

from dataclasses import dataclass

from app.core.config import Settings
from app.infrastructure.database.db import Database
from app.infrastructure.database.locks import LockManager
from app.scheduler import Scheduler
from app.services.audit_manager.service import AuditManager
from app.services.backup_manager.engine import BackupEngine
from app.services.confirmation import ConfirmationService
from app.services.docker_manager import DockerManager
from app.services.notification_manager import NotificationManager
from app.services.system_monitor import SystemMonitor
from app.services.update_manager.checker import Checker
from app.services.update_manager.engine import UpdateEngine
from app.services.user_manager.service import UserManager


@dataclass
class Services:
    settings: Settings
    db: Database
    locks: LockManager
    users: UserManager
    audit: AuditManager
    confirmations: ConfirmationService
    notifications: NotificationManager
    backups: BackupEngine
    docker: DockerManager
    monitor: SystemMonitor
    scheduler: Scheduler | None = None
    updates: UpdateEngine | None = None
    checker: Checker | None = None
