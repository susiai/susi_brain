"""Owned resources are bounded by lifecycle and readiness checks."""

import asyncio
from contextlib import asynccontextmanager

import pytest
from fastapi.testclient import TestClient
from src.main import PREFIX, create_compute_app
from src.config import ComputeSettings
from src.shared.http.runtime import ApplicationRuntime, ManagedResource


def test_resources_acquire_and_release_in_reverse_order():
    events = []

    def resource(name):
        @asynccontextmanager
        async def acquire():
            events.append("start-" + name)
            try:
                yield name
            finally:
                events.append("stop-" + name)
        return ManagedResource(name, acquire)

    app = create_compute_app(resources=[resource("first"), resource("second")])
    assert events == []
    with TestClient(app) as client:
        assert events == ["start-first", "start-second"]
        assert app.state.runtime.values == {"first": "first", "second": "second"}
        assert client.get(PREFIX + "/health/ready").status_code == 200
    assert events == ["start-first", "start-second", "stop-second", "stop-first"]


@pytest.mark.parametrize("mode", ["false", "exception", "timeout"])
@pytest.mark.parametrize("required", [True, False])
def test_dependency_failures_are_safe_and_optional_resources_do_not_block(mode, required):
    @asynccontextmanager
    async def acquire():
        yield object()

    async def check(value):
        if mode == "exception":
            raise RuntimeError("private-dependency-details")
        if mode == "timeout":
            await asyncio.sleep(1)
        return False

    resource = ManagedResource("dependency", acquire, check, required=required)
    app = create_compute_app(ComputeSettings(readiness_timeout_seconds=0.01), resources=[resource])
    with TestClient(app) as client:
        response = client.get(PREFIX + "/health/ready")
        assert response.status_code == (503 if required else 200)
        assert "private-dependency-details" not in response.text
        status = client.get(PREFIX + "/status").json()
        assert status["dependencies"] == [{"name": "dependency", "required": required, "ready": False}]
        assert status["ready"] is not required


def test_partial_startup_failure_cleans_up_acquired_resources():
    events = []

    @asynccontextmanager
    async def first():
        events.append("started")
        try:
            yield object()
        finally:
            events.append("closed")

    @asynccontextmanager
    async def broken():
        raise ValueError("private-startup-error")
        yield

    app = create_compute_app(resources=[ManagedResource("first", first), ManagedResource("broken", broken)])
    with pytest.raises(RuntimeError, match="An application resource could not initialize"):
        with TestClient(app):
            pass
    assert events == ["started", "closed"]
    assert app.state.runtime.values == {}
    assert app.state.runtime.active is False


def test_duplicate_resources_and_overlapping_lifespans_are_rejected():
    @asynccontextmanager
    async def acquire():
        yield object()

    resource = ManagedResource("resource", acquire)
    with pytest.raises(ValueError, match="unique"):
        ApplicationRuntime([resource, resource], 1)

    async def run():
        runtime = ApplicationRuntime([resource], 1)
        async with runtime.lifespan(None):
            with pytest.raises(RuntimeError, match="already active"):
                async with runtime.lifespan(None):
                    pass
        assert not runtime.active
    asyncio.run(run())
