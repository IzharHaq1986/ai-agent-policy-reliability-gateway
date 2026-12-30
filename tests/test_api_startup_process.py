"""Real local HTTP checks for the PostgreSQL-audited Uvicorn factory."""

import json  # Encode requests and decode HTTP responses.
import os  # Supply a controlled child-process environment.
import secrets  # Generate independent synthetic API credentials.
import socket  # Reserve a loopback address without a port-selection race.
import subprocess  # Start and reap only the test-owned server.
import sys  # Use the same installed Python interpreter as pytest.
import tempfile  # Keep server output private and temporary.
import time  # Bound startup polling using a monotonic clock.
from contextlib import contextmanager  # Guarantee server cleanup after each case.
from http.client import HTTPConnection  # Send real HTTP without proxy configuration.
from pathlib import Path  # Locate the repository source directory.
from uuid import UUID  # Check the server-generated request reference.

import psycopg  # Inspect the explicitly configured isolated database.
import pytest  # Supply fixtures, cases, and bounded test failures.
from psycopg.rows import dict_row  # Read audit records by column name.

from gateway.audit import validate_audit_event  # Check saved event contents.

ROOT = (
    Path(__file__).resolve().parents[1]
)  # Resolve the repository independently of cwd.


@pytest.fixture
def database():  # Require explicit isolated database credentials.
    writer = os.environ.get("GATEWAY_TEST_WRITER_DSN")  # Read test-only writer setup.
    reader = os.environ.get("GATEWAY_TEST_READER_DSN")  # Read test-only reader setup.
    if not writer or not reader:  # Avoid using an implicit operational database.
        pytest.skip("Explicit isolated PostgreSQL test connections required")
    for conninfo, role in (
        (writer, "gateway_audit_writer"),  # Verify the intended writer identity.
        (reader, "gateway_audit_reader"),  # Verify the intended reader identity.
    ):
        with psycopg.connect(conninfo, connect_timeout=5) as connection:
            identity = connection.execute(
                "SELECT current_database(), current_user"
            ).fetchone()  # Inspect actual database identity before test activity.
            assert identity == ("gateway_audit_test", role)  # Reject other targets.
    return writer, reader  # Expose only verified isolated-test connections.


def stored_events(reader):  # Capture evidence in the dedicated serial test database.
    with psycopg.connect(
        reader, connect_timeout=5, row_factory=dict_row
    ) as connection:  # Inspect through a separate least-privilege connection.
        connection.execute("SET LOCAL statement_timeout = '5s'")  # Bound inspection.
        rows = connection.execute(
            """
            SELECT schema_version, event_type, event_id, occurred_at,
                   principal_id, decision, reason_code, policy_version,
                   execution_status
            FROM gateway_audit.policy_decisions
            """
        ).fetchall()  # Read all event identities to detect unexpected additions.
    return {row["event_id"]: row for row in rows}  # Preserve contents for comparison.


def request(
    port, token=None, payload=None, timeout=5, *, path="/v1/policy/evaluate"
):  # Make one bounded call to a test-selected local route.
    connection = HTTPConnection("127.0.0.1", port, timeout=timeout)  # Avoid proxies.
    headers = {"Content-Type": "application/json"}  # Use the existing JSON interface.
    if token is not None:  # Permit unauthenticated readiness and rejection checks.
        headers["Authorization"] = f"Bearer {token}"  # Authenticate selected requests.
    try:  # Close the connection on success and failure.
        connection.request(
            "POST",
            path,  # Preserve the default policy route.
            body=json.dumps(payload if payload is not None else {}),
            headers=headers,
        )  # Send a real request to the existing route.
        response = connection.getresponse()  # Wait within the socket timeout.
        body = response.read(
            4097
        )  # Bound captured bytes even if the response regresses.
        assert (
            len(body) <= 4096
        )  # Reject an oversized response rather than truncating it.
        return response.status, json.loads(body)  # Return only the HTTP result.
    finally:  # Release the HTTP socket even if decoding or delivery fails.
        connection.close()


