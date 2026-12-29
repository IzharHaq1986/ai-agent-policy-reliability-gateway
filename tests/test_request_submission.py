"""Exercise the opt-in submission boundary without real database access."""

from uuid import UUID

import psycopg
import pytest
from fastapi.testclient import TestClient

from gateway import api
from gateway import request_submission_startup as startup
from gateway.api_startup import create_postgresql_app

TOKEN = "synthetic_submission_credential_1234567890"
HEADERS = {"Authorization": f"Bearer {TOKEN}"}


def payload(item=42):
    return {
        "tool": "fixture_store",
        "operation": "READ_ITEM",
        "arguments": {"item_id": item},
    }


@pytest.fixture(autouse=True)
def settings(monkeypatch):
    monkeypatch.setenv("GATEWAY_API_TOKEN", TOKEN)
    monkeypatch.setenv("GATEWAY_AUDIT_CONNINFO", "dbname=test user=audit_writer")
    monkeypatch.setenv("GATEWAY_REQUEST_CONNINFO", "dbname=test user=request_writer")
    monkeypatch.setenv("GATEWAY_REQUEST_ADAPTER_VERSION", "fixture-test-v1")
    monkeypatch.setattr(
        psycopg, "connect", lambda *a, **k: pytest.fail("Unexpected DB access")
    )
    # Any accidental downstream action must fail even when other assertions pass.
    for module_name in (
        "fixture_simulator",
        "simulator_execution",
        "simulator_evidence",
    ):
        import importlib

        module = importlib.import_module(f"gateway.{module_name}")
        if hasattr(module, "simulate_read_item"):
            monkeypatch.setattr(
                module,
                "simulate_read_item",
                lambda *a, **k: pytest.fail("Simulator invoked"),
            )


def configured(monkeypatch, *, audit_failure=False, write_failure=False, result=None):
    events, writes, order = [], [], []

    def audit(event):
        events.append(event)
        order.append("audit")
        if audit_failure:
            raise RuntimeError("private audit detail")

    def write(conninfo, **context):
        writes.append((conninfo, context))
        order.append("write")
        if write_failure:
            raise RuntimeError("private request detail")
        return result

    monkeypatch.setattr(
        startup, "create_postgresql_audit_receiver", lambda value: audit
    )
    monkeypatch.setattr(startup, "write_postgresql_protected_request", write)
    return startup.create_request_submission_app(), events, writes, order


@pytest.mark.parametrize("factory", [api.create_app, create_postgresql_app])
def test_submission_disabled_in_existing_factories(factory):
    with TestClient(factory()) as client:
        assert (
            client.post("/v1/requests", headers=HEADERS, json=payload()).status_code
            == 404
        )


@pytest.mark.parametrize("item", [1, 42, 1000])
def test_success_uses_trusted_context_and_acknowledgement_order(monkeypatch, item):
    app, events, writes, order = configured(monkeypatch)
    with TestClient(app) as client:
        response = client.post("/v1/requests", headers=HEADERS, json=payload(item))
    assert response.status_code == 201
    receipt = response.json()
    assert receipt == {
        "request_id": receipt["request_id"],
        "status": "stored",
        "execution_status": "not_executed",
    }
    assert str(UUID(receipt["request_id"], version=4)) == receipt["request_id"]
    assert order == ["audit", "write"]
    assert len(events) == len(writes) == 1
    conninfo, context = writes[0]
    assert conninfo == "dbname=test user=request_writer"
    assert context["request_id"] == receipt["request_id"]
    assert context["snapshot"].item_id == item
    assert (
        context["requester_actor_id"]
        == context["snapshot"].principal_id
        == "reliability-reader"
    )
    assert context["adapter_version"] == "fixture-test-v1"
    assert context["policy_version"] == events[0]["policy_version"] == "policy-core-v1"


