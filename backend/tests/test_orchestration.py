"""Event dispatch: inline path and DBOS enqueue wiring (no Postgres in unit tests)."""

from everpilot.db.installations import InMemoryInstallationStore
from everpilot.github.installations import InstallationService
from everpilot.orchestration import InlineEventDispatcher, dbos_engine


async def test_inline_dispatcher_routes_installation_events() -> None:
    store = InMemoryInstallationStore()
    dispatcher = InlineEventDispatcher(InstallationService(store))
    await dispatcher.dispatch(
        "installation",
        {
            "action": "created",
            "installation": {"id": 5555, "account": {"id": 777, "login": "silvexis"}},
            "repositories": [{"id": 101, "full_name": "silvexis/alpha"}],
        },
    )
    assert await store.get_installation(5555) is not None


async def test_inline_dispatcher_ignores_unknown_events() -> None:
    store = InMemoryInstallationStore()
    dispatcher = InlineEventDispatcher(InstallationService(store))
    await dispatcher.dispatch("watch", {"action": "started"})
    assert store._installations == {}


def test_dbos_queue_configuration() -> None:
    assert dbos_engine.WEBHOOK_QUEUE_NAME == "github-webhook-events"
    assert dbos_engine.WEBHOOK_QUEUE_GLOBAL_CONCURRENCY == 10
    assert dbos_engine.SCHEDULED_SCAN_CRON == "23 6 * * *"


def test_dbos_app_name_is_valid() -> None:
    assert dbos_engine.dbos_app_name("Everpilot") == "everpilot"
    assert dbos_engine.dbos_app_name("Ever Pilot (alfa)") == "ever-pilot-alfa"


async def test_launch_dbos_registers_queue_and_schedule(monkeypatch) -> None:
    calls: list[tuple] = []
    sentinel_queue = object()

    def fake_launch() -> None:
        calls.append(("launch",))

    async def fake_register(name, **kwargs):
        calls.append(("register_queue", name, kwargs))
        return sentinel_queue

    async def fake_apply(schedules):
        calls.append(("apply_schedules", schedules))

    monkeypatch.setattr(dbos_engine.DBOS, "launch", fake_launch)
    monkeypatch.setattr(dbos_engine.DBOS, "register_queue_async", fake_register)
    monkeypatch.setattr(dbos_engine.DBOS, "apply_schedules_async", fake_apply)
    monkeypatch.setattr(dbos_engine, "webhook_queue", None)

    await dbos_engine.launch_dbos()

    assert calls[0] == ("launch",)
    assert calls[1] == ("register_queue", "github-webhook-events", {"global_concurrency": 10})
    (schedule,) = calls[2][1]
    assert schedule["schedule_name"] == "scheduled-dependency-scan"
    assert schedule["schedule"] == "23 6 * * *"
    assert schedule["workflow_fn"] is dbos_engine.scheduled_dependency_scan
    assert dbos_engine.webhook_queue is sentinel_queue


async def test_dispatch_before_launch_raises(monkeypatch) -> None:
    import pytest

    monkeypatch.setattr(dbos_engine, "webhook_queue", None)
    with pytest.raises(RuntimeError, match="not launched"):
        await dbos_engine.DBOSEventDispatcher().dispatch("push", {})


async def test_dbos_dispatcher_enqueues_durable_workflow(monkeypatch) -> None:
    enqueued: list[tuple] = []

    class StubQueue:
        async def enqueue_async(self, fn, *args):
            enqueued.append((fn, args))

    monkeypatch.setattr(dbos_engine, "webhook_queue", StubQueue())
    dispatcher = dbos_engine.DBOSEventDispatcher()
    await dispatcher.dispatch("push", {"ref": "refs/heads/main"})

    assert len(enqueued) == 1
    fn, args = enqueued[0]
    assert fn is dbos_engine.process_github_event
    assert args == ("push", {"ref": "refs/heads/main"})


async def test_run_github_event_raises_until_services_bound(monkeypatch) -> None:
    """Recovery replaying a workflow before startup binding must retry, not no-op."""
    import pytest

    monkeypatch.setattr(dbos_engine, "_services_bound", False)
    with pytest.raises(RuntimeError, match="not bound"):
        await dbos_engine.run_github_event("push", {})


async def test_run_scheduled_scan_skips_when_dependencies_off(monkeypatch) -> None:
    monkeypatch.setattr(dbos_engine, "_services_bound", True)
    monkeypatch.setattr(dbos_engine, "_dependencies", None)
    assert await dbos_engine.run_scheduled_scan() == 0


async def test_run_scheduled_scan_delegates_to_service(monkeypatch) -> None:
    class StubScanService:
        async def scan_all(self) -> int:
            return 7

    monkeypatch.setattr(dbos_engine, "_services_bound", True)
    monkeypatch.setattr(dbos_engine, "_dependencies", StubScanService())
    assert await dbos_engine.run_scheduled_scan() == 7


async def test_bind_services(monkeypatch) -> None:
    monkeypatch.setattr(dbos_engine, "_services_bound", False)
    service = InstallationService(InMemoryInstallationStore())
    dbos_engine.bind_services(service, None)
    assert dbos_engine._installations is service
    assert dbos_engine._dependencies is None
    assert dbos_engine._services_bound is True
    monkeypatch.setattr(dbos_engine, "_installations", None)
    monkeypatch.setattr(dbos_engine, "_services_bound", False)