@contextmanager
def running_server(
    conninfo, *, request_conninfo=None, adapter_version=None
):  # Own a server, with submission enabled only by explicit test configuration.
    token = secrets.token_urlsafe(32)  # Create an independent synthetic credential.
    environment = {
        "PATH": os.environ.get("PATH", os.defpath),  # Allow installed runtime helpers.
        "PYTHONDONTWRITEBYTECODE": "1",  # Avoid generated repository artifacts.
        "GATEWAY_API_TOKEN": token,  # Keep the credential out of process arguments.
        "GATEWAY_AUDIT_CONNINFO": conninfo,  # Supply verified test database settings.
    }  # Exclude inherited gateway, Python, proxy, and libpq configuration.
    factory = "gateway.api_startup:create_postgresql_app"  # Preserve existing callers.
    if request_conninfo is not None:  # Select only the separately approved factory.
        assert isinstance(adapter_version, str)  # Require an explicit test version.
        environment["GATEWAY_REQUEST_CONNINFO"] = request_conninfo
        environment["GATEWAY_REQUEST_ADAPTER_VERSION"] = adapter_version
        factory = "gateway.request_submission_startup:create_request_submission_app"
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))  # Reserve an operating-system-selected port.
        listener.listen(128)  # Prepare the reserved socket for the child server.
        port = listener.getsockname()[1]  # Discover the reserved local port.
        with tempfile.TemporaryFile() as output:  # Keep server logs private.
            process = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "uvicorn",  # Run the installed real server.
                    factory,  # Load the actual selected factory.
                    "--factory",
                    "--app-dir",
                    str(ROOT / "src"),  # Match startup wiring.
                    "--fd",
                    str(listener.fileno()),  # Reuse the reserved socket.
                ],
                cwd=ROOT,  # Resolve the application from the intended checkout.
                env=environment,  # Use only the controlled test configuration.
                pass_fds=(listener.fileno(),),  # Share only the reserved socket.
                stdin=subprocess.DEVNULL,  # Prevent interactive input.
                stdout=output,
                stderr=output,  # Never publish raw server error details.
            )
            try:  # Clean up even when readiness or assertions fail.
                deadline = time.monotonic() + 15  # Bound startup observation.
                while True:  # Poll without an authenticated policy evaluation.
                    if process.poll() is not None:  # Detect early startup failure.
                        pytest.fail("Audited API server exited before readiness")
                    remaining = deadline - time.monotonic()  # Track remaining budget.
                    if remaining <= 0:  # Do not wait indefinitely.
                        pytest.fail("Audited API server readiness timed out")
                    try:  # Retry only the unauthenticated readiness probe.
                        status, body = request(port, timeout=min(0.5, remaining))
                    except (OSError, ValueError):  # Allow brief startup unavailability.
                        time.sleep(min(0.05, max(0, deadline - time.monotonic())))
                    else:  # Require the expected live authentication boundary.
                        assert (
                            status == 401
                        )  # Readiness must not bypass authentication.
                        assert body == {"error": {"code": "UNAUTHENTICATED"}}
                        break  # The application is serving actual HTTP requests.
                yield port, token  # Let the test exercise the running application.
            finally:  # Reap only the server process created above.
                if process.poll() is None:  # Request shutdown if it is still running.
                    process.terminate()
                try:  # Allow bounded graceful shutdown.
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:  # Escalate only for this child.
                    process.kill()
                    process.wait(timeout=5)  # Ensure the child is reaped.


def payload():  # Build a fresh supported synthetic policy request.
    return {
        "tool": "fixture_store",  # Use the existing bounded tool name.
        "operation": "READ_ITEM",  # Request the supported read operation.
        "arguments": {"item_id": 42},  # Select a valid synthetic item.
    }


@pytest.mark.parametrize(
    ("change", "status", "decision", "reason"),
    [
        ({}, 200, "ALLOW", "POLICY_ALLOW"),  # Exercise normal permission.
        ({"tool": "other_tool"}, 200, "DENY", "UNKNOWN_TOOL"),  # Exercise denial.
        ({"arguments": {"item_id": 0}}, 422, "DENY", "INVALID_REQUEST"),
    ],
)
def test_real_server_commits_decision(database, change, status, decision, reason):
    writer, reader = database  # Require the verified isolated database.
    before = stored_events(reader)  # Capture evidence before server startup.
    with running_server(writer) as (port, token):  # Start the actual audited factory.
        supplied = payload()  # Begin with supported input.
        supplied.update(change)  # Select the policy case.
        actual_status, body = request(port, token, supplied)  # Send exactly once.
        after = stored_events(reader)  # Inspect committed evidence independently.

    assert actual_status == status  # Preserve the public HTTP status.
    assert all(after.get(key) == value for key, value in before.items())
    added = set(after) - set(
        before
    )  # Identify new evidence without timestamp guessing.
    assert len(added) == 1  # Fail on missing or unexpected extra records.
    audit = after[added.pop()]  # Inspect the sole new record in this serial test.
    assert validate_audit_event(audit) == audit  # Require the existing event contract.
    assert audit["principal_id"] == "reliability-reader"  # Preserve trusted identity.
    assert audit["decision"] == decision  # Match the request's expected decision.
    assert audit["reason_code"] == reason  # Match the expected explanation.
    assert audit["execution_status"] == "not_executed"  # Keep HTTP non-executing.
    result = {
        key: audit[key]  # Compare the HTTP decision with independently saved evidence.
        for key in ("decision", "reason_code", "policy_version", "execution_status")
    }
    assert body == (
        result if status == 200 else {"error": {"code": "INVALID_REQUEST"}}
    )  # Preserve invalid-input response semantics too.
    assert token not in json.dumps(audit)  # Keep credentials out of audit content.