@pytest.mark.parametrize(
    "change,status",
    [
        ({"request_id": "client-id"}, 422),
        ({"principal_id": "reliability-reader"}, 422),
        ({"requester_actor_id": "other"}, 422),
        ({"adapter_version": "client-v1"}, 422),
        ({"tool": "other"}, 403),
        ({"operation": "WRITE_ITEM"}, 403),
        ({"arguments": {"item_id": True}}, 422),
        ({"arguments": {"item_id": 0}}, 422),
        ({"arguments": {"item_id": 1001}}, 422),
        ({"arguments": {"item_id": 1.0}}, 422),
    ],
)
def test_rejected_submission_never_stores(monkeypatch, change, status):
    app, events, writes, order = configured(monkeypatch)
    request = payload()
    request.update(change)
    with TestClient(app) as client:
        response = client.post("/v1/requests", headers=HEADERS, json=request)
    assert response.status_code == status
    assert writes == []
    assert len(events) == 1  # Policy rejection may still require policy audit.


@pytest.mark.parametrize(
    "headers,body,status",
    [
        ({}, b"{}", 401),
        ({"Authorization": "Bearer invalid"}, b"{}", 401),
        (HEADERS, b"{}", 415),
        ({**HEADERS, "Content-Type": "application/json"}, b"{", 422),
        ({**HEADERS, "Content-Type": "application/json"}, b'{"x":1,"x":2}', 422),
        ({**HEADERS, "Content-Type": "application/json"}, b" " * 4097, 413),
    ],
)
def test_http_rejection_precedes_policy_and_storage(monkeypatch, headers, body, status):
    app, events, writes, order = configured(monkeypatch)
    with TestClient(app) as client:
        response = client.post("/v1/requests", headers=headers, content=body)
    assert response.status_code == status
    assert events == writes == order == []


@pytest.mark.parametrize("phase", ["audit", "write", "bad_ack"])
def test_uncertainty_returns_original_reference_without_retry(monkeypatch, phase):
    app, events, writes, order = configured(
        monkeypatch,
        audit_failure=phase == "audit",
        write_failure=phase == "write",
        result=True if phase == "bad_ack" else None,
    )
    with TestClient(app) as client:
        response = client.post("/v1/requests", headers=HEADERS, json=payload())
    assert response.status_code == 503
    error = response.json()["error"]
    assert error["code"] == (
        "AUDIT_UNCONFIRMED" if phase == "audit" else "REQUEST_WRITE_UNCONFIRMED"
    )
    assert UUID(error["request_id"]).version == 4
    assert "private" not in response.text and TOKEN not in response.text
    assert len(events) == 1
    assert len(writes) == (0 if phase == "audit" else 1)
    if writes:
        assert writes[0][1]["request_id"] == error["request_id"]


@pytest.mark.parametrize(
    "name",
    [
        "GATEWAY_AUDIT_CONNINFO",
        "GATEWAY_REQUEST_CONNINFO",
        "GATEWAY_REQUEST_ADAPTER_VERSION",
    ],
)
@pytest.mark.parametrize("value", [None, "", " ", "invalid private value"])
def test_invalid_configuration_fails_without_connecting(monkeypatch, name, value):
    if value is None:
        monkeypatch.delenv(name)
    else:
        monkeypatch.setenv(name, value)
    with pytest.raises(
        RuntimeError, match="^Invalid request submission configuration$"
    ):
        startup.create_request_submission_app()


def test_trusted_settings_are_captured_at_startup(monkeypatch):
    app, events, writes, order = configured(monkeypatch)
    monkeypatch.setenv("GATEWAY_REQUEST_CONNINFO", "dbname=other")
    monkeypatch.setenv("GATEWAY_REQUEST_ADAPTER_VERSION", "other-v2")
    with TestClient(app) as client:
        assert (
            client.post("/v1/requests", headers=HEADERS, json=payload()).status_code
            == 201
        )
    assert writes[0][0] == "dbname=test user=request_writer"
    assert writes[0][1]["adapter_version"] == "fixture-test-v1"


def test_submission_requires_audit_and_synchronous_writer():
    async def asynchronous(*args):
        pass

    for writer in (False, asynchronous):
        with pytest.raises(RuntimeError, match="Invalid request sink configuration"):
            api.create_app(audit_sink=lambda event: None, request_sink=writer)
    with pytest.raises(RuntimeError, match="Invalid request sink configuration"):
        api.create_app(request_sink=lambda *args: None)
