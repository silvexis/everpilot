"""DBOS-backed durable event processing.

Import this module only when DATABASE_URL is configured: DBOS checkpoints
workflow state in Postgres. Workflows wrap the plain handlers — orchestration
stays a thin shell around engine-agnostic logic.

Lifecycle (DBOS 3): ``init_dbos`` constructs DBOS while the app is built;
``launch_dbos`` runs from the app lifespan after services are bound. Launch
applies DBOS system-database migrations, recovers pending workflows, and only
then can queues and schedules be persisted, because DBOS 3 stores both in the
system database. ``shutdown_dbos`` runs when the lifespan exits.
"""

import asyncio
import logging
import re
from datetime import datetime
from typing import Any

from dbos import DBOS, DBOSConfig, Queue
from fastapi import FastAPI

from everpilot.capabilities.dependencies.service import DependencyScanService
from everpilot.github.installations import InstallationService
from everpilot.orchestration.handlers import handle_github_event

logger = logging.getLogger(__name__)

#: Webhook events queue. Partitioned per repository once tasks carry a repo
#: key (M2); for M0 a global concurrency cap bounds burst processing.
WEBHOOK_QUEUE_NAME = "github-webhook-events"
WEBHOOK_QUEUE_GLOBAL_CONCURRENCY = 10

#: Daily dependency sweep, off the :00 mark (roadmap M3).
SCHEDULED_SCAN_NAME = "scheduled-dependency-scan"
SCHEDULED_SCAN_CRON = "23 6 * * *"

#: Set by ``launch_dbos`` from the system-database registration.
webhook_queue: Queue | None = None

# Set by the bind_* functions during app startup. DBOS recovery can replay
# workflows before the lifespan runs, so unbound-state must fail (and retry),
# never silently no-op: None after binding means "deliberately not configured".
_installations: InstallationService | None = None
_dependencies: DependencyScanService | None = None
_services_bound = False


def _require_bound() -> None:
    if not _services_bound:
        raise RuntimeError("DBOS services not bound yet — recovery will retry after startup")


async def run_github_event(event: str, payload: dict) -> None:  # type: ignore[type-arg]
    """Plain, testable body of the event workflow."""
    _require_bound()
    if _installations is None:
        raise RuntimeError("installation service missing — call bind_installation_service()")
    await handle_github_event(event, payload, _installations, _dependencies)


async def run_scheduled_scan() -> int:
    """Plain, testable body of the scheduled sweep."""
    _require_bound()
    if _dependencies is None:
        logger.info("Scheduled scan skipped: dependency scanning not configured")
        return 0
    created = await _dependencies.scan_all()
    logger.info("Scheduled dependency scan created %d tasks", created)
    return created


@DBOS.step()
async def _github_event_step(event: str, payload: dict) -> None:  # type: ignore[type-arg]
    # One coarse step: recovery re-runs an incomplete event exactly once more
    # instead of replaying events that already checkpointed as complete.
    await run_github_event(event, payload)


@DBOS.workflow()
async def process_github_event(event: str, payload: dict) -> None:  # type: ignore[type-arg]
    """Durable wrapper: survives crashes/restarts, resumes from the step checkpoint."""
    await _github_event_step(event, payload)


@DBOS.step()
async def _scheduled_scan_step() -> int:
    return await run_scheduled_scan()


@DBOS.workflow()
async def scheduled_dependency_scan(scheduled_time: datetime, context: Any) -> None:
    """Daily dependency sweep across all non-suspended installations (roadmap M3).

    DBOS 3 schedules call ``(scheduled_time, context)``. Runs started by DBOS 2
    passed ``(scheduled_time, actual_time)``; the second argument is unused, so
    those recover unchanged.
    """
    await _scheduled_scan_step()


class DBOSEventDispatcher:
    """Enqueues events as durable DBOS workflows."""

    async def dispatch(self, event: str, payload: dict) -> None:  # type: ignore[type-arg]
        if webhook_queue is None:
            raise RuntimeError("DBOS not launched yet — webhook queue unregistered")
        await webhook_queue.enqueue_async(process_github_event, event, payload)


def dbos_app_name(app_name: str) -> str:
    """DBOS app names allow only lowercase letters, digits, ``-`` and ``_``."""
    return re.sub(r"[^a-z0-9_-]+", "-", app_name.lower()).strip("-")


def init_dbos(app: FastAPI, app_name: str, database_url: str) -> DBOSEventDispatcher:
    """Construct DBOS; the app lifespan launches it via ``launch_dbos``."""
    config: DBOSConfig = {
        "name": dbos_app_name(app_name),
        "system_database_url": database_url,
    }
    DBOS(config=config)
    app.state.dbos_configured = True
    logger.info("DBOS configured (queue=%s)", WEBHOOK_QUEUE_NAME)
    return DBOSEventDispatcher()


async def launch_dbos() -> None:
    """Launch DBOS, then persist the webhook queue and the daily scan schedule.

    Call after ``bind_services`` so recovered workflows find their services.
    """
    global webhook_queue
    await asyncio.to_thread(DBOS.launch)
    webhook_queue = await DBOS.register_queue_async(
        WEBHOOK_QUEUE_NAME, global_concurrency=WEBHOOK_QUEUE_GLOBAL_CONCURRENCY
    )
    await DBOS.apply_schedules_async(
        [
            {
                "schedule_name": SCHEDULED_SCAN_NAME,
                "workflow_fn": scheduled_dependency_scan,
                "schedule": SCHEDULED_SCAN_CRON,
            }
        ]
    )
    logger.info("DBOS launched (queue=%s, schedule=%s)", WEBHOOK_QUEUE_NAME, SCHEDULED_SCAN_NAME)


async def shutdown_dbos() -> None:
    """Stop DBOS workers when the app shuts down."""
    global webhook_queue
    await asyncio.to_thread(DBOS.destroy)
    webhook_queue = None


def bind_services(
    installations: InstallationService,
    dependencies: DependencyScanService | None,
) -> None:
    """Bind workflow dependencies once at startup; None = deliberately off."""
    global _installations, _dependencies, _services_bound
    _installations = installations
    _dependencies = dependencies
    _services_bound = True