def test_real_server_rejects_missing_authentication(database):
    writer, reader = database  # Use the intended audited startup configuration.
    before = stored_events(reader)  # Include startup probes in the no-record check.
    with running_server(writer) as (port, _):  # Start without changing authentication.
        status, body = request(port, payload=payload())  # Omit credentials.
        after = stored_events(reader)  # Inspect through an independent connection.
    assert status == 401  # Require authentication before evaluation.
    assert body == {"error": {"code": "UNAUTHENTICATED"}}  # Preserve safe errors.
    assert after == before  # Neither readiness nor rejected requests create events.


@pytest.mark.parametrize(
    "change", [{}, {"tool": "other_tool"}, {"arguments": {"item_id": 0}}]
)
def test_real_server_requires_database_write_permission(database, change):
    _, reader = database  # Use credentials that can inspect but cannot insert.
    before = stored_events(reader)  # Record the database baseline.
    with running_server(reader) as (port, token):  # Creation does not check permission.
        supplied = payload()  # Build the existing request format.
        supplied.update(change)  # Exercise allowed, denied, and invalid cases.
        status, body = request(port, token, supplied)  # Evaluate with real persistence.
        after = stored_events(reader)  # Check whether any record was saved.
    assert status == 500  # Never return the normal response after audit failure.
    assert body == {"error": {"code": "INTERNAL_ERROR"}}  # Expose no database details.
    assert after == before  # Permission rejection must not create an audit row.


@pytest.mark.parametrize(
    "change",
    [
        {},  # Exercise a request that would normally receive ALLOW.
        {"tool": "other_tool"},  # Exercise an unknown-tool denial.
        {"arguments": {"item_id": 0}},  # Exercise policy-invalid input.
    ],
)
def test_real_server_requires_audit_connection(change):
    # Reserve a private local endpoint without accepting TCP connections.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as unavailable:
        unavailable.bind(("127.0.0.1", 0))  # Keep the port reserved throughout.
        database_port = unavailable.getsockname()[1]  # Use the assigned port.
        conninfo = (
            "host=127.0.0.1 hostaddr=127.0.0.1 "
            f"port={database_port} "
            "dbname=synthetic_unavailable_audit user=synthetic_audit_writer "
            "sslmode=disable"
        )  # Use explicit local settings without credentials or service files.

        # Reuse real startup and its unauthenticated HTTP readiness check.
        with running_server(conninfo) as (port, token):
            supplied = payload()  # Begin with an independent supported request.
            supplied.update(change)  # Select the policy case under test.
            status, body = request(
                port, token, supplied, timeout=10
            )  # Send once; bound the HTTP wait beyond the connection timeout.

        # The server is stopped before releasing the reserved failure endpoint.
        assert status == 500  # Withhold every normal policy response.
        assert body == {"error": {"code": "INTERNAL_ERROR"}}  # Hide details.
        encoded = json.dumps(body)  # Inspect only the public response content.
        assert token not in encoded  # Protect the synthetic API credential.
        assert conninfo not in encoded  # Do not expose connection configuration.
        assert "synthetic_unavailable_audit" not in encoded  # Hide database names.
        assert "synthetic_audit_writer" not in encoded  # Hide configured role names.


# These checks cover the separately selected submission factory over a real socket.
def test_real_submission_server_rejects_unauthenticated_without_database():
    conninfo = (
        "host=127.0.0.1 hostaddr=127.0.0.1 port=1 "
        "dbname=synthetic_unavailable user=synthetic_writer sslmode=disable"
    )  # Valid syntax; authentication rejection must not require a database.
    with running_server(
        conninfo, request_conninfo=conninfo, adapter_version="fixture-http-smoke-v1"
    ) as (port, _):
        status, body = request(port, payload=payload(), path="/v1/requests")
    assert status == 401  # A real server must authenticate before storage access.
    assert body == {"error": {"code": "UNAUTHENTICATED"}}


