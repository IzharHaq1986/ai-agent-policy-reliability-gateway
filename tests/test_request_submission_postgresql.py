"""Independent PostgreSQL verification of the opt-in HTTP capture operation."""

import os  # Read only the isolated acceptance runner's test connections.
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient

from gateway import api
from gateway import request_submission_startup as startup

TOKEN = "synthetic_submission_database_1234567890"


@pytest.mark.parametrize(
    "outcome", ["stored", "duplicate", "close_error", "invalid", "deny"]
)
def test_http_capture_preserves_exact_database_state(monkeypatch, outcome):
    names = (
        "GATEWAY_TEST_WRITER_DSN",
        "GATEWAY_TEST_READER_DSN",
        "GATEWAY_TEST_APPROVAL_REQUEST_WRITER_DSN",
        "GATEWAY_TEST_APPROVAL_REQUEST_READER_DSN",
    )
    settings = [os.environ.get(name) for name in names]
    if all(value is None for value in settings):
        pytest.skip("Isolated authenticated PostgreSQL connections required")
    assert all(settings), "All isolated PostgreSQL connections are required"
    audit_writer, audit_reader, request_writer, request_reader = settings
    monkeypatch.setenv("GATEWAY_API_TOKEN", TOKEN)
    monkeypatch.setenv("GATEWAY_AUDIT_CONNINFO", audit_writer)
    monkeypatch.setenv("GATEWAY_REQUEST_CONNINFO", request_writer)
    monkeypatch.setenv("GATEWAY_REQUEST_ADAPTER_VERSION", "fixture-integration-v1")
    request_id = str(uuid4())
    event_ids = [str(uuid4()), str(uuid4())]
    identifiers = iter([request_id, event_ids[0], request_id, event_ids[1]])
    monkeypatch.setattr(api, "uuid4", lambda: next(identifiers))
    calls = []
    original_connect = psycopg.connect

    class CloseFailure:
        def __init__(self, connection):
            self.connection = connection

        def __getattr__(self, name):
            return getattr(self.connection, name)

        @property
        def isolation_level(self):
            return self.connection.isolation_level

        @isolation_level.setter
        def isolation_level(self, value):
            self.connection.isolation_level = value

        def close(self):
            self.connection.close()  # Close the real committed connection first.
            assert self.connection.closed
            raise RuntimeError("injected private close acknowledgement failure")

    def connect(conninfo, **kwargs):
        connection = original_connect(conninfo, **kwargs)
        if conninfo == request_writer:
            calls.append(connection)
            if outcome == "close_error":
                return CloseFailure(connection)
        return connection

    monkeypatch.setattr(psycopg, "connect", connect)
    from gateway import fixture_simulator

    monkeypatch.setattr(
        fixture_simulator,
        "simulate_read_item",
        lambda *args: pytest.fail("Request submission must never execute"),
    )
    request = {
        "tool": "fixture_store",
        "operation": "READ_ITEM",
        "arguments": {"item_id": 42},
    }
    if outcome == "invalid":
        request["arguments"] = {"item_id": True}
    elif outcome == "deny":
        request["operation"] = "WRITE_ITEM"
    with TestClient(startup.create_request_submission_app()) as client:
        response = client.post(
            "/v1/requests",
            json=request,
            headers={"Authorization": f"Bearer {TOKEN}"},
        )
        if outcome == "duplicate":
            assert response.status_code == 201
            response = client.post(
                "/v1/requests",
                json=request,
                headers={"Authorization": f"Bearer {TOKEN}"},
            )
    assert (
        response.status_code
        == {
            "stored": 201,
            "duplicate": 503,
            "close_error": 503,
            "invalid": 422,
            "deny": 403,
        }[outcome]
    )
    if outcome in ("duplicate", "close_error"):
        assert response.json() == {
            "error": {
                "code": "REQUEST_WRITE_UNCONFIRMED",
                "request_id": request_id,
            }
        }
    assert "private" not in response.text
    expected_calls = (
        0 if outcome in ("invalid", "deny") else 2 if outcome == "duplicate" else 1
    )
    assert len(calls) == expected_calls and all(c.closed for c in calls)

    def inspect():
        with original_connect(request_reader, connect_timeout=5) as connection:
            rows = connection.execute(
                "SELECT request_id, request_schema_version, requester_actor_id, "
                "principal_id, tool, operation, item_id, "
                "policy_version, adapter_version "
                "FROM gateway_approval.requests WHERE request_id = %s",
                (request_id,),
            ).fetchall()
            for table in (
                "approvals",
                "lifecycle_events",
                "policy_event_request_links",
            ):
                assert connection.execute(
                    f"SELECT count(*) FROM gateway_approval.{table} "
                    "WHERE request_id = %s",
                    (request_id,),
                ).fetchone() == (0,)  # No pending approval or execution association.
        with original_connect(audit_reader, connect_timeout=5) as connection:
            for event_id in event_ids:
                for table in ("request_bindings", "execution_events"):
                    assert connection.execute(
                        f"SELECT count(*) FROM gateway_audit.{table} "
                        "WHERE policy_event_id = %s",
                        (event_id,),
                    ).fetchone() == (0,)
            audits = connection.execute(
                "SELECT decision, principal_id FROM gateway_audit.policy_decisions "
                "WHERE event_id = %s",
                (event_ids[0],),
            ).fetchall()
        assert audits == [
            (
                "DENY" if outcome in ("invalid", "deny") else "ALLOW",
                "reliability-reader",
            )
        ]
        return rows

    expected = (
        []
        if outcome in ("invalid", "deny")
        else [
            (
                request_id,
                1,
                "reliability-reader",
                "reliability-reader",
                "fixture_store",
                "READ_ITEM",
                42,
                "policy-core-v1",
                "fixture-integration-v1",
            )
        ]
    )
    assert inspect() == expected
    assert inspect() == expected  # Reconciliation adds no writes or retries.
    assert len(calls) == expected_calls