def test_real_submission_server_commits_exact_request(database):
    audit_writer, audit_reader = database  # Reuse verified isolated audit identities.
    request_writer = os.environ.get("GATEWAY_TEST_APPROVAL_REQUEST_WRITER_DSN")
    request_reader = os.environ.get("GATEWAY_TEST_APPROVAL_REQUEST_READER_DSN")
    assert request_writer and request_reader, "Isolated request connections required"
    for conninfo, role in (
        (request_writer, "gateway_approval_request_writer"),
        (request_reader, "gateway_approval_request_reader"),
    ):
        with psycopg.connect(conninfo, connect_timeout=5) as connection:
            assert connection.execute(
                "SELECT current_database(), current_user"
            ).fetchone() == ("gateway_audit_test", role)

    def saved_requests():  # Inspect through an independent protected reader connection.
        with psycopg.connect(request_reader, connect_timeout=5) as connection:
            connection.execute("SET LOCAL statement_timeout = '5s'")
            rows = connection.execute(
                "SELECT request_id, request_schema_version, requester_actor_id, "
                "principal_id, tool, operation, item_id, "
                "policy_version, adapter_version "
                "FROM gateway_approval.requests ORDER BY request_id"
            ).fetchall()
        return {row[0]: row for row in rows}

    def lifecycle_and_execution():  # Preserve complete existing rows, not just counts.
        records = {}
        for conninfo, schema, tables in (
            (
                request_reader,
                "gateway_approval",
                (
                    ("approvals", "approval_id"),
                    ("lifecycle_events", "event_id"),
                    ("policy_event_request_links", "policy_event_id"),
                ),
            ),
            (
                audit_reader,
                "gateway_audit",
                (
                    ("request_bindings", "policy_event_id"),
                    ("execution_events", "event_id"),
                ),
            ),
        ):
            with psycopg.connect(conninfo, connect_timeout=5) as connection:
                connection.execute("SET LOCAL statement_timeout = '5s'")
                for (
                    table,
                    key,
                ) in tables:  # All SQL identifiers are fixed test constants.
                    records[(schema, table)] = connection.execute(
                        f"SELECT * FROM {schema}.{table} ORDER BY {key}"
                    ).fetchall()
        return records

    before_requests = saved_requests()
    before_events = stored_events(audit_reader)
    before_other = lifecycle_and_execution()
    with running_server(
        audit_writer,
        request_conninfo=request_writer,
        adapter_version="fixture-http-smoke-v1",
    ) as (port, token):
        status, body = request(port, payload=payload(), path="/v1/requests")
        assert status == 401 and body == {"error": {"code": "UNAUTHENTICATED"}}
        assert (
            saved_requests() == before_requests
        )  # Include readiness probes in this check.
        assert stored_events(audit_reader) == before_events
        assert lifecycle_and_execution() == before_other

        status, receipt = request(port, token, payload(), path="/v1/requests")
        assert status == 201  # Send the authenticated submission once; never retry it.
        assert set(receipt) == {"request_id", "status", "execution_status"}
        request_id = receipt["request_id"]
        assert type(request_id) is str
        identifier = UUID(request_id)
        assert identifier.version == 4 and str(identifier) == request_id
        assert receipt["status"] == "stored"
        assert receipt["execution_status"] == "not_executed"

        after_requests = saved_requests()
        assert after_requests == {
            **before_requests,
            request_id: (
                request_id,
                1,
                "reliability-reader",
                "reliability-reader",
                "fixture_store",
                "READ_ITEM",
                42,
                "policy-core-v1",
                "fixture-http-smoke-v1",
            ),
        }  # Require exactly one matching insertion with previous records unchanged.
        assert request_id not in before_requests
        after_events = stored_events(audit_reader)
        assert all(
            after_events.get(key) == value for key, value in before_events.items()
        )
        added = set(after_events) - set(before_events)
        assert len(added) == 1
        event = after_events[added.pop()]
        assert validate_audit_event(event) == event
        assert event["principal_id"] == "reliability-reader"
        assert event["decision"] == "ALLOW" and event["reason_code"] == "POLICY_ALLOW"
        assert event["policy_version"] == "policy-core-v1"
        assert event["execution_status"] == "not_executed"
        assert token not in json.dumps(event)
        assert lifecycle_and_execution() == before_other

    # The context has stopped and reaped the owned server before reconciliation.
    assert saved_requests() == after_requests
    assert stored_events(audit_reader) == after_events
    assert lifecycle_and_execution() == before_other
