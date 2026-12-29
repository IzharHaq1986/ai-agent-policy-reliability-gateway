"""Prove approval consumption behavior in disposable PostgreSQL."""

import os
from concurrent.futures import ThreadPoolExecutor
from time import monotonic, sleep
from uuid import UUID

import psycopg
import pytest
from psycopg.errors import CheckViolation
from psycopg.rows import dict_row  # Compare saved audit rows with the checked events.

from gateway import fixture_simulator  # Exercise only the fixed synthetic simulator.
from gateway import (
    postgresql_binding_receiver as binding_module,
)  # Observe the existing pair receiver, not a new persistence implementation.
from gateway import (
    postgresql_execution_receiver as start_module,
)  # Reuse start delivery.
from gateway.audit import (
    build_audit_event,
)  # Build the existing non-executing decision.
from gateway.execution_audit import build_execution_event  # Build start intent only.
from gateway.policy import evaluate_request  # Obtain the real fixed policy decision.
from gateway.postgresql_binding_receiver import (  # Persist the real prerequisite pair.
    create_postgresql_binding_receiver,  # Keep policy and binding in one transaction.
)
from gateway.request_binding import (  # Reuse the existing format rejection boundary.
    RequestBindingValidationError,  # Distinguish unsupported format from read failure.
    build_request_binding,  # Keep the fixed item bound.
    validate_request_binding,  # Validate delivered records before comparing items.
)
from gateway.request_snapshot import (  # Reuse capture and its specific rejection.
    RequestSnapshotValidationError,  # Distinguish malformed input from lookup failure.
    capture_request_snapshot,  # Capture context once without normalizing input.
)

CONTENTION_APPROVAL = UUID("11111111-1111-4111-8111-111111111111")
ROLLBACK_APPROVAL = UUID("22222222-2222-4222-8222-222222222222")
FIRST_EXECUTION = UUID("33333333-3333-4333-8333-333333333333")
SECOND_EXECUTION = UUID("44444444-4444-4444-8444-444444444444")
ROLLBACK_EXECUTION = UUID("55555555-5555-4555-8555-555555555555")
REVOCATION_FIRST_APPROVAL = UUID("66666666-6666-4666-8666-666666666666")
CONSUMPTION_FIRST_APPROVAL = UUID("77777777-7777-4777-8777-777777777777")
BLOCKED_EXECUTION = UUID("88888888-8888-4888-8888-888888888888")
CONSUMPTION_FIRST_EXECUTION = UUID("99999999-9999-4999-8999-999999999999")
LOST_ACK_APPROVAL = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
LOST_ACK_EXECUTION = UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")
LATER_CLAIM_EXECUTION = UUID("cccccccc-cccc-4ccc-8ccc-cccccccccccc")
ACTIVE_SCOPE_APPROVAL = UUID("dddddddd-dddd-4ddd-8ddd-dddddddddddd")
REVOKED_SCOPE_APPROVAL = UUID("eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee")
ACTIVE_SCOPE_EXECUTION = UUID("ffffffff-ffff-4fff-8fff-ffffffffffff")
REVOKED_SCOPE_EXECUTION = UUID("01234567-89ab-4cde-8f01-23456789abcd")


@pytest.fixture
def proof_database():
    """Require both dedicated roles on the isolated test database."""
    writer = os.environ.get("GATEWAY_TEST_APPROVAL_PROOF_WRITER_DSN")
    reader = os.environ.get("GATEWAY_TEST_APPROVAL_PROOF_READER_DSN")
    if writer is None and reader is None:
        pytest.skip("Isolated approval proof connections required")
    assert writer and reader, "Both approval proof connections are required"

    for dsn, role in (
        (writer, "gateway_approval_proof_writer"),
        (reader, "gateway_approval_proof_reader"),
    ):
        with proof_connection(dsn) as connection:
            assert connection.execute(
                "SELECT current_database(), current_user"
            ).fetchone() == ("gateway_audit_test", role)
    return writer, reader


def proof_connection(dsn, *, autocommit=False):
    """Bound database work and make the isolation level explicit."""
    return psycopg.connect(
        dsn,
        connect_timeout=5,
        autocommit=autocommit,
        options="-c default_transaction_isolation=read\\ committed "
        "-c lock_timeout=8s -c statement_timeout=10s "
        "-c idle_in_transaction_session_timeout=15s",
    )


@pytest.fixture  # Keep each scenario's invocation evidence independent.
def simulator_calls(monkeypatch):  # Observe calls without replacing fixture behavior.
    """Count actual fixed-simulator entries, not claims of successful dispatch."""
    calls = []  # A fresh list prevents other proof cases from supplying evidence.
    original = fixture_simulator.simulate_read_item  # Preserve the real fixture code.

    def recorded(item_id):  # Intercept only this test's fixed simulator boundary.
        calls.append(item_id)  # Record entry even if the simulator later fails.
        return original(item_id)  # Still execute the existing deterministic fixture.

    monkeypatch.setattr(  # Restore the simulator automatically after this scenario.
        fixture_simulator,  # Observe the existing module, not a dispatch registry.
        "simulate_read_item",  # Replace only the fixed fixture entry for this test.
        recorded,  # Keep the real implementation behind the observation wrapper.
    )
    return calls  # Assertions inspect entries independently of returned payloads.


def claim(connection, approval_id, execution_id):
    """Update only an approval that is still available for use."""
    cursor = connection.execute(
        "UPDATE approval_consumption_proof.approvals "
        "SET state = 'consumed', execution_id = %s "
        "WHERE approval_id = %s AND state = 'approved'",
        (execution_id, approval_id),
    )
    return cursor.rowcount


def write_event(connection, approval_id, execution_id, event_type="consumed"):
    """Write the audit event on the same connection as the claim."""
    connection.execute(
        "INSERT INTO approval_consumption_proof.consumption_events "
        "(approval_id, execution_id, event_type) VALUES (%s, %s, %s)",
        (approval_id, execution_id, event_type),
    )


def observed(reader, approval_id):
    """Read committed state and its audit event together as the proof reader."""
    with proof_connection(reader) as connection:
        return connection.execute(
            "SELECT a.state, a.execution_id, e.execution_id, e.event_type "
            "FROM approval_consumption_proof.approvals AS a "
            "LEFT JOIN approval_consumption_proof.consumption_events AS e "
            "ON e.approval_id = a.approval_id WHERE a.approval_id = %s",
            (approval_id,),
        ).fetchall()


def competing_claim(connection, approval_id, execution_id):
    """Commit only if this contender actually claimed the record."""
    changed = claim(connection, approval_id, execution_id)
    if changed == 1:
        write_event(connection, approval_id, execution_id)
        connection.commit()
    else:
        connection.rollback()
    return changed


def simulate_confirmed_fixture(reader, approval_id, execution_id):
    """Check committed proof rows before one test-only fixed fixture invocation."""
    assert observed(reader, approval_id) == [  # Read through the separate proof role.
        ("consumed", execution_id, execution_id, "consumed")  # Require both references.
    ]
    result = fixture_simulator.simulate_read_item(1)  # Use only the fixed sample item.
    assert result == {
        "item_id": 1,  # Match the fixed input rather than another synthetic item.
        "label": "Synthetic item 1",  # Require the existing deterministic payload.
    }  # Check the real answer.


@pytest.mark.parametrize(  # Isolate the three faults with separate seeded approvals.
    "mode,approval_id,execution_id",  # Keep each fault and its references together.
    [  # These approval IDs match only the new disposable fixture rows.
        (  # Hide the reported pair without changing the actual committed records.
            "missing",  # Exercise the existing gate with no reported rows.
            UUID("10000000-0000-4000-8000-000000000001"),  # Missing-result approval.
            UUID("20000000-0000-4000-8000-000000000001"),  # Its exact execution.
        ),
        (  # Report an audit reference that differs from the committed execution.
            "mismatch",  # Exercise the existing matching-pair assertion.
            UUID("10000000-0000-4000-8000-000000000002"),  # Mismatched-result approval.
            UUID("20000000-0000-4000-8000-000000000002"),  # Its true execution.
        ),
        (  # Fail observation delivery after a successful real reader query.
            "unavailable",  # Model an error at the verification boundary.
            UUID("10000000-0000-4000-8000-000000000003"),  # Reader-error approval.
            UUID("20000000-0000-4000-8000-000000000003"),  # Its true execution.
        ),
    ],
    ids=["missing", "mismatch", "unavailable"],  # Name the failed boundary in pytest.
)
def test_verification_failure_preserves_consumption_without_invocation(
    proof_database,  # Retain the separately authenticated writer and reader roles.
    simulator_calls,  # Count actual fixed simulator entries for this scenario.
    monkeypatch,  # Restore the real reader before investigating saved state.
    mode,  # Choose one fixed observation fault, never a caller-selected action.
    approval_id,  # Keep each case separate from earlier committed proofs.
    execution_id,  # Require this reference in both saved records.
):
    """Reject bad reader evidence without undoing the acknowledged consumption."""
    writer, reader = proof_database  # Preserve the existing role and database checks.
    with proof_connection(writer) as connection:  # Reuse the existing commit operation.
        assert competing_claim(connection, approval_id, execution_id) == 1  # Ack.
    committed = [  # Keep this exact pair through the fault and later investigation.
        ("consumed", execution_id, execution_id, "consumed")  # Same attempt in both.
    ]
    original_reader = observed  # Retain the real independent query outside the fault.
    observations = []  # Detect a skipped fault boundary or an automatic read retry.

    def faulty_reader(actual_reader, actual_approval):
        """Alter only the observation delivered to the unchanged verification gate."""
        assert actual_reader == reader  # Require the intended reader role context.
        assert actual_approval == approval_id  # Inspect exactly this scenario's row.
        assert (
            original_reader(actual_reader, actual_approval) == committed
        )  # Saved pair.
        observations.append(mode)  # Count entry only after the real query succeeds.
        if mode == "missing":  # Hide evidence at the observation boundary only.
            return []  # Leave all actual database records untouched.
        if mode == "mismatch":  # Supply inconsistent reported execution references.
            return [  # Only the fabricated audit execution differs from the real pair.
                ("consumed", execution_id, SECOND_EXECUTION, "consumed")  # Mismatch.
            ]
        raise psycopg.OperationalError(  # The third case fails observation delivery.
            "synthetic verification unavailable"  # Exclude private connection details.
        )

    expected_error = (  # Mismatches assert; the helper must propagate reader errors.
        psycopg.OperationalError if mode == "unavailable" else AssertionError
    )
    with monkeypatch.context() as injected:  # Limit the fault to this stopped attempt.
        injected.setitem(  # Patch the reader used by the existing verification helper.
            globals(),  # Leave the database and reader privilege grants unchanged.
            "observed",  # Intercept only the independent observation boundary.
            faulty_reader,  # Never replace the matching-pair verification gate.
        )
        with pytest.raises(expected_error) as failure:  # Failure must prevent dispatch.
            simulate_confirmed_fixture(  # Exercise the existing fixed invocation path.
                reader,  # Read through the scenario's independent role context.
                approval_id,  # Verify the original consumed approval only.
                execution_id,  # Preserve the execution reference from the normal ack.
            )
    assert observations == [mode]  # One failed observation, without automatic retries.
    if mode == "unavailable":  # Ensure the expected injected reader error propagated.
        assert str(failure.value) == "synthetic verification unavailable"  # Reason.
    assert simulator_calls == []  # Verification failure cannot invoke the simulator.
    assert observed(reader, approval_id) == committed  # Investigation only.
    with proof_connection(writer) as later_writer:  # New reuse probe.
        changed = competing_fixture_attempt(  # Retain the probe invocation branch.
            later_writer,  # Do not resume the earlier attempt or its transaction.
            reader,  # A mistaken winner would independently inspect its new pair.
            approval_id,  # The original approval must remain consumed.
            SECOND_EXECUTION,  # A different execution cannot reopen spent approval.
        )
        assert changed == 0  # Require no row changes and no new consumption.
    assert observed(reader, approval_id) == committed  # Preserve both original records.
    assert simulator_calls == []  # No resumed dispatch.


def competing_fixture_attempt(connection, reader, approval_id, execution_id):
    """Exercise the existing claim operation before the test's invocation branch."""
    changed = competing_claim(
        connection,  # Reuse the existing transaction and its commit handling.
        approval_id,  # Claim exactly the fixture row selected by this scenario.
        execution_id,  # Bind the attempt to its existing execution reference.
    )
    if changed == 1:  # A losing claim must not reach the synthetic invocation branch.
        simulate_confirmed_fixture(reader, approval_id, execution_id)  # No retry path.
    return changed  # Preserve the contender's independently checked claim outcome.


def revoke(connection, approval_id):
    """Withdraw an approved row or report an already committed consumption."""
    # Target the same row and check the same available state as a claim.
    updated = connection.execute(
        "UPDATE approval_consumption_proof.approvals "
        "SET state = 'revoked' WHERE approval_id = %s AND state = 'approved'",
        (approval_id,),
    )
    if updated.rowcount == 1:
        return "revoked"

    # Read committed isolation gives this statement a fresh view after the wait.
    state = connection.execute(
        "SELECT state FROM approval_consumption_proof.approvals WHERE approval_id = %s",
        (approval_id,),
    ).fetchone()
    if state == ("consumed",):
        return "too_late"
    pytest.fail(f"Unexpected approval state after a rejected revocation: {state!r}")


def wait_for_blocking(observer, first, second):
    """Confirm PostgreSQL sees the second writer waiting on the first."""
    deadline = monotonic() + 5
    while monotonic() < deadline:
        blocked = observer.execute(
            "SELECT %s = ANY(pg_blocking_pids(%s))",
            (first.info.backend_pid, second.info.backend_pid),
        ).fetchone()
        if blocked == (True,):
            return
        sleep(0.01)
    pytest.fail("PostgreSQL did not report the competing lock wait")


def test_competing_claims_commit_only_one_consumption(proof_database, simulator_calls):
    writer, reader = proof_database
    with (
        proof_connection(writer) as first,
        proof_connection(writer) as second,
        proof_connection(reader, autocommit=True) as observer,
        ThreadPoolExecutor(max_workers=1) as worker,
    ):
        # Keep the first claim uncommitted until PostgreSQL confirms contention.
        try:
            assert claim(first, CONTENTION_APPROVAL, FIRST_EXECUTION) == 1
            write_event(first, CONTENTION_APPROVAL, FIRST_EXECUTION)
            contender = worker.submit(
                competing_fixture_attempt,  # Exercise the losing invocation branch.
                second,  # Retain the separate transaction and real row contention.
                reader,  # Independently inspect committed evidence before any call.
                CONTENTION_APPROVAL,  # Both attempts target the same approval.
                SECOND_EXECUTION,  # Keep the contender's execution reference distinct.
            )
            wait_for_blocking(observer, first, second)
            assert simulator_calls == []  # Neither uncommitted attempt may invoke.
            first.commit()
            simulate_confirmed_fixture(  # Invoke only after commit returned normally.
                reader,  # Check committed rows through the independent reader.
                CONTENTION_APPROVAL,  # Inspect the approval contested by both writers.
                FIRST_EXECUTION,  # Require the winning execution in both records.
            )
        finally:
            # Release the first transaction before waiting for the worker to exit.
            first.rollback()

        assert contender.result(timeout=12) == 0

    assert observed(reader, CONTENTION_APPROVAL) == [
        ("consumed", FIRST_EXECUTION, FIRST_EXECUTION, "consumed")
    ]
    assert simulator_calls == [1]  # The losing contender must not add another call.


def test_failed_audit_insert_rolls_back_consumption(proof_database, simulator_calls):
    writer, reader = proof_database
    with proof_connection(writer) as connection:
        # Confirm the update ran before triggering the named audit constraint.
        assert claim(connection, ROLLBACK_APPROVAL, ROLLBACK_EXECUTION) == 1
        with pytest.raises(CheckViolation) as failure:
            write_event(connection, ROLLBACK_APPROVAL, ROLLBACK_EXECUTION, "invalid")
            connection.commit()  # Audit rejection must prevent reaching this commit.
            simulate_confirmed_fixture(  # An audit failure must bypass this branch.
                reader,  # A successful branch would require committed evidence.
                ROLLBACK_APPROVAL,  # Isolate the failed-audit scenario.
                ROLLBACK_EXECUTION,  # Compare the exact attempted execution.
            )
        assert failure.value.diag.constraint_name == "proof_consumption_event_type"
        connection.rollback()

    assert observed(reader, ROLLBACK_APPROVAL) == [("approved", None, None, None)]
    assert simulator_calls == []  # Failed persistence cannot release a fixture call.


def test_revocation_committing_first_blocks_consumption(
    proof_database,  # Retain the isolated writer and reader role checks.
    simulator_calls,  # Observe whether the revoked attempt enters the simulator.
):
    writer, reader = proof_database
    with (
        proof_connection(writer) as first,
        proof_connection(writer) as second,
        proof_connection(reader, autocommit=True) as observer,
        ThreadPoolExecutor(max_workers=1) as worker,
    ):
        try:
            assert revoke(first, REVOCATION_FIRST_APPROVAL) == "revoked"
            contender = worker.submit(
                competing_fixture_attempt,  # Observe the rejected invocation branch.
                second,  # Preserve the blocked transaction used by the existing proof.
                reader,  # A successful branch would inspect the committed pair.
                REVOCATION_FIRST_APPROVAL,  # Revoke exactly the approval being claimed.
                BLOCKED_EXECUTION,  # Identify the rejected execution attempt.
            )
            wait_for_blocking(observer, first, second)
            first.commit()
        finally:
            # Release the row before joining the worker if the check fails.
            first.rollback()

        assert contender.result(timeout=12) == 0

    assert observed(reader, REVOCATION_FIRST_APPROVAL) == [
        ("revoked", None, None, None)
    ]
    assert simulator_calls == []  # Earlier revocation blocks the fixture invocation.


def test_consumption_committing_first_makes_revocation_too_late(proof_database):
    writer, reader = proof_database
    with (
        proof_connection(writer) as first,
        proof_connection(writer) as second,
        proof_connection(reader, autocommit=True) as observer,
        ThreadPoolExecutor(max_workers=1) as worker,
    ):
        try:
            assert (
                claim(first, CONSUMPTION_FIRST_APPROVAL, CONSUMPTION_FIRST_EXECUTION)
                == 1
            )
            write_event(first, CONSUMPTION_FIRST_APPROVAL, CONSUMPTION_FIRST_EXECUTION)
            contender = worker.submit(revoke, second, CONSUMPTION_FIRST_APPROVAL)
            wait_for_blocking(observer, first, second)
            first.commit()
        finally:
            # Release the row before joining the worker if the check fails.
            first.rollback()

        assert contender.result(timeout=12) == "too_late"

    assert observed(reader, CONSUMPTION_FIRST_APPROVAL) == [
        (
            "consumed",
            CONSUMPTION_FIRST_EXECUTION,
            CONSUMPTION_FIRST_EXECUTION,
            "consumed",
        )
    ]


def commit_with_lost_acknowledgement(connection):
    """Model confirmation loss after PostgreSQL has committed."""
    connection.commit()
    raise psycopg.OperationalError("synthetic lost commit acknowledgement")


def test_lost_commit_acknowledgement_preserves_consumption(
    proof_database,  # Reconcile with the separately authenticated proof reader.
    simulator_calls,  # Retain a call observation through reconciliation.
):
    writer, reader = proof_database
    with proof_connection(writer) as connection:
        # Commit the claim and its audit record in the same transaction.
        assert claim(connection, LOST_ACK_APPROVAL, LOST_ACK_EXECUTION) == 1
        write_event(connection, LOST_ACK_APPROVAL, LOST_ACK_EXECUTION)
        with pytest.raises(
            psycopg.OperationalError, match="^synthetic lost commit acknowledgement$"
        ):
            commit_with_lost_acknowledgement(connection)
            simulate_confirmed_fixture(  # Lost confirmation must prevent this call.
                reader,  # A successful branch would independently read the pair.
                LOST_ACK_APPROVAL,  # Preserve the original approval reference.
                LOST_ACK_EXECUTION,  # Never invent a replacement execution identity.
            )
        # Cleanup after the error cannot undo an already committed transaction.
        connection.rollback()

    # Reconcile with the read-only role, independently of the failed call.
    committed = [("consumed", LOST_ACK_EXECUTION, LOST_ACK_EXECUTION, "consumed")]
    assert observed(reader, LOST_ACK_APPROVAL) == committed
    assert simulator_calls == []  # Saved evidence alone does not resume dispatch.

    # A separate test writer probes whether the spent approval can be reused.
    with proof_connection(writer) as later_writer:
        assert claim(later_writer, LOST_ACK_APPROVAL, LATER_CLAIM_EXECUTION) == 0
    assert observed(reader, LOST_ACK_APPROVAL) == committed
    assert simulator_calls == []  # The rejected reuse probe must not resume dispatch.


def consume_with_scope_authority(connection, approval_id, execution_id):
    """Hold the exact grant lock through consumption and its audit commit."""
    grant = connection.execute(
        "SELECT g.active FROM approval_consumption_proof.approvals AS a "
        "JOIN approval_consumption_proof.scope_grants AS g "
        "ON g.scope = a.authority_scope WHERE a.approval_id = %s FOR UPDATE OF g",
        (approval_id,),
    ).fetchone()
    # Missing or inactive authority leaves the approval and audit record untouched.
    if grant != (True,):
        connection.rollback()
        return 0
    return competing_claim(connection, approval_id, execution_id)


def test_active_scope_authority_allows_consumption(proof_database):
    writer, reader = proof_database
    with proof_connection(writer) as connection:
        assert (
            consume_with_scope_authority(
                connection, ACTIVE_SCOPE_APPROVAL, ACTIVE_SCOPE_EXECUTION
            )
            == 1
        )

    assert observed(reader, ACTIVE_SCOPE_APPROVAL) == [
        ("consumed", ACTIVE_SCOPE_EXECUTION, ACTIVE_SCOPE_EXECUTION, "consumed")
    ]


def test_scope_authority_revocation_committing_first_blocks_consumption(proof_database):
    writer, reader = proof_database
    with (
        proof_connection(writer) as first,
        proof_connection(writer) as second,
        proof_connection(reader, autocommit=True) as observer,
        ThreadPoolExecutor(max_workers=1) as worker,
    ):
        try:
            # Hold the exact grant row uncommitted until PostgreSQL sees the wait.
            revoked = first.execute(
                "UPDATE approval_consumption_proof.scope_grants "
                "SET active = false WHERE scope = %s AND active",
                ("revocation-scope",),
            )
            assert revoked.rowcount == 1
            contender = worker.submit(
                consume_with_scope_authority,
                second,
                REVOKED_SCOPE_APPROVAL,
                REVOKED_SCOPE_EXECUTION,
            )
            wait_for_blocking(observer, first, second)
            first.commit()
        finally:
            # Release the grant row before joining the worker on failure.
            first.rollback()

        assert contender.result(timeout=12) == 0

    assert observed(reader, REVOKED_SCOPE_APPROVAL) == [("approved", None, None, None)]


@pytest.mark.parametrize(  # Isolate start boundaries and the consumption prerequisite.
    "case_index,fault",  # Keep each fixed scenario and its injected boundary together.
    [  # Preserve earlier cases and isolate three failed verification observations.
        (1, "none"),  # Keep the normal receiver-completion control.
        (2, "close_error"),  # Keep the real-close-then-error control.
        (3, "before_commit"),  # Fail after the actual INSERT, before any commit.
        (4, "commit_unknown"),  # Fail after real commit, before its wrapper returns.
        (5, "consumption_commit_unknown"),  # Stop before any start receiver entry.
        (6, "verification_missing"),  # Acknowledged consumption, no reported pair.
        (7, "verification_mismatch"),  # Report the wrong audit execution reference.
        (8, "verification_unavailable"),  # Fail delivery of the reader observation.
        (
            9,
            "start_reference_mismatch",
        ),  # Verified consumption cannot start another ID.
    ],
    ids=[  # Expose the exact boundary if a parameter case fails in acceptance.
        "confirmed_start",  # Preserve the existing successful control name.
        "post_commit_close_error",  # Preserve the existing close-error case name.
        "start_insert_rollback",  # Real inserted start must disappear on rollback.
        "lost_start_commit_acknowledgement",  # Real committed start must remain saved.
        "lost_consumption_acknowledgement",  # Saved consumption cannot release a start.
        "missing_consumption_verification",  # Empty evidence must block start delivery.
        "mismatched_consumption_verification",  # Another audit attempt cannot match.
        "unavailable_consumption_verification",  # Reader errors must block start.
        "mismatched_start_execution_reference",  # Reject before receiver entry.
    ],
)
def test_start_only_preserves_consumption_and_observes_close_outcome(
    proof_database,  # Retain the verified consumption writer and reader connections.
    simulator_calls,  # Count fixed simulator entries throughout the proof.
    monkeypatch,  # Restrict the connection wrapper to the single start receiver call.
    case_index,  # Derive deterministic references for one isolated fixture scenario.
    fault,  # Inject only the named boundary after the real operation succeeds.
):
    """Require acknowledged and independently verified consumption before start."""
    writer, reader = (
        proof_database  # Keep proof-role grants separate from audit grants.
    )
    audit_writer = os.environ.get("GATEWAY_TEST_WRITER_DSN")  # Existing audit writer.
    audit_reader = os.environ.get("GATEWAY_TEST_READER_DSN")  # Existing read-only role.
    assert audit_writer and audit_reader  # Missing setup must not select another DB.
    for dsn, role in (  # Independently verify both existing audit-role connections.
        (audit_writer, "gateway_audit_writer"),  # Never use an owner for start writes.
        (audit_reader, "gateway_audit_reader"),  # Inspect without writer privileges.
    ):
        with proof_connection(dsn) as connection:  # Retain bounded SQL and lock waits.
            assert connection.execute(  # Reject the wrong database or current role.
                "SELECT current_database(), current_user"  # No caller SQL is accepted.
            ).fetchone() == ("gateway_audit_test", role)  # Require the disposable DB.

    approval_id = UUID(  # Match the separately seeded row for this scenario only.
        f"30000000-0000-4000-8000-{case_index:012d}"  # Synthetic identity only.
    )
    execution_id = UUID(  # Use one execution reference across consumption and start.
        f"40000000-0000-4000-8000-{case_index:012d}"  # Never replace it after an error.
    )
    policy_id = (
        f"50000000-0000-4000-8000-{case_index:012d}"  # Link the real audit pair.
    )
    start_id = f"60000000-0000-4000-8000-{case_index:012d}"  # One original start event.
    snapshot = capture_request_snapshot(  # Retain immutable fixed request context.
        {  # This is synthetic fixture input, not a human approval request.
            "tool": "fixture_store",  # Only the existing practice tool is selected.
            "operation": "READ_ITEM",  # No operational write or external tool call.
            "arguments": {"item_id": 1},  # Bind the same fixed item throughout.
        },
        principal_id="reliability-reader",  # No human authentication.
    )
    decision = evaluate_request(  # Reuse the existing policy rather than forge ALLOW.
        snapshot.to_policy_request(),  # Evaluate the captured request values only.
        principal_id=snapshot.principal_id,  # Preserve the separately supplied caller.
    )
    assert decision["decision"] == "ALLOW"  # A denial must stop before persistence.
    policy = build_audit_event(  # Use the checked non-executing policy event contract.
        decision,  # Preserve the actual policy result and its not_executed status.
        principal_id=snapshot.principal_id,  # Correlate policy and binding context.
        event_id=policy_id,  # Keep the scenario's exact policy-event reference.
        occurred_at="2026-01-01T00:00:00Z",  # Synthetic time only.
    )
    binding = build_request_binding(  # Use the existing fixed binding contract.
        policy_event_id=policy_id,  # Link the binding to the real saved policy event.
        principal_id=snapshot.principal_id,  # Keep the captured caller unchanged.
        tool=snapshot.tool,  # Match the fixed request's tool.
        operation=snapshot.operation,  # Match the fixed read operation.
        item_id=snapshot.item_id,  # Preserve the exact captured practice item.
    )
    assert create_postgresql_binding_receiver(audit_writer)(policy, binding) is None
    # The pair receiver must acknowledge commit and close before consumption begins.
    consumption_acknowledged = (
        False  # Independent saved rows cannot acknowledge a call.
    )
    consumption_failure = None  # Keep consumption failure separate from start failure.
    with proof_connection(writer) as connection:  # Consume through existing test SQL.
        if fault == "consumption_commit_unknown":  # Inject only the new prerequisite.
            assert claim(connection, approval_id, execution_id) == 1  # Existing update.
            write_event(connection, approval_id, execution_id)  # Same real transaction.
            try:  # The existing helper commits, then reports lost confirmation.
                commit_with_lost_acknowledgement(connection)  # Never retry this call.
            except psycopg.OperationalError as failure:  # Retain the original failure.
                assert str(failure) == "synthetic lost commit acknowledgement"  # Fault.
                consumption_failure = failure  # Do not turn a saved claim into success.
                connection.rollback()  # Cleanup cannot undo the already committed pair.
            else:  # Missing fault injection must fail rather than silently acknowledge.
                pytest.fail("Expected lost consumption acknowledgement")  # Fixed error.
        else:  # Verification faults still follow normally acknowledged consumption.
            assert competing_claim(connection, approval_id, execution_id) == 1  # Ack.
            consumption_acknowledged = True  # Set only after the normal helper return.
    original_consumption_failure = consumption_failure  # Retain identity across reads.
    assert consumption_acknowledged is (fault != "consumption_commit_unknown")
    # This expected status depends on normal completion, never later database evidence.
    committed = [  # Verify both consumed references before start delivery.
        ("consumed", execution_id, execution_id, "consumed")  # One matching attempt.
    ]
    verification_faults = {  # Fixed observation faults, distinct from commit failure.
        "verification_missing",  # Deliver no matching pair to the gate.
        "verification_mismatch",  # Deliver a different audit execution reference.
        "verification_unavailable",  # Raise after a successful actual reader query.
    }
    verification_fault = fault in verification_faults  # Select only a declared fault.
    blocked_prerequisite = (  # Derive expected start absence from the scenario itself.
        fault == "consumption_commit_unknown" or verification_fault
    )
    original_reader = observed  # Keep a real reader outside the injected observation.
    verification_observations = []  # Detect skipped injection and automatic read retry.
    unavailable_error = psycopg.OperationalError(  # Preserve exact injected identity.
        "synthetic consumption verification unavailable"  # No private connection data.
    )

    def verification_reader(actual_reader, actual_approval):
        """Change only the observation sent to this test-owned verification gate."""
        assert actual_reader == reader  # Use the expected independently checked role.
        assert actual_approval == approval_id  # Never substitute another approval row.
        assert (
            original_reader(actual_reader, actual_approval) == committed
        )  # Real pair.
        verification_observations.append(
            fault
        )  # Count only after the real query passes.
        if (
            fault == "verification_missing"
        ):  # Fabricate absence, not a database deletion.
            return []  # The gate cannot verify consumption from this observation.
        if (
            fault == "verification_mismatch"
        ):  # Corrupt only the delivered audit reference.
            return [  # The actual committed references remain unchanged in PostgreSQL.
                (
                    "consumed",
                    execution_id,
                    SECOND_EXECUTION,
                    "consumed",
                )  # Wrong audit ID.
            ]
        assert fault == "verification_unavailable"  # Reject accidental use by controls.
        raise unavailable_error  # Failure occurs at observation delivery, not commit.

    consumption_verified = False  # A commit acknowledgement does not pass this check.
    verification_failure = (
        None  # Do not overwrite a distinct consumption or start error.
    )
    with (
        monkeypatch.context() as injected_reader
    ):  # Restore real reads before diagnosis.
        if verification_fault:  # All other cases retain actual reader behavior.
            injected_reader.setitem(  # Fault only the gate's independent observation.
                globals(),  # Preserve the real database contents and role privileges.
                "observed",  # Use the existing reader boundary, not a new data store.
                verification_reader,  # Perform real inspection before fabrication.
            )
        if consumption_acknowledged:  # Missing commit confirmation cannot be repaired.
            try:  # Missing or mismatched evidence must stop before any start delivery.
                assert observed(reader, approval_id) == committed  # Exact saved pair.
            # Preserve only the declared observation fault as a blocked verification.
            except (AssertionError, psycopg.OperationalError) as failure:
                assert verification_fault  # Unexpected real verification failures fail.
                verification_failure = failure  # Retain rejection separately from ack.
            else:  # Only this attempt's successful complete comparison passes the gate.
                consumption_verified = True  # Never set from later reconciliation.
    expected_observations = [fault] if verification_fault else []  # No injected retry.
    assert (
        verification_observations == expected_observations
    )  # Injection was exercised.
    if fault == "verification_unavailable":  # Distinguish the intended reader error.
        assert verification_failure is unavailable_error  # Preserve the original cause.
    elif verification_fault:  # Both fabricated record failures use the existing assert.
        assert type(verification_failure) is AssertionError  # Require actual rejection.
    else:  # Earlier controls must not acquire a new swallowed verification failure.
        assert verification_failure is None  # Missing confirmation is a separate error.
    assert consumption_verified is (not blocked_prerequisite)  # No ack-only shortcut.
    original_verification_failure = (
        verification_failure  # Retain identity across reads.
    )
    assert (
        observed(reader, approval_id) == committed
    )  # Reconciliation only, not release.
    start = build_execution_event(  # Build checked start intent.
        event_id=start_id,  # Keep the original event identity even after close failure.
        execution_id=str(  # Keep a valid UUID while isolating a different attempt.
            SECOND_EXECUTION if fault == "start_reference_mismatch" else execution_id
        ),
        policy_event_id=policy_id,  # Require the acknowledged policy-binding context.
        occurred_at="2026-01-01T00:00:01Z",  # Not trusted UTC proof.
        principal_id=snapshot.principal_id,  # Match the bound caller context.
        tool=snapshot.tool,  # Preserve the practice tool.
        operation=snapshot.operation,  # Preserve the captured read operation.
        status="started",  # Record intent without inventing a terminal outcome.
        reason_code="SIMULATION_STARTED",  # Use the existing start-event reason.
    )

    reference_verified = False  # Start identity needs its own pre-delivery comparison.
    reference_failure = None  # Keep reference rejection distinct from other failures.
    if consumption_acknowledged and consumption_verified:  # Preserve prior gates.
        try:  # Compare with the active attempt, never with the candidate itself.
            assert start["execution_id"] == str(
                execution_id
            )  # Exact attempt reference.
        except AssertionError as failure:  # Record only the intended mismatch.
            assert fault == "start_reference_mismatch"  # Unexpected mismatch fails.
            reference_failure = failure  # Preserve the actual comparison rejection.
        else:  # Only the exact active execution may enter start delivery.
            reference_verified = True  # Reconciliation must never promote this flag.
    reference_mismatch = fault == "start_reference_mismatch"  # Expected scenario only.
    assert reference_verified is (
        not blocked_prerequisite and not reference_mismatch
    )  # Preserve the separate reference gate outcome.
    assert (
        type(reference_failure) is AssertionError
    ) is reference_mismatch  # Rejected.
    original_reference_failure = reference_failure  # Retain rejection across reads.
    blocked_start = blocked_prerequisite or reference_mismatch  # Expected no delivery.

    def inspect_context(expected_starts):
        """Inspect real committed rows outside the injected connection boundary."""
        assert observed(reader, approval_id) == committed  # Preserve consumed evidence.
        with proof_connection(audit_reader) as connection:  # Separate read-only role.
            connection.row_factory = dict_row  # Compare every stored event field.
            policies = connection.execute(  # Inspect only the original policy identity.
                "SELECT * FROM gateway_audit.policy_decisions WHERE event_id = %s",
                (policy_id,),  # Never accept the start event as its own policy proof.
            ).fetchall()
            bindings = connection.execute(  # Verify the bound item and caller context.
                "SELECT * FROM gateway_audit.request_bindings "  # Saved item.
                "WHERE policy_event_id = %s",  # Use the exact acknowledged policy ID.
                (policy_id,),  # Match the same policy reference used at delivery.
            ).fetchall()
            starts = connection.execute(  # Include all events for this execution.
                "SELECT * FROM gateway_audit.execution_events WHERE execution_id = %s",
                (str(execution_id),),  # Detect unexpected terminal or duplicate events.
            ).fetchall()
            if reference_mismatch:  # Inspect the wrong candidate ID independently too.
                assert (
                    connection.execute(  # Reject any start or terminal on that ID.
                        "SELECT * FROM gateway_audit.execution_events "  # All statuses.
                        "WHERE execution_id = %s",  # Check the rejected candidate ID.
                        (
                            start["execution_id"],
                        ),  # The rejected candidate is not repaired.
                    ).fetchall()
                    == []
                )  # No event may be persisted for either attempt.
        assert policies == [policy]  # Real policy context remains exactly as captured.
        assert bindings == [binding]  # Match the exact captured item.
        assert starts == expected_starts  # Reject wrong, missing, or terminal events.

    inspect_context([])  # Confirm prerequisites and no existing start before delivery.
    receiver = start_module.create_postgresql_execution_receiver(audit_writer)
    # Use the actual receiver; only its connection lifecycle is observed below.
    real_connect = psycopg.connect  # Retain real PostgreSQL access before injection.
    phases = []  # Distinguish real insert, commit, rollback, and close boundaries.
    receiver_entries = []  # Detect retries independently of returned status flags.

    def observed_start(event):
        """Count real start-receiver entry without replacing its persistence code."""
        receiver_entries.append(
            event["event_id"]
        )  # Count even a failing delivery call.
        return receiver(event)  # Retain the actual configured execution receiver.

    injected_failure = psycopg.OperationalError(  # Preserve the exact error object.
        {  # Fixed messages never contain credentials, SQL results, or private paths.
            "none": "unused synthetic start failure",  # Never raised by the control.
            "close_error": "synthetic post-commit close failure",  # Retain old fault.
            "before_commit": "synthetic start failure before commit",  # Rollback case.
            "commit_unknown": "synthetic lost start commit acknowledgement",  # Saved.
            "consumption_commit_unknown": "unused synthetic start failure",  # No start.
            "verification_missing": "unused synthetic start failure",  # No start.
            "verification_mismatch": "unused synthetic start failure",  # No start.
            "verification_unavailable": "unused synthetic start failure",  # No start.
            "start_reference_mismatch": "unused synthetic start failure",  # No entry.
        }[fault]  # The parameter list fixes the start fault or blocked prerequisite.
    )

    class ObservedConnection:
        """Delegate real database operations before injecting the selected fault."""

        def __init__(self, connection):
            self.connection = connection  # Retain the real receiver-owned connection.

        @property  # Forward the receiver's transaction configuration unchanged.
        def isolation_level(self):
            return self.connection.isolation_level  # Expose the actual driver setting.

        @isolation_level.setter  # Do not leave isolation configuration on the wrapper.
        def isolation_level(self, value):
            self.connection.isolation_level = value  # Apply the real transaction mode.

        def execute(self, *args, **kwargs):
            result = self.connection.execute(
                *args, **kwargs
            )  # Execute actual SQL first.
            if (
                args and args[0] == start_module._INSERT
            ):  # Observe the real start INSERT.
                phases.append("start_insert_returned")  # Require normal INSERT return.
                if fault == "before_commit":  # Fail while the start is uncommitted.
                    raise injected_failure  # Receiver must roll back and close.
            return result  # Preserve every real cursor and result in the other cases.

        def commit(self):
            self.connection.commit()  # Require PostgreSQL to acknowledge the commit.
            phases.append("commit_returned")  # Record only a normal real commit return.
            if fault == "commit_unknown":  # Hide confirmation after the actual commit.
                raise injected_failure  # The receiver must not acknowledge delivery.

        def rollback(self):
            self.connection.rollback()  # Preserve existing receiver cleanup behavior.
            status = self.connection.info.transaction_status  # Observe real cleanup.
            assert status is psycopg.pq.TransactionStatus.IDLE  # No open transaction.
            # IDLE alone cannot show whether a prior commit saved the start.
            phases.append("rollback_returned")  # A rollback cannot erase a past commit.

        def close(self):
            self.connection.close()  # Close the actual connection before injection.
            assert self.connection.closed  # Independently inspect driver close state.
            phases.append("close_returned")  # Keep close distinct from call success.
            if fault == "close_error":  # Retain the existing post-close failure case.
                raise injected_failure  # Preserve the exact original failure object.

    def observed_connect(conninfo, **kwargs):
        """Wrap only the intended start receiver's real writer connection."""
        assert conninfo == audit_writer  # Do not intercept proof or reader connections.
        phases.append("connection_opening")  # Count attempts without secrets.
        return ObservedConnection(real_connect(conninfo, **kwargs))  # Real connection.

    start_acknowledged = False  # Saved state alone can never set acknowledgement.
    caught_failure = None  # Retain the original error without changing its meaning.
    with monkeypatch.context() as injected:  # Restore real connect before inspection.
        injected.setattr(  # Observe only the gated start connection path.
            start_module.psycopg,  # Patch the driver's shared module only temporarily.
            "connect",  # Intercept connection creation without replacing the receiver.
            observed_connect,  # Delegate all persistence to the real connection.
        )
        if (  # Every pre-delivery check must pass on this attempt.
            consumption_acknowledged and consumption_verified and reference_verified
        ):
            try:  # No retry or reconciliation is allowed inside this delivery attempt.
                acknowledgement = observed_start(start)  # Enter real delivery once.
            except psycopg.OperationalError as failure:  # Keep start failure distinct.
                assert fault != "none"  # A database error in the success control fails.
                assert failure is injected_failure  # Reject unrelated driver errors.
                caught_failure = failure  # Retain the start failure across later reads.
            else:  # Only normal receiver completion through close acknowledges a start.
                assert acknowledgement is None  # Require the documented success value.
                start_acknowledged = (
                    True  # Never set this flag from an independent read.
                )
    expected_phases = []  # Blocked prerequisites forbid start operations.
    if not blocked_start:  # Preserve all four actual delivery sequences.
        expected_phases = [  # Derive the required order from the fixed scenario only.
            "connection_opening",  # One real start connection attempt.
            "start_insert_returned",  # Delivery faults follow an actual INSERT.
        ]
        if fault != "before_commit":  # The rollback case never reaches real commit.
            expected_phases.append("commit_returned")  # Commit in the other cases.
        if fault in {"before_commit", "commit_unknown"}:  # Existing cleanup path.
            expected_phases.append("rollback_returned")  # Real rollback completed.
        expected_phases.append("close_returned")  # Close each opened start connection.
    assert phases == expected_phases  # Reject missing phases, extra calls, and retries.
    assert start_acknowledged is (
        fault == "none"
    )  # Only normal completion acknowledges.
    expected_failure = (  # A blocked prerequisite must not manufacture a start error.
        None if fault == "none" or blocked_start else injected_failure
    )
    assert caught_failure is expected_failure  # Do not replace the original error.
    expected_entries = (  # Derive entry count from the fixed scenario.
        [] if blocked_start else [start_id]
    )
    assert receiver_entries == expected_entries  # Zero on either failed prerequisite.
    assert simulator_calls == []  # Start alone cannot authorize invocation.
    saved_starts = (  # No start for rollback or a blocked consumption prerequisite.
        [] if fault == "before_commit" or blocked_start else [start]
    )
    inspect_context(saved_starts)  # Inspect real persistence outside the wrapper.
    with proof_connection(writer) as later_writer:  # Probe reuse without recovery.
        assert claim(later_writer, approval_id, SECOND_EXECUTION) == 0  # Still spent.
    inspect_context(saved_starts)  # Reconciliation and rejected reuse preserve state.
    assert start_acknowledged is (fault == "none")  # Inspection cannot acknowledge.
    assert caught_failure is expected_failure  # Retain the original error after reads.
    assert phases == expected_phases  # No retry or write is hidden in reconciliation.
    assert receiver_entries == expected_entries  # No new start during reconciliation.
    assert consumption_acknowledged is (fault != "consumption_commit_unknown")
    # Independent inspection cannot convert the original consumption error to success.
    assert consumption_failure is original_consumption_failure  # Preserve the cause.
    assert consumption_verified is (
        not blocked_prerequisite
    )  # No diagnostic promotion.
    assert verification_failure is original_verification_failure  # Keep its rejection.
    assert verification_observations == expected_observations  # No injected retry.
    assert reference_verified is (
        not blocked_prerequisite and not reference_mismatch
    )  # Preserve the separate reference gate outcome.
    assert reference_failure is original_reference_failure  # No diagnostic promotion.
    if fault == "consumption_commit_unknown":  # Keep the original failure observable.
        assert consumption_failure is not None  # A silent stop is not fault evidence.
        assert str(consumption_failure) == "synthetic lost commit acknowledgement"
        # The fixed message belongs to the existing real-commit fault helper.
    assert simulator_calls == []  # End the start-only proof without any handover.


def test_consumption_audit_rollback_blocks_start(
    proof_database,  # Use the existing isolated approval proof roles.
    simulator_calls,  # Count any actual fixed-simulator entry.
    monkeypatch,  # Restore the observed start connection boundary after this case.
):
    """Keep a rolled-back approval unused while stopping this failed start attempt."""
    case_index = 10  # Isolate identities from all nine committed-consumption cases.
    writer, reader = (
        proof_database  # Keep proof-role grants separate from audit grants.
    )
    audit_writer = os.environ.get("GATEWAY_TEST_WRITER_DSN")  # Existing audit writer.
    audit_reader = os.environ.get("GATEWAY_TEST_READER_DSN")  # Existing read-only role.
    assert audit_writer and audit_reader  # Missing setup must not select another DB.
    for dsn, role in (  # Independently verify both existing audit-role connections.
        (audit_writer, "gateway_audit_writer"),  # Never use an owner for start writes.
        (audit_reader, "gateway_audit_reader"),  # Inspect without writer privileges.
    ):
        with proof_connection(dsn) as connection:  # Retain bounded SQL and lock waits.
            assert connection.execute(  # Reject the wrong database or current role.
                "SELECT current_database(), current_user"  # No caller SQL is accepted.
            ).fetchone() == ("gateway_audit_test", role)  # Require the disposable DB.

    approval_id = UUID(  # Match the separately seeded row for this scenario only.
        f"30000000-0000-4000-8000-{case_index:012d}"  # Synthetic identity only.
    )
    execution_id = UUID(  # Use one execution reference across consumption and start.
        f"40000000-0000-4000-8000-{case_index:012d}"  # Never replace it after an error.
    )
    policy_id = (
        f"50000000-0000-4000-8000-{case_index:012d}"  # Link the real audit pair.
    )
    start_id = f"60000000-0000-4000-8000-{case_index:012d}"  # One original start event.
    snapshot = capture_request_snapshot(  # Retain immutable fixed request context.
        {  # This is synthetic fixture input, not a human approval request.
            "tool": "fixture_store",  # Only the existing practice tool is selected.
            "operation": "READ_ITEM",  # No operational write or external tool call.
            "arguments": {"item_id": 1},  # Bind the same fixed item throughout.
        },
        principal_id="reliability-reader",  # No human authentication.
    )
    decision = evaluate_request(  # Reuse the existing policy rather than forge ALLOW.
        snapshot.to_policy_request(),  # Evaluate the captured request values only.
        principal_id=snapshot.principal_id,  # Preserve the separately supplied caller.
    )
    assert decision["decision"] == "ALLOW"  # A denial must stop before persistence.
    policy = build_audit_event(  # Use the checked non-executing policy event contract.
        decision,  # Preserve the actual policy result and its not_executed status.
        principal_id=snapshot.principal_id,  # Correlate policy and binding context.
        event_id=policy_id,  # Keep the scenario's exact policy-event reference.
        occurred_at="2026-01-01T00:00:00Z",  # Synthetic time only.
    )
    binding = build_request_binding(  # Use the existing fixed binding contract.
        policy_event_id=policy_id,  # Link the binding to the real saved policy event.
        principal_id=snapshot.principal_id,  # Keep the captured caller unchanged.
        tool=snapshot.tool,  # Match the fixed request's tool.
        operation=snapshot.operation,  # Match the fixed read operation.
        item_id=snapshot.item_id,  # Preserve the exact captured practice item.
    )
    assert create_postgresql_binding_receiver(audit_writer)(policy, binding) is None
    # The pair receiver must acknowledge commit and close before consumption begins.

    start = build_execution_event(  # Prepare valid intent without opening a connection.
        event_id=start_id,  # Retain this candidate identity after the failure.
        execution_id=str(execution_id),  # Keep the attempted consumption reference.
        policy_event_id=policy_id,  # Link only to the acknowledged policy/binding pair.
        occurred_at="2026-01-01T00:00:01Z",  # Fixed fixture time, not trusted UTC.
        principal_id=snapshot.principal_id,  # Preserve the captured synthetic caller.
        tool=snapshot.tool,  # Use only the fixed practice tool.
        operation=snapshot.operation,  # Retain the non-operational read request.
        status="started",  # Candidate intent is not evidence of actual invocation.
        reason_code="SIMULATION_STARTED",  # Reuse the existing event contract.
    )
    unused = [("approved", None, None, None)]  # No durable claim or consumption event.
    assert observed(reader, approval_id) == unused  # Confirm the isolated seed state.
    consumption_acknowledged = False  # Only normal commit completion can change this.
    consumption_failure = None  # Keep the actual database rejection for diagnosis.
    phases = []  # Check real claim, rejection, and rollback ordering separately.
    with proof_connection(writer) as connection:  # Retain bounded transactional work.
        assert claim(connection, approval_id, execution_id) == 1  # Actual UPDATE ran.
        phases.append("claim_returned")  # Do not mistake this for committed use.
        try:  # The consumption audit must share the same transaction as the claim.
            write_event(connection, approval_id, execution_id, "invalid")  # Real CHECK.
            connection.commit()  # Rejection must prevent reaching this commit.
            consumption_acknowledged = True  # Never set by subsequent inspection.
        except CheckViolation as failure:  # Catch only the expected database failure.
            consumption_failure = failure  # Retain the original exception object.
            assert failure.diag.constraint_name == "proof_consumption_event_type"
            # Require the named audit constraint, not an unrelated SQL failure.
            phases.append("audit_rejected")  # The failed INSERT aborts the transaction.
            assert (
                connection.info.transaction_status
                == psycopg.pq.TransactionStatus.INERROR
            )
            # Observe the aborted transaction before explicit rollback.
            connection.rollback()  # Undo the uncommitted claim along with its event.
            assert (
                connection.info.transaction_status == psycopg.pq.TransactionStatus.IDLE
            )
            # Confirm rollback completed before opening any diagnostic reader.
            phases.append("rollback_returned")  # No commit succeeded in this attempt.
    assert consumption_failure is not None  # Require actual fault evidence.
    original_failure = consumption_failure  # Reconciliation must preserve its identity.
    expected_phases = ["claim_returned", "audit_rejected", "rollback_returned"]
    # Derive expected ordering independently of the recorded operations.
    assert (
        phases == expected_phases
    )  # Reject a skipped fault or unexpected commit path.
    assert (
        consumption_acknowledged is False
    )  # A failed transaction cannot release start.

    def inspect_rollback():
        """Read saved context without claiming, retrying, or repairing the approval."""
        assert (
            observed(reader, approval_id) == unused
        )  # Actual rollback left it unused.
        with proof_connection(audit_reader) as connection:  # Separate read-only role.
            connection.row_factory = dict_row  # Compare complete saved records.
            assert connection.execute(  # Earlier policy commit must survive rollback.
                "SELECT * FROM gateway_audit.policy_decisions WHERE event_id = %s",
                (policy_id,),  # Inspect only this scenario's original policy.
            ).fetchall() == [policy]  # No compensation may delete the policy evidence.
            assert connection.execute(  # Preserve the exact request binding too.
                "SELECT * FROM gateway_audit.request_bindings "  # Saved request.
                "WHERE policy_event_id = %s",  # Match the acknowledged policy.
                (policy_id,),  # Keep the independently captured context reference.
            ).fetchall() == [binding]  # Consumption failure does not undo this commit.
            assert (
                connection.execute(  # Include start and terminal statuses alike.
                    "SELECT * FROM gateway_audit.execution_events "  # All statuses.
                    "WHERE execution_id = %s",  # Inspect only this attempt.
                    (str(execution_id),),  # No replacement execution is introduced.
                ).fetchall()
                == []
            )  # No execution event belongs to this stopped attempt.

    inspect_rollback()  # Establish actual persistence before checking delivery gating.
    receiver = start_module.create_postgresql_execution_receiver(audit_writer)
    # Configuring the existing receiver opens no start connection.
    receiver_entries = []  # Observe entry independently of acknowledgement flags.
    start_connections = []  # Observe actual connection attempts independently of entry.
    real_connect = psycopg.connect  # Preserve the real driver behind the observer.

    def observed_start(event):
        """Count every entry before delegating to the real execution receiver."""
        receiver_entries.append(
            event["event_id"]
        )  # Count even a failing receiver call.
        return receiver(event)  # Do not replace actual persistence with a fake result.

    def observed_connect(conninfo, **kwargs):
        """Count connection creation if the stopped attempt wrongly reaches it."""
        assert conninfo == audit_writer  # Observe only the intended start writer.
        start_connections.append("connection_opening")  # Never record credentials.
        return real_connect(conninfo, **kwargs)  # Retain the actual driver behavior.

    consumption_verified = False  # An unused row is not a verified consumed pair.
    if consumption_acknowledged:  # Do not verify for release after failed persistence.
        assert observed(reader, approval_id) == [  # Use the real independent reader.
            ("consumed", execution_id, execution_id, "consumed")  # Exact attempt.
        ]
        consumption_verified = True  # Only a confirmed matching pair may pass.
    with (
        monkeypatch.context() as injected
    ):  # Restore real readers before reconciliation.
        injected.setattr(start_module.psycopg, "connect", observed_connect)
        # Scope the observer to delivery only, outside all diagnostic database reads.
        if consumption_acknowledged and consumption_verified:  # Require both gates.
            assert (
                observed_start(start) is None
            )  # Only a fully confirmed path may enter.
    assert receiver_entries == []  # No start call may escape the failed prerequisite.
    assert (
        start_connections == []
    )  # No start connection may open behind the entry gate.
    assert (
        simulator_calls == []
    )  # This failed start-only case cannot hand over an item.
    inspect_rollback()  # Reconciliation reads must not consume or resume the approval.
    assert consumption_acknowledged is False  # Read-only evidence cannot promote ack.
    assert consumption_verified is False  # An unused approval never releases start.
    assert consumption_failure is original_failure  # Preserve the named SQL rejection.
    assert phases == expected_phases  # No second claim or transaction retry occurred.
    assert receiver_entries == []  # Later inspection cannot release a start call.
    assert start_connections == []  # No late connection appears after reconciliation.
    assert (
        simulator_calls == []
    )  # Finish the attempt with zero actual simulator entries.


def test_revoked_consumption_blocks_start(
    proof_database,  # Keep the dedicated approval proof roles and disposable database.
    simulator_calls,  # Observe actual fixed-simulator entry throughout this case.
    monkeypatch,  # Restore the start-connection observer before independent reads.
):
    """Stop a normally returned rejected claim without reopening a revoked approval."""
    case_index = 11  # Isolate this committed revocation from every earlier scenario.
    writer, reader = (
        proof_database  # Keep proof-role grants separate from audit grants.
    )
    audit_writer = os.environ.get("GATEWAY_TEST_WRITER_DSN")  # Existing audit writer.
    audit_reader = os.environ.get("GATEWAY_TEST_READER_DSN")  # Existing read-only role.
    assert audit_writer and audit_reader  # Missing setup must not select another DB.
    for dsn, role in (  # Independently verify both existing audit-role connections.
        (audit_writer, "gateway_audit_writer"),  # Never use an owner for start writes.
        (audit_reader, "gateway_audit_reader"),  # Inspect without writer privileges.
    ):
        with proof_connection(dsn) as connection:  # Retain bounded SQL and lock waits.
            assert connection.execute(  # Reject the wrong database or current role.
                "SELECT current_database(), current_user"  # No caller SQL is accepted.
            ).fetchone() == ("gateway_audit_test", role)  # Require the disposable DB.

    approval_id = UUID(  # Match the separately seeded row for this scenario only.
        f"30000000-0000-4000-8000-{case_index:012d}"  # Synthetic identity only.
    )
    execution_id = UUID(  # Use one execution reference across consumption and start.
        f"40000000-0000-4000-8000-{case_index:012d}"  # Never replace it after an error.
    )
    policy_id = (
        f"50000000-0000-4000-8000-{case_index:012d}"  # Link the real audit pair.
    )
    start_id = f"60000000-0000-4000-8000-{case_index:012d}"  # One original start event.
    snapshot = capture_request_snapshot(  # Retain immutable fixed request context.
        {  # This is synthetic fixture input, not a human approval request.
            "tool": "fixture_store",  # Only the existing practice tool is selected.
            "operation": "READ_ITEM",  # No operational write or external tool call.
            "arguments": {"item_id": 1},  # Bind the same fixed item throughout.
        },
        principal_id="reliability-reader",  # No human authentication.
    )
    decision = evaluate_request(  # Reuse the existing policy rather than forge ALLOW.
        snapshot.to_policy_request(),  # Evaluate the captured request values only.
        principal_id=snapshot.principal_id,  # Preserve the separately supplied caller.
    )
    assert decision["decision"] == "ALLOW"  # A denial must stop before persistence.
    policy = build_audit_event(  # Use the checked non-executing policy event contract.
        decision,  # Preserve the actual policy result and its not_executed status.
        principal_id=snapshot.principal_id,  # Correlate policy and binding context.
        event_id=policy_id,  # Keep the scenario's exact policy-event reference.
        occurred_at="2026-01-01T00:00:00Z",  # Synthetic time only.
    )
    binding = build_request_binding(  # Use the existing fixed binding contract.
        policy_event_id=policy_id,  # Link the binding to the real saved policy event.
        principal_id=snapshot.principal_id,  # Keep the captured caller unchanged.
        tool=snapshot.tool,  # Match the fixed request's tool.
        operation=snapshot.operation,  # Match the fixed read operation.
        item_id=snapshot.item_id,  # Preserve the exact captured practice item.
    )
    assert create_postgresql_binding_receiver(audit_writer)(policy, binding) is None
    # The pair receiver must acknowledge commit and close before consumption begins.

    start = build_execution_event(  # Prepare valid intent without opening a connection.
        event_id=start_id,  # Retain this candidate identity after the failure.
        execution_id=str(execution_id),  # Keep the attempted consumption reference.
        policy_event_id=policy_id,  # Link only to the acknowledged policy/binding pair.
        occurred_at="2026-01-01T00:00:01Z",  # Fixed fixture time, not trusted UTC.
        principal_id=snapshot.principal_id,  # Preserve the captured synthetic caller.
        tool=snapshot.tool,  # Use only the fixed practice tool.
        operation=snapshot.operation,  # Retain the non-operational read request.
        status="started",  # Candidate intent is not evidence of actual invocation.
        reason_code="SIMULATION_STARTED",  # Reuse the existing event contract.
    )

    approved = [("approved", None, None, None)]  # Require the separate unused seed.
    revoked = [("revoked", None, None, None)]  # Rejection must preserve cancellation.
    assert observed(reader, approval_id) == approved  # Verify the initial real row.
    phases = []  # Record successful operations only after their actual completion.
    with proof_connection(writer) as connection:  # Use the existing revocation helper.
        assert revoke(connection, approval_id) == "revoked"  # Actual state UPDATE.
        phases.append("revocation_returned")  # An UPDATE alone is not a saved outcome.
        connection.commit()  # Make cancellation durable before the claim starts.
        phases.append("revocation_committed")  # Record only normal commit return.
    assert observed(reader, approval_id) == revoked  # Independent saved-state check.
    phases.append("revocation_observed")  # Prove revocation preceded consumption.
    consumption_acknowledged = False  # Normal return alone cannot confirm consumption.
    claim_outcomes = []  # Preserve the returned rejection without another claim.
    with proof_connection(
        writer
    ) as connection:  # Use one new bounded claim connection.
        changed = competing_claim(connection, approval_id, execution_id)  # One attempt.
        claim_outcomes.append(changed)  # Observe the actual helper return, not a label.
        consumption_acknowledged = (
            changed == 1
        )  # Only a successful consumed commit counts.
    phases.append("claim_returned")  # Rejection returned normally, without exception.
    assert claim_outcomes == [0]  # The revoked row must not be consumed or audited.
    assert consumption_acknowledged is False  # Reject an acknowledgement-on-return bug.
    expected_phases = [  # Check operation order independently of the recorded list.
        "revocation_returned",  # The state-changing helper returned first.
        "revocation_committed",  # Normal commit finished before any claim.
        "revocation_observed",  # A separate reader confirmed durable cancellation.
        "claim_returned",  # The only claim returned zero normally.
    ]
    assert phases == expected_phases  # Detect missing steps or additional operations.

    def inspect_revoked():
        """Inspect saved cancellation and context without claiming or repairing it."""
        assert observed(reader, approval_id) == revoked  # No reference or event exists.
        with proof_connection(
            audit_reader
        ) as connection:  # Use the separate audit role.
            connection.row_factory = dict_row  # Compare complete saved records.
            assert connection.execute(  # Revocation cannot erase earlier policy proof.
                "SELECT * FROM gateway_audit.policy_decisions WHERE event_id = %s",
                (policy_id,),  # Retain the original policy identity.
            ).fetchall() == [policy]  # The acknowledged policy remains unchanged.
            assert connection.execute(  # Preserve the exact captured request binding.
                "SELECT * FROM gateway_audit.request_bindings "  # All binding fields.
                "WHERE policy_event_id = %s",  # Match the acknowledged policy context.
                (policy_id,),  # Never replace the original reference after rejection.
            ).fetchall() == [binding]  # No compensation rewrites the earlier evidence.
            assert (
                connection.execute(  # Inspect both start and terminal event types.
                    "SELECT * FROM gateway_audit.execution_events "  # All statuses.
                    "WHERE execution_id = %s",  # Check the stopped attempt's execution.
                    (str(execution_id),),  # No replacement execution is introduced.
                ).fetchall()
                == []
            )  # No execution event may follow this rejected claim.

    inspect_revoked()  # Establish preserved context before checking delivery gating.
    receiver = start_module.create_postgresql_execution_receiver(audit_writer)
    # Receiver configuration itself opens no start connection.
    receiver_entries = []  # Count actual entries independently of gate status flags.
    start_connections = []  # Count connection attempts independently of receiver entry.
    real_connect = psycopg.connect  # Retain the actual driver behind the observer.

    def observed_start(event):
        """Count every receiver entry before delegating to actual persistence."""
        receiver_entries.append(event["event_id"])  # Count failed delivery calls too.
        return receiver(event)  # Keep the existing real receiver behavior.

    def observed_connect(conninfo, **kwargs):
        """Record any start-connection attempt without exposing credentials."""
        assert conninfo == audit_writer  # Observe only the intended start writer.
        start_connections.append("connection_opening")  # Count even a failing connect.
        return real_connect(conninfo, **kwargs)  # Do not fabricate a successful result.

    consumption_verified = False  # A revoked row cannot verify a consumed pair.
    if consumption_acknowledged:  # Only successful consumption may reach this check.
        assert observed(reader, approval_id) == [  # Use the real independent reader.
            ("consumed", execution_id, execution_id, "consumed")  # Exact saved pair.
        ]
        consumption_verified = True  # A normal rejection cannot set this flag.
    with monkeypatch.context() as injected:  # Limit connection observation to delivery.
        injected.setattr(start_module.psycopg, "connect", observed_connect)
        # Independent reader connections stay outside this shared-driver patch.
        if consumption_acknowledged and consumption_verified:  # Require both gates.
            assert observed_start(start) is None  # Only a confirmed path may enter.
    assert receiver_entries == []  # No rejected claim can enter the start receiver.
    assert start_connections == []  # No start connection opens behind the entry gate.
    assert simulator_calls == []  # No practice handover follows rejection.
    inspect_revoked()  # Read-only reconciliation cannot restore or retry this approval.
    assert consumption_acknowledged is False  # Saved cancellation cannot promote ack.
    assert consumption_verified is False  # A revoked row is not consumption evidence.
    assert claim_outcomes == [
        0
    ]  # Preserve the original normal rejection, without retry.
    assert (
        phases == expected_phases
    )  # No extra revocation or consumption step occurred.
    assert receiver_entries == []  # Later inspection cannot release a start call.
    assert start_connections == []  # No late connection follows reconciliation.
    assert simulator_calls == []  # End the stopped attempt with zero simulator entries.


def test_binding_close_failure_blocks_consumption_and_start(
    proof_database,  # Retain the disposable database and dedicated proof role checks.
    simulator_calls,  # Observe actual fixed-simulator entry throughout this case.
    monkeypatch,  # Restore shared-driver patches before independent inspection.
):
    """Preserve a saved pair without releasing consumption after failed delivery."""
    case_index = 12  # Keep the saved pair and approval separate from earlier cases.
    writer, reader = (
        proof_database  # Keep proof-role grants separate from audit grants.
    )
    audit_writer = os.environ.get("GATEWAY_TEST_WRITER_DSN")  # Existing audit writer.
    audit_reader = os.environ.get("GATEWAY_TEST_READER_DSN")  # Existing read-only role.
    assert audit_writer and audit_reader  # Missing setup must not select another DB.
    for dsn, role in (  # Independently verify both existing audit-role connections.
        (audit_writer, "gateway_audit_writer"),  # Never use an owner for start writes.
        (audit_reader, "gateway_audit_reader"),  # Inspect without writer privileges.
    ):
        with proof_connection(dsn) as connection:  # Retain bounded SQL and lock waits.
            assert connection.execute(  # Reject the wrong database or current role.
                "SELECT current_database(), current_user"  # No caller SQL is accepted.
            ).fetchone() == ("gateway_audit_test", role)  # Require the disposable DB.

    approval_id = UUID(  # Match the separately seeded row for this scenario only.
        f"30000000-0000-4000-8000-{case_index:012d}"  # Synthetic identity only.
    )
    execution_id = UUID(  # Use one execution reference across consumption and start.
        f"40000000-0000-4000-8000-{case_index:012d}"  # Never replace it after an error.
    )
    policy_id = (
        f"50000000-0000-4000-8000-{case_index:012d}"  # Link the real audit pair.
    )
    start_id = f"60000000-0000-4000-8000-{case_index:012d}"  # One original start event.
    snapshot = capture_request_snapshot(  # Retain immutable fixed request context.
        {  # This is synthetic fixture input, not a human approval request.
            "tool": "fixture_store",  # Only the existing practice tool is selected.
            "operation": "READ_ITEM",  # No operational write or external tool call.
            "arguments": {"item_id": 1},  # Bind the same fixed item throughout.
        },
        principal_id="reliability-reader",  # No human authentication.
    )
    decision = evaluate_request(  # Reuse the existing policy rather than forge ALLOW.
        snapshot.to_policy_request(),  # Evaluate the captured request values only.
        principal_id=snapshot.principal_id,  # Preserve the separately supplied caller.
    )
    assert decision["decision"] == "ALLOW"  # A denial must stop before persistence.
    policy = build_audit_event(  # Use the checked non-executing policy event contract.
        decision,  # Preserve the actual policy result and its not_executed status.
        principal_id=snapshot.principal_id,  # Correlate policy and binding context.
        event_id=policy_id,  # Keep the scenario's exact policy-event reference.
        occurred_at="2026-01-01T00:00:00Z",  # Synthetic time only.
    )
    binding = build_request_binding(  # Use the existing fixed binding contract.
        policy_event_id=policy_id,  # Link the binding to the real saved policy event.
        principal_id=snapshot.principal_id,  # Keep the captured caller unchanged.
        tool=snapshot.tool,  # Match the fixed request's tool.
        operation=snapshot.operation,  # Match the fixed read operation.
        item_id=snapshot.item_id,  # Preserve the exact captured practice item.
    )
    start = build_execution_event(  # Prepare valid intent without opening a connection.
        event_id=start_id,  # Retain this candidate identity after the failure.
        execution_id=str(execution_id),  # Keep the attempted consumption reference.
        policy_event_id=policy_id,  # Link only to the acknowledged policy/binding pair.
        occurred_at="2026-01-01T00:00:01Z",  # Fixed fixture time, not trusted UTC.
        principal_id=snapshot.principal_id,  # Preserve the captured synthetic caller.
        tool=snapshot.tool,  # Use only the fixed practice tool.
        operation=snapshot.operation,  # Retain the non-operational read request.
        status="started",  # Candidate intent is not evidence of actual invocation.
        reason_code="SIMULATION_STARTED",  # Reuse the existing event contract.
    )

    unused = [("approved", None, None, None)]  # No consumption or event may be saved.
    assert observed(reader, approval_id) == unused  # Verify the real seeded approval.
    receiver = create_postgresql_binding_receiver(audit_writer)  # No connection yet.
    start_receiver = start_module.create_postgresql_execution_receiver(audit_writer)
    # Configure actual receivers without invoking either delivery path yet.
    real_connect = psycopg.connect  # Retain real PostgreSQL access behind observers.
    phases = []  # Record actual inserts, commit, and close in their observed order.
    pair_entries = []  # Detect a duplicate pair delivery independently of status flags.
    owned_connections = []  # Retain actual close state for independent assertions.
    injected_failure = psycopg.OperationalError(  # Keep a fixed, non-sensitive error.
        "synthetic binding post-close failure"  # Inject only after actual close.
    )

    class CloseObservedConnection:
        """Delegate each real operation and fail only after commit and real close."""

        def __init__(self, connection):
            self.connection = connection  # Keep the real receiver-owned connection.

        @property  # Expose the receiver's actual transaction setting.
        def isolation_level(self):
            return self.connection.isolation_level  # Never substitute wrapper state.

        @isolation_level.setter  # Apply configuration to the underlying driver.
        def isolation_level(self, value):
            self.connection.isolation_level = value  # Retain READ COMMITTED behavior.

        def execute(self, *args, **kwargs):
            result = self.connection.execute(*args, **kwargs)  # Actual SQL runs first.
            if args and args[0] == binding_module._POLICY_INSERT:  # Exact receiver SQL.
                phases.append("policy_insert_returned")  # Record successful INSERT.
            elif args and args[0] == binding_module._BINDING_INSERT:  # Linked record.
                phases.append("binding_insert_returned")  # Require both real writes.
            return result  # Preserve driver results and all receiver validation.

        def commit(self):
            self.connection.commit()  # Make both records durable before injection.
            phases.append("commit_returned")  # Record only successful real commit.

        def rollback(self):
            self.connection.rollback()  # Keep unexpected failure cleanup functional.
            phases.append("rollback_returned")  # Unexpected cleanup fails phase checks.

        def close(self):
            self.connection.close()  # Complete the actual resource cleanup first.
            assert self.connection.closed  # Inspect real driver state, not a label.
            phases.append("close_returned")  # Distinguish real close from injection.
            raise injected_failure  # The receiver call must remain unacknowledged.

    def pair_connect(conninfo, **kwargs):
        """Observe only the real policy/binding writer connection during delivery."""
        assert conninfo == audit_writer  # Reject interception of another role.
        phases.append("connection_opening")  # Count attempts without credentials.
        connection = real_connect(conninfo, **kwargs)  # Retain receiver time limits.
        owned_connections.append(connection)  # Inspect actual closed state afterward.
        return CloseObservedConnection(connection)  # Inject at the close boundary only.

    def observed_pair(policy_event, request_binding):
        """Count each delivery entry before delegating to the existing pair receiver."""
        pair_entries.append(policy_event["event_id"])  # Count failed attempts too.
        return receiver(policy_event, request_binding)  # Use actual transactional SQL.

    binding_acknowledged = False  # Saved rows cannot acknowledge a failed call.
    binding_failure = None  # Preserve the original delivery error separately.
    with monkeypatch.context() as injected:  # Patch only the actual pair delivery.
        injected.setattr(binding_module.psycopg, "connect", pair_connect)
        try:  # Do not retry the receiver after any close-boundary failure.
            assert observed_pair(policy, binding) is None  # Require full normal return.
        except psycopg.OperationalError as failure:  # Retain the original error object.
            assert failure is injected_failure  # Reject an unrelated database failure.
            binding_failure = failure  # Do not infer acknowledgement from saved rows.
        else:  # Only normal completion through close can acknowledge the pair.
            binding_acknowledged = True  # Never set by independent inspection.
    expected_phases = [  # Require the complete real operation order before the fault.
        "connection_opening",  # One actual writer connection.
        "policy_insert_returned",  # The parent INSERT really completed.
        "binding_insert_returned",  # Its linked binding INSERT really completed.
        "commit_returned",  # Both rows were committed before any close error.
        "close_returned",  # Real close completed before the synthetic exception.
    ]
    assert phases == expected_phases  # Reject missing writes, retry, or rollback paths.
    assert pair_entries == [policy_id]  # Exactly one failed delivery attempt.
    assert len(owned_connections) == 1  # No extra writer connection is hidden.
    assert owned_connections[0].closed  # Independently inspect actual resource closure.
    assert (
        binding_acknowledged is False
    )  # A raised receiver call is not clean delivery.
    assert (
        binding_failure is injected_failure
    )  # Retain the original close-boundary fault.

    def inspect_saved_pair():
        """Inspect durable records without authorizing downstream work."""
        assert observed(reader, approval_id) == unused  # Approval remains unconsumed.
        with proof_connection(audit_reader) as connection:  # Separate read-only role.
            connection.row_factory = dict_row  # Compare complete saved records.
            assert connection.execute(  # The original policy must survive the fault.
                "SELECT * FROM gateway_audit.policy_decisions WHERE event_id = %s",
                (policy_id,),  # Inspect only the original policy identity.
            ).fetchall() == [policy]  # Full saved policy matches the checked event.
            assert connection.execute(  # Inspect the matching original request binding.
                "SELECT * FROM gateway_audit.request_bindings "  # All saved fields.
                "WHERE policy_event_id = %s",  # Keep the same policy reference.
                (policy_id,),  # No replacement identity is allowed after uncertainty.
            ).fetchall() == [binding]  # Both records committed together.
            assert (
                connection.execute(  # Include both start and terminal event types.
                    "SELECT * FROM gateway_audit.execution_events "  # All statuses.
                    "WHERE execution_id = %s",  # Inspect the stopped attempt only.
                    (str(execution_id),),  # No substitute execution is introduced.
                ).fetchall()
                == []
            )  # Saved intent context must not release execution events.

    inspect_saved_pair()  # Use real connections after restoring the shared driver.
    consumption_entries = []  # Count helper entry independently of acknowledgement.
    consumption_connections = []  # Count writer connections before helper entry.
    start_entries = []  # Detect accidental start delivery even if it later fails.
    start_connections = []  # Observe actual start-writer connection attempts too.

    def downstream_connect(conninfo, **kwargs):
        """Separate downstream writer activity from earlier setup and reader queries."""
        if conninfo == writer:  # The consumption role must not open a connection.
            consumption_connections.append("connection_opening")  # No credentials.
        else:  # Only a start-writer connection belongs in this scoped observation.
            assert conninfo == audit_writer  # Reader access stays outside the patch.
            start_connections.append("connection_opening")  # Count even failed opens.
        return real_connect(conninfo, **kwargs)  # Preserve actual bounded SQL behavior.

    def observed_claim(connection):
        """Record consumption-helper entry before delegating to its real transaction."""
        consumption_entries.append(approval_id)  # Do not replace a call with a flag.
        return competing_claim(connection, approval_id, execution_id)  # No fake result.

    def observed_start(event):
        """Count actual start-receiver entry before delegating to persistence."""
        start_entries.append(event["event_id"])  # Count even failed receiver calls.
        return start_receiver(event)  # Use the existing real execution receiver.

    consumption_acknowledged = False  # The first failed gate must leave this unset.
    consumption_verified = False  # No consumed pair is eligible for verification.
    with monkeypatch.context() as injected:  # Observe only the downstream claim path.
        injected.setattr(psycopg, "connect", downstream_connect)
        if binding_acknowledged:  # Failed pair delivery blocks before connection open.
            with proof_connection(writer) as connection:  # Would use the real writer.
                consumption_acknowledged = observed_claim(connection) == 1  # Real ack.
    if consumption_acknowledged:  # Verification cannot repair the failed first gate.
        assert observed(reader, approval_id) == [  # Query outside the driver patch.
            ("consumed", execution_id, execution_id, "consumed")  # Exact saved pair.
        ]
        consumption_verified = True  # Set only after actual confirmed consumption.
    with monkeypatch.context() as injected:  # Observe only the downstream start path.
        injected.setattr(psycopg, "connect", downstream_connect)
        if (  # All earlier acknowledgements must remain valid on this attempt.
            binding_acknowledged and consumption_acknowledged and consumption_verified
        ):
            assert observed_start(start) is None  # No retry or substitute candidate.
    assert consumption_entries == []  # No claim helper entered after the first failure.
    assert consumption_connections == []  # No consumption writer connection opened.
    assert start_entries == []  # No start receiver entered.
    assert start_connections == []  # No start writer connection opened.
    assert simulator_calls == []  # No synthetic handover occurred.
    inspect_saved_pair()  # Reconciliation only reports durable saved evidence.
    assert binding_acknowledged is False  # Later reads cannot repair failed delivery.
    assert binding_failure is injected_failure  # Preserve the original exception.
    assert consumption_acknowledged is False  # No delayed claim acknowledgement.
    assert consumption_verified is False  # No diagnostic promotion to eligibility.
    assert (
        phases == expected_phases
    )  # No pair retry or additional transaction occurred.
    assert pair_entries == [policy_id]  # Retain the original single delivery identity.
    assert owned_connections[0].closed  # The receiver-owned connection remains closed.
    assert consumption_entries == []  # Reconciliation cannot trigger a claim.
    assert consumption_connections == []  # No late consumption connection.
    assert start_entries == []  # Reconciliation cannot release start delivery.
    assert start_connections == []  # No late start connection.
    assert simulator_calls == []  # Finish the stopped attempt with zero actual calls.


def test_binding_rollback_blocks_consumption_and_start(
    proof_database,  # Retain the disposable database and dedicated proof role checks.
    simulator_calls,  # Observe actual fixed-simulator entry throughout this case.
    monkeypatch,  # Restore shared-driver patches before independent inspection.
):
    """Roll back both pair inserts and block all downstream writer activity."""
    case_index = 13  # Isolate this pre-commit failure from every saved-pair case.
    writer, reader = (
        proof_database  # Keep proof-role grants separate from audit grants.
    )
    audit_writer = os.environ.get("GATEWAY_TEST_WRITER_DSN")  # Existing audit writer.
    audit_reader = os.environ.get("GATEWAY_TEST_READER_DSN")  # Existing read-only role.
    assert audit_writer and audit_reader  # Missing setup must not select another DB.
    for dsn, role in (  # Independently verify both existing audit-role connections.
        (audit_writer, "gateway_audit_writer"),  # Never use an owner for start writes.
        (audit_reader, "gateway_audit_reader"),  # Inspect without writer privileges.
    ):
        with proof_connection(dsn) as connection:  # Retain bounded SQL and lock waits.
            assert connection.execute(  # Reject the wrong database or current role.
                "SELECT current_database(), current_user"  # No caller SQL is accepted.
            ).fetchone() == ("gateway_audit_test", role)  # Require the disposable DB.

    approval_id = UUID(  # Match the separately seeded row for this scenario only.
        f"30000000-0000-4000-8000-{case_index:012d}"  # Synthetic identity only.
    )
    execution_id = UUID(  # Use one execution reference across consumption and start.
        f"40000000-0000-4000-8000-{case_index:012d}"  # Never replace it after an error.
    )
    policy_id = (
        f"50000000-0000-4000-8000-{case_index:012d}"  # Link the real audit pair.
    )
    start_id = f"60000000-0000-4000-8000-{case_index:012d}"  # One original start event.
    snapshot = capture_request_snapshot(  # Retain immutable fixed request context.
        {  # This is synthetic fixture input, not a human approval request.
            "tool": "fixture_store",  # Only the existing practice tool is selected.
            "operation": "READ_ITEM",  # No operational write or external tool call.
            "arguments": {"item_id": 1},  # Bind the same fixed item throughout.
        },
        principal_id="reliability-reader",  # No human authentication.
    )
    decision = evaluate_request(  # Reuse the existing policy rather than forge ALLOW.
        snapshot.to_policy_request(),  # Evaluate the captured request values only.
        principal_id=snapshot.principal_id,  # Preserve the separately supplied caller.
    )
    assert decision["decision"] == "ALLOW"  # A denial must stop before persistence.
    policy = build_audit_event(  # Use the checked non-executing policy event contract.
        decision,  # Preserve the actual policy result and its not_executed status.
        principal_id=snapshot.principal_id,  # Correlate policy and binding context.
        event_id=policy_id,  # Keep the scenario's exact policy-event reference.
        occurred_at="2026-01-01T00:00:00Z",  # Synthetic time only.
    )
    binding = build_request_binding(  # Use the existing fixed binding contract.
        policy_event_id=policy_id,  # Link the binding to the real saved policy event.
        principal_id=snapshot.principal_id,  # Keep the captured caller unchanged.
        tool=snapshot.tool,  # Match the fixed request's tool.
        operation=snapshot.operation,  # Match the fixed read operation.
        item_id=snapshot.item_id,  # Preserve the exact captured practice item.
    )
    start = build_execution_event(  # Prepare valid intent without opening a connection.
        event_id=start_id,  # Retain this candidate identity after the failure.
        execution_id=str(execution_id),  # Keep the attempted consumption reference.
        policy_event_id=policy_id,  # Link only to the acknowledged policy/binding pair.
        occurred_at="2026-01-01T00:00:01Z",  # Fixed fixture time, not trusted UTC.
        principal_id=snapshot.principal_id,  # Preserve the captured synthetic caller.
        tool=snapshot.tool,  # Use only the fixed practice tool.
        operation=snapshot.operation,  # Retain the non-operational read request.
        status="started",  # Candidate intent is not evidence of actual invocation.
        reason_code="SIMULATION_STARTED",  # Reuse the existing event contract.
    )

    unused = [("approved", None, None, None)]  # No consumption or event may be saved.
    assert observed(reader, approval_id) == unused  # Verify the real seeded approval.
    receiver = create_postgresql_binding_receiver(audit_writer)  # No connection yet.
    start_receiver = start_module.create_postgresql_execution_receiver(audit_writer)
    # Configure actual receivers without invoking either delivery path yet.
    real_connect = psycopg.connect  # Retain real PostgreSQL access behind observers.
    phases = []  # Observe actual inserts, failure cleanup, and close in order.
    commit_calls = []  # Detect any commit entry, including one that fails.
    rollback_statuses = []  # Record real transaction state after rollback returns.
    pair_entries = []  # Detect a duplicate pair delivery independently of status flags.
    owned_connections = []  # Retain actual close state for independent assertions.
    injected_failure = psycopg.OperationalError(  # Keep a fixed, non-sensitive error.
        "synthetic binding pre-commit failure"  # Inject after both real INSERTs.
    )

    class RollbackObservedConnection:
        """Fail after both real INSERTs and observe the receiver-owned rollback."""

        def __init__(self, connection):
            self.connection = connection  # Keep the real receiver-owned connection.

        @property  # Expose the receiver's actual transaction setting.
        def isolation_level(self):
            return self.connection.isolation_level  # Never substitute wrapper state.

        @isolation_level.setter  # Apply configuration to the underlying driver.
        def isolation_level(self, value):
            self.connection.isolation_level = value  # Retain READ COMMITTED behavior.

        def execute(self, *args, **kwargs):
            result = self.connection.execute(*args, **kwargs)  # Actual SQL runs first.
            if args and args[0] == binding_module._POLICY_INSERT:  # Exact receiver SQL.
                phases.append("policy_insert_returned")  # Record successful INSERT.
            elif args and args[0] == binding_module._BINDING_INSERT:  # Linked record.
                phases.append("binding_insert_returned")  # Require both real writes.
                assert (  # Observe an active transaction before the application fault.
                    self.connection.info.transaction_status
                    == psycopg.pq.TransactionStatus.INTRANS
                )
                raise injected_failure  # Stop before the receiver reaches commit.
            return result  # Preserve driver results and all receiver validation.

        def commit(self):
            commit_calls.append("commit_entered")  # Count even a failing attempt.
            self.connection.commit()  # Preserve actual behavior if the gate regresses.
            phases.append("commit_returned")  # Any commit invalidates this proof.

        def rollback(self):
            self.connection.rollback()  # Let the real receiver undo both INSERTs.
            status = self.connection.info.transaction_status  # Actual driver evidence.
            rollback_statuses.append(status)  # Preserve state before connection close.
            assert status == psycopg.pq.TransactionStatus.IDLE  # Rollback completed.
            phases.append("rollback_returned")  # Record only confirmed real cleanup.

        def close(self):
            self.connection.close()  # Complete the actual resource cleanup first.
            assert self.connection.closed  # Inspect real driver state, not a label.
            phases.append(
                "close_returned"
            )  # Cleanup must close the rolled-back writer.

    def pair_connect(conninfo, **kwargs):
        """Observe only the real policy/binding writer connection during delivery."""
        assert conninfo == audit_writer  # Reject interception of another role.
        phases.append("connection_opening")  # Count attempts without credentials.
        connection = real_connect(conninfo, **kwargs)  # Retain receiver time limits.
        owned_connections.append(connection)  # Inspect actual closed state afterward.
        return RollbackObservedConnection(connection)  # Inject before commit only.

    def observed_pair(policy_event, request_binding):
        """Count each delivery entry before delegating to the existing pair receiver."""
        pair_entries.append(policy_event["event_id"])  # Count failed attempts too.
        return receiver(policy_event, request_binding)  # Use actual transactional SQL.

    binding_acknowledged = False  # A failed pair transaction cannot acknowledge.
    binding_failure = None  # Preserve the original delivery error separately.
    with monkeypatch.context() as injected:  # Patch only the actual pair delivery.
        injected.setattr(binding_module.psycopg, "connect", pair_connect)
        try:  # Do not retry the receiver after the pre-commit application fault.
            assert observed_pair(policy, binding) is None  # Require full normal return.
        except psycopg.OperationalError as failure:  # Retain the original error object.
            assert failure is injected_failure  # Reject an unrelated database failure.
            binding_failure = failure  # Preserve the original pre-commit rejection.
        else:  # Only normal completion through close can acknowledge the pair.
            binding_acknowledged = True  # Never set by independent inspection.
    expected_phases = [  # Require both INSERTs followed by real rollback and close.
        "connection_opening",  # One actual writer connection.
        "policy_insert_returned",  # The parent INSERT really completed.
        "binding_insert_returned",  # Its linked binding INSERT really completed.
        "rollback_returned",  # The receiver undid both uncommitted INSERTs.
        "close_returned",  # Real close completed during failure cleanup.
    ]
    assert phases == expected_phases  # Require cleanup with no commit or retry.
    assert commit_calls == []  # The receiver must never attempt commit.
    assert rollback_statuses == [
        psycopg.pq.TransactionStatus.IDLE
    ]  # One real rollback.
    assert pair_entries == [policy_id]  # Exactly one failed delivery attempt.
    assert len(owned_connections) == 1  # No extra writer connection is hidden.
    assert owned_connections[0].closed  # Independently inspect actual resource closure.
    assert (
        binding_acknowledged is False
    )  # A raised receiver call is not clean delivery.
    assert binding_failure is injected_failure  # Retain the original pre-commit fault.

    def inspect_rolled_back_pair():
        """Inspect rollback without recreating records or claiming approval."""
        assert observed(reader, approval_id) == unused  # Approval remains unconsumed.
        with proof_connection(audit_reader) as connection:  # Separate read-only role.
            connection.row_factory = (
                dict_row  # Preserve the established reader query shape.
            )
            assert (
                connection.execute(  # No policy row may survive confirmed rollback.
                    "SELECT * FROM gateway_audit.policy_decisions WHERE event_id = %s",
                    (policy_id,),  # Inspect only the original policy identity.
                ).fetchall()
                == []
            )  # Real rollback removed the uncommitted policy.
            assert (
                connection.execute(  # No linked binding may survive confirmed rollback.
                    "SELECT * FROM gateway_audit.request_bindings "  # All saved fields.
                    "WHERE policy_event_id = %s",  # Keep the same policy reference.
                    (
                        policy_id,
                    ),  # No replacement identity is allowed after uncertainty.
                ).fetchall()
                == []
            )  # No manual deletion supplies this evidence.
            assert (
                connection.execute(  # Include both start and terminal event types.
                    "SELECT * FROM gateway_audit.execution_events "  # All statuses.
                    "WHERE execution_id = %s",  # Inspect the stopped attempt only.
                    (str(execution_id),),  # No substitute execution is introduced.
                ).fetchall()
                == []
            )  # A failed pair write must not release execution events.

    inspect_rolled_back_pair()  # Read real state after restoring the shared driver.
    consumption_entries = []  # Count helper entry independently of acknowledgement.
    consumption_connections = []  # Count writer connections before helper entry.
    start_entries = []  # Detect accidental start delivery even if it later fails.
    start_connections = []  # Observe actual start-writer connection attempts too.

    def downstream_connect(conninfo, **kwargs):
        """Separate downstream writer activity from earlier setup and reader queries."""
        if conninfo == writer:  # The consumption role must not open a connection.
            consumption_connections.append("connection_opening")  # No credentials.
        else:  # Only a start-writer connection belongs in this scoped observation.
            assert conninfo == audit_writer  # Reader access stays outside the patch.
            start_connections.append("connection_opening")  # Count even failed opens.
        return real_connect(conninfo, **kwargs)  # Preserve actual bounded SQL behavior.

    def observed_claim(connection):
        """Record consumption-helper entry before delegating to its real transaction."""
        consumption_entries.append(approval_id)  # Do not replace a call with a flag.
        return competing_claim(connection, approval_id, execution_id)  # No fake result.

    def observed_start(event):
        """Count actual start-receiver entry before delegating to persistence."""
        start_entries.append(event["event_id"])  # Count even failed receiver calls.
        return start_receiver(event)  # Use the existing real execution receiver.

    consumption_acknowledged = False  # The first failed gate must leave this unset.
    consumption_verified = False  # No consumed pair is eligible for verification.
    with monkeypatch.context() as injected:  # Observe only the downstream claim path.
        injected.setattr(psycopg, "connect", downstream_connect)
        if binding_acknowledged:  # Failed pair delivery blocks before connection open.
            with proof_connection(writer) as connection:  # Would use the real writer.
                consumption_acknowledged = observed_claim(connection) == 1  # Real ack.
    if consumption_acknowledged:  # Verification cannot repair the failed first gate.
        assert observed(reader, approval_id) == [  # Query outside the driver patch.
            ("consumed", execution_id, execution_id, "consumed")  # Exact saved pair.
        ]
        consumption_verified = True  # Set only after actual confirmed consumption.
    with monkeypatch.context() as injected:  # Observe only the downstream start path.
        injected.setattr(psycopg, "connect", downstream_connect)
        if (  # All earlier acknowledgements must remain valid on this attempt.
            binding_acknowledged and consumption_acknowledged and consumption_verified
        ):
            assert observed_start(start) is None  # No retry or substitute candidate.
    assert consumption_entries == []  # No claim helper entered after the first failure.
    assert consumption_connections == []  # No consumption writer connection opened.
    assert start_entries == []  # No start receiver entered.
    assert start_connections == []  # No start writer connection opened.
    assert simulator_calls == []  # No synthetic handover occurred.
    inspect_rolled_back_pair()  # Reconciliation cannot recreate or retry the pair.
    assert binding_acknowledged is False  # Later reads cannot repair failed delivery.
    assert binding_failure is injected_failure  # Preserve the original exception.
    assert consumption_acknowledged is False  # No delayed claim acknowledgement.
    assert consumption_verified is False  # No diagnostic promotion to eligibility.
    assert (
        phases == expected_phases
    )  # No pair retry or additional transaction occurred.
    assert pair_entries == [policy_id]  # Retain the original single delivery identity.
    assert commit_calls == []  # Later inspection cannot cause a commit attempt.
    assert rollback_statuses == [psycopg.pq.TransactionStatus.IDLE]  # No cleanup retry.
    assert owned_connections[0].closed  # The receiver-owned connection remains closed.
    assert consumption_entries == []  # Reconciliation cannot trigger a claim.
    assert consumption_connections == []  # No late consumption connection.
    assert start_entries == []  # Reconciliation cannot release start delivery.
    assert start_connections == []  # No late start connection.
    assert simulator_calls == []  # Finish the stopped attempt with zero actual calls.


@pytest.mark.parametrize(  # Keep the matching and mismatching attempts isolated.
    "case_index,candidate_item",  # Vary candidate item against original item 1.
    [(14, 1), (15, 2)],  # Use separate seeded approvals and fixed execution identities.
    ids=["matching_item", "mismatched_item"],  # Identify which gate outcome failed.
)
def test_post_start_item_binding_comparison(
    proof_database,  # Use the existing dedicated proof writer and reader roles.
    simulator_calls,  # Observe actual simulator entries even after reconciliation.
    case_index,  # Derive separate fixed scenario identities.
    candidate_item,  # Select the structurally valid candidate, never expected context.
):
    """Compare against original saved context after start without authorizing a call."""
    writer, reader = (
        proof_database  # Keep proof-role grants separate from audit grants.
    )
    audit_writer = os.environ.get("GATEWAY_TEST_WRITER_DSN")  # Existing audit writer.
    audit_reader = os.environ.get("GATEWAY_TEST_READER_DSN")  # Existing read-only role.
    assert audit_writer and audit_reader  # Missing setup must not select another DB.
    for dsn, role in (  # Independently verify both existing audit-role connections.
        (audit_writer, "gateway_audit_writer"),  # Never use an owner for start writes.
        (audit_reader, "gateway_audit_reader"),  # Inspect without writer privileges.
    ):
        with proof_connection(dsn) as connection:  # Retain bounded SQL and lock waits.
            assert connection.execute(  # Reject the wrong database or current role.
                "SELECT current_database(), current_user"  # No caller SQL is accepted.
            ).fetchone() == ("gateway_audit_test", role)  # Require the disposable DB.

    approval_id = UUID(  # Match the separately seeded row for this scenario only.
        f"30000000-0000-4000-8000-{case_index:012d}"  # Synthetic identity only.
    )
    execution_id = UUID(  # Use one execution reference across consumption and start.
        f"40000000-0000-4000-8000-{case_index:012d}"  # Never replace it after an error.
    )
    policy_id = (
        f"50000000-0000-4000-8000-{case_index:012d}"  # Link the real audit pair.
    )
    start_id = f"60000000-0000-4000-8000-{case_index:012d}"  # One original start event.
    snapshot = capture_request_snapshot(  # Retain immutable fixed request context.
        {  # This is synthetic fixture input, not a human approval request.
            "tool": "fixture_store",  # Only the existing practice tool is selected.
            "operation": "READ_ITEM",  # No operational write or external tool call.
            "arguments": {"item_id": 1},  # Bind the same fixed item throughout.
        },
        principal_id="reliability-reader",  # No human authentication.
    )
    decision = evaluate_request(  # Reuse the existing policy rather than forge ALLOW.
        snapshot.to_policy_request(),  # Evaluate the captured request values only.
        principal_id=snapshot.principal_id,  # Preserve the separately supplied caller.
    )
    assert decision["decision"] == "ALLOW"  # A denial must stop before persistence.
    policy = build_audit_event(  # Use the checked non-executing policy event contract.
        decision,  # Preserve the actual policy result and its not_executed status.
        principal_id=snapshot.principal_id,  # Correlate policy and binding context.
        event_id=policy_id,  # Keep the scenario's exact policy-event reference.
        occurred_at="2026-01-01T00:00:00Z",  # Synthetic time only.
    )
    binding = build_request_binding(  # Use the existing fixed binding contract.
        policy_event_id=policy_id,  # Link the binding to the real saved policy event.
        principal_id=snapshot.principal_id,  # Keep the captured caller unchanged.
        tool=snapshot.tool,  # Match the fixed request's tool.
        operation=snapshot.operation,  # Match the fixed read operation.
        item_id=snapshot.item_id,  # Preserve the exact captured practice item.
    )
    pair_result = create_postgresql_binding_receiver(audit_writer)(policy, binding)
    # Normal receiver return includes commit and close of the saved pair.
    binding_acknowledged = pair_result is None  # Set only from normal completion.
    assert (
        binding_acknowledged is True
    )  # Setup failure cannot become mismatch evidence.

    original_policy = dict(policy)  # Preserve expected policy values before comparison.
    original_binding = dict(binding)  # Do not derive expected data from the candidate.
    original_context = (  # Retain immutable values captured before candidate creation.
        snapshot.principal_id,  # Original separately supplied synthetic principal.
        snapshot.tool,  # Original practice tool.
        snapshot.operation,  # Original read operation.
        snapshot.item_id,  # Original item 1, independently of the parameter candidate.
    )
    with proof_connection(writer) as connection:  # Retain bounded actual consumption.
        changed = competing_claim(connection, approval_id, execution_id)  # Commit pair.
    consumption_acknowledged = (
        changed == 1
    )  # Only a normal winning return confirms use.
    assert consumption_acknowledged is True  # Rejection is a setup failure here.
    committed = [("consumed", execution_id, execution_id, "consumed")]  # Exact pair.
    consumption_verified = observed(reader, approval_id) == committed  # Real reader.
    assert (
        consumption_verified is True
    )  # Reader/setup failure cannot count as mismatch.
    start = build_execution_event(  # Use the original attempt's checked start schema.
        event_id=start_id,  # Keep one original start identity throughout.
        execution_id=str(execution_id),  # Match both verified consumption references.
        policy_event_id=policy_id,  # Match the acknowledged original policy/binding.
        occurred_at="2026-01-01T00:00:01Z",  # Fixed fixture time, not trusted UTC.
        principal_id=snapshot.principal_id,  # Retain the captured caller.
        tool=snapshot.tool,  # Retain the captured practice tool.
        operation=snapshot.operation,  # Retain the captured read operation.
        status="started",  # Persist intent only; no completed result is fabricated.
        reason_code="SIMULATION_STARTED",  # Use the existing reason contract.
    )
    original_start = dict(start)  # Preserve the expected original start before checks.

    def inspect_context(expected_starts):
        """Require exact saved context through independent readers without repair."""
        assert observed(reader, approval_id) == committed  # Keep both consumed IDs.
        with proof_connection(audit_reader) as connection:  # Separate read-only role.
            connection.row_factory = dict_row  # Compare every saved event field.
            policies = connection.execute(  # Use the original policy identity only.
                "SELECT * FROM gateway_audit.policy_decisions WHERE event_id = %s",
                (policy_id,),  # The candidate cannot choose expected policy evidence.
            ).fetchall()
            bindings = connection.execute(  # Independently retrieve the actual binding.
                "SELECT * FROM gateway_audit.request_bindings "  # Complete saved row.
                "WHERE policy_event_id = %s",  # Correlate with original policy.
                (policy_id,),  # Never replace the policy reference after rejection.
            ).fetchall()
            events = connection.execute(  # Detect any duplicate or terminal event.
                "SELECT * FROM gateway_audit.execution_events WHERE execution_id = %s",
                (str(execution_id),),  # Match the same active attempt as consumption.
            ).fetchall()
        assert policies == [original_policy]  # Keep the saved ALLOW and policy version.
        assert bindings == [original_binding]  # Missing/wrong setup must fail directly.
        assert events == expected_starts  # Require no extra start or terminal event.
        return bindings[0]  # Return real inspected data, not a fabricated expectation.

    inspect_context([])  # Confirm saved prerequisites and no existing start.
    receiver = start_module.create_postgresql_execution_receiver(audit_writer)
    # Configure the actual receiver without opening its connection yet.
    start_entries = []  # Count actual calls independently of acknowledgement flags.

    def observed_start(event):
        """Observe start entry while retaining actual PostgreSQL persistence."""
        start_entries.append(event["event_id"])  # Count even a failing receiver call.
        return receiver(event)  # Normal return must include actual commit and close.

    assert binding_acknowledged and consumption_acknowledged and consumption_verified
    # Require every earlier gate before the single actual start delivery.
    start_result = observed_start(start)  # No retry, alternative event, or invocation.
    start_acknowledged = start_result is None  # Set only after normal receiver return.
    assert start_acknowledged is True  # Unacknowledged start is a setup failure.
    assert start_entries == [start_id]  # Exactly one start delivery on this attempt.
    saved_binding = inspect_context([original_start])  # Actual post-start read.
    expected_context = (  # Establish expected request values from the inspected row.
        saved_binding["principal_id"],  # Independently saved original principal.
        saved_binding["tool"],  # Independently saved original tool.
        saved_binding["operation"],  # Independently saved original operation.
        saved_binding[
            "item_id"
        ],  # Independently saved original item, not the candidate.
    )
    assert expected_context == original_context  # Corroborate the immutable snapshot.
    assert saved_binding["policy_event_id"] == original_start["policy_event_id"]
    # The complete saved start already matches the active consumption execution ID.
    assert simulator_calls == []  # Acknowledged start still grants no invocation.
    candidate_request = {  # Build a separate candidate only after original capture.
        "tool": "fixture_store",  # Keep the supported tool independently specified.
        "operation": "READ_ITEM",  # Keep the supported read operation.
        "arguments": {"item_id": candidate_item},  # Item 2 remains valid but different.
    }
    candidate = (
        capture_request_snapshot(  # Validate structural input before comparison.
            candidate_request,  # Do not mutate the original snapshot or saved binding.
            principal_id="reliability-reader",  # Synthetic context, not human identity.
        )
    )
    candidate_decision = (
        evaluate_request(  # Show why ALLOW alone cannot prove agreement.
            candidate.to_policy_request(),  # Evaluate the actual candidate item.
            principal_id=candidate.principal_id,  # Use the validated candidate context.
        )
    )
    assert candidate_decision["decision"] == "ALLOW"  # Both item cases pass policy.
    assert candidate_decision["execution_status"] == "not_executed"  # No authority.
    candidate_binding = build_request_binding(  # Apply the existing binding validator.
        policy_event_id=policy_id,  # This candidate cannot replace the original policy.
        principal_id=candidate.principal_id,  # Compare the actual candidate principal.
        tool=candidate.tool,  # Compare the actual candidate tool.
        operation=candidate.operation,  # Compare the actual candidate operation.
        item_id=candidate.item_id,  # Do not repair item 2 into item 1.
    )
    candidate_before = dict(
        candidate_binding
    )  # Detect mutation of the checked candidate.
    candidate_context = (  # Keep claimed values distinct from expected saved values.
        candidate.principal_id,  # Candidate principal.
        candidate.tool,  # Candidate tool.
        candidate.operation,  # Candidate operation.
        candidate.item_id,  # Candidate item 1 or 2, never used as expected item.
    )
    comparison_passed = False  # A match reports only this test-owned comparison.
    comparison_failure = None  # Keep explicit rejection separate from setup errors.
    comparison_observations = []  # Detect re-evaluation or repair after rejection.
    comparison_observations.append("compared")  # Exactly one post-start comparison.
    try:  # Catch only the intended comparison; real reader/setup checks are outside.
        if not (  # Require both validated full binding and original snapshot agreement.
            candidate_binding == saved_binding and candidate_context == original_context
        ):  # Reject disagreement without pytest adding compared values to the message.
            raise AssertionError("POST_START_REQUEST_MISMATCH")  # Fixed rejection.
    except AssertionError as failure:  # Preserve the actual comparison rejection.
        comparison_failure = failure  # Later inspection must not replace this outcome.
    else:  # Matching only this comparison cannot grant execution permission.
        comparison_passed = True  # There is no simulator invocation branch here.
    assert comparison_passed is (candidate_item == 1)  # Independent expected outcome.
    if candidate_item == 2:  # Missing rejection must fail the mismatched control.
        assert type(comparison_failure) is AssertionError  # Require actual rejection.
        assert str(comparison_failure) == "POST_START_REQUEST_MISMATCH"  # Exact cause.
    else:  # The matching control must pass without an unrelated swallowed failure.
        assert comparison_failure is None  # Genuine comparison success only.
    original_failure = comparison_failure  # Retain identity through reconciliation.
    assert simulator_calls == []  # Neither matching nor mismatch may invoke.
    assert inspect_context([original_start]) == original_binding  # Preserve real rows.
    with proof_connection(writer) as later_writer:  # Probe spent status, never resume.
        assert claim(later_writer, approval_id, SECOND_EXECUTION) == 0  # No reuse.
    assert inspect_context([original_start]) == original_binding  # No terminal event.
    assert binding_acknowledged and consumption_acknowledged and consumption_verified
    # Failed comparison cannot rewrite successful prerequisite acknowledgements.
    assert start_acknowledged is True  # Later reads neither repair nor erase delivery.
    assert start_entries == [start_id]  # No replacement start or delivery retry.
    assert comparison_passed is (candidate_item == 1)  # No diagnostic promotion.
    assert comparison_failure is original_failure  # Keep original mismatch evidence.
    assert comparison_observations == ["compared"]  # No comparison retry or resume.
    assert candidate_binding == candidate_before  # Candidate values are not repaired.
    assert candidate_request == {  # Preserve the original candidate input as well.
        "tool": "fixture_store",  # No tool substitution.
        "operation": "READ_ITEM",  # No operation substitution.
        "arguments": {"item_id": candidate_item},  # Item 2 must remain item 2.
    }
    assert (  # Original immutable request context is unchanged after inspection.
        snapshot.principal_id,
        snapshot.tool,
        snapshot.operation,
        snapshot.item_id,
    ) == original_context
    assert policy == original_policy and binding == original_binding  # No rewriting.
    assert start == original_start  # Keep the original policy/execution/event IDs.
    assert simulator_calls == []  # End both cases before invocation or terminal audit.


@pytest.mark.parametrize(  # Isolate rejected and single-result controls by approval.
    (
        "case_index,result_count,candidate_item,expected_error,"
        "expected_match,final_policy_outcome"
    ),
    [
        (16, 0, 1, "POST_START_BINDING_MISSING", False, None),  # Missing result.
        (22, 2, 1, "POST_START_BINDING_AMBIGUOUS", False, None),  # Ambiguous result.
        (23, 1, 1, None, True, None),  # Compare matching item only.
        (24, 1, 2, None, False, None),  # A singleton does not imply the item matches.
        (25, 1, 1, None, True, "deny"),  # Matching binding meets a fresh policy DENY.
        (26, 1, 1, None, True, "exception"),  # Evaluator fails after match.
        (27, 1, 1, None, True, "allow"),  # Permit one synthetic invocation.
        (28, 1, 1, None, True, "allow_lost_ack"),  # Commit, then lose receipt.
        (29, 1, 1, None, True, "allow_rollback"),  # Undo completion after INSERT.
        (30, 1, 1, None, True, "allow_close"),  # Commit and close, then report error.
    ],
)
def test_post_start_binding_result_cardinality(
    case_index,  # Select a separately seeded ticket for each delivered result count.
    result_count,  # Deliver zero, one, or two copies without changing storage.
    candidate_item,  # Vary the candidate independently of the original saved item 1.
    expected_error,  # Retain exact rejection categories or normal cardinality return.
    expected_match,  # Distinguish reaching comparison from comparing equal.
    final_policy_outcome,  # Choose the final evaluator outcome after a match.
    proof_database,  # Use the existing dedicated proof writer and reader roles.
    simulator_calls,  # Observe actual simulator entries even after reconciliation.
    monkeypatch,  # Scope the wrapper to completion delivery.
):
    """Require exactly one delivered binding before selecting or checking a record."""
    writer, reader = (
        proof_database  # Keep proof-role grants separate from audit grants.
    )
    audit_writer = os.environ.get("GATEWAY_TEST_WRITER_DSN")  # Existing audit writer.
    audit_reader = os.environ.get("GATEWAY_TEST_READER_DSN")  # Existing read-only role.
    assert audit_writer and audit_reader  # Missing setup must not select another DB.
    for dsn, role in (  # Independently verify both existing audit-role connections.
        (audit_writer, "gateway_audit_writer"),  # Never use an owner for start writes.
        (audit_reader, "gateway_audit_reader"),  # Inspect without writer privileges.
    ):
        with proof_connection(dsn) as connection:  # Retain bounded SQL and lock waits.
            assert connection.execute(  # Reject the wrong database or current role.
                "SELECT current_database(), current_user"  # No caller SQL is accepted.
            ).fetchone() == ("gateway_audit_test", role)  # Require the disposable DB.

    approval_id = UUID(  # Match the separately seeded row for this scenario only.
        f"30000000-0000-4000-8000-{case_index:012d}"  # Synthetic identity only.
    )
    execution_id = UUID(  # Use one execution reference across consumption and start.
        f"40000000-0000-4000-8000-{case_index:012d}"  # Never replace it after an error.
    )
    policy_id = (
        f"50000000-0000-4000-8000-{case_index:012d}"  # Link the real audit pair.
    )
    start_id = f"60000000-0000-4000-8000-{case_index:012d}"  # One original start event.
    snapshot = capture_request_snapshot(  # Retain immutable fixed request context.
        {  # This is synthetic fixture input, not a human approval request.
            "tool": "fixture_store",  # Only the existing practice tool is selected.
            "operation": "READ_ITEM",  # No operational write or external tool call.
            "arguments": {"item_id": 1},  # Bind the same fixed item throughout.
        },
        principal_id="reliability-reader",  # No human authentication.
    )
    decision = evaluate_request(  # Reuse the existing policy rather than forge ALLOW.
        snapshot.to_policy_request(),  # Evaluate the captured request values only.
        principal_id=snapshot.principal_id,  # Preserve the separately supplied caller.
    )
    assert decision["decision"] == "ALLOW"  # A denial must stop before persistence.
    policy = build_audit_event(  # Use the checked non-executing policy event contract.
        decision,  # Preserve the actual policy result and its not_executed status.
        principal_id=snapshot.principal_id,  # Correlate policy and binding context.
        event_id=policy_id,  # Keep the scenario's exact policy-event reference.
        occurred_at="2026-01-01T00:00:00Z",  # Synthetic time only.
    )
    binding = build_request_binding(  # Use the existing fixed binding contract.
        policy_event_id=policy_id,  # Link the binding to the real saved policy event.
        principal_id=snapshot.principal_id,  # Keep the captured caller unchanged.
        tool=snapshot.tool,  # Match the fixed request's tool.
        operation=snapshot.operation,  # Match the fixed read operation.
        item_id=snapshot.item_id,  # Preserve the exact captured practice item.
    )
    pair_result = create_postgresql_binding_receiver(audit_writer)(policy, binding)
    # Normal receiver return includes commit and close of the saved pair.
    binding_acknowledged = pair_result is None  # Set only from normal completion.
    assert (
        binding_acknowledged is True
    )  # Setup failure cannot become mismatch evidence.

    original_policy = dict(policy)  # Preserve expected policy values before comparison.
    original_binding = dict(binding)  # Do not derive expected data from the candidate.
    original_context = (  # Retain immutable values captured before candidate creation.
        snapshot.principal_id,  # Original separately supplied synthetic principal.
        snapshot.tool,  # Original practice tool.
        snapshot.operation,  # Original read operation.
        snapshot.item_id,  # Original item 1, independently of the parameter candidate.
    )
    with proof_connection(writer) as connection:  # Retain bounded actual consumption.
        changed = competing_claim(connection, approval_id, execution_id)  # Commit pair.
    consumption_acknowledged = (
        changed == 1
    )  # Only a normal winning return confirms use.
    assert consumption_acknowledged is True  # Rejection is a setup failure here.
    committed = [("consumed", execution_id, execution_id, "consumed")]  # Exact pair.
    consumption_verified = observed(reader, approval_id) == committed  # Real reader.
    assert (
        consumption_verified is True
    )  # Reader/setup failure cannot count as mismatch.
    start = build_execution_event(  # Use the original attempt's checked start schema.
        event_id=start_id,  # Keep one original start identity throughout.
        execution_id=str(execution_id),  # Match both verified consumption references.
        policy_event_id=policy_id,  # Match the acknowledged original policy/binding.
        occurred_at="2026-01-01T00:00:01Z",  # Fixed fixture time, not trusted UTC.
        principal_id=snapshot.principal_id,  # Retain the captured caller.
        tool=snapshot.tool,  # Retain the captured practice tool.
        operation=snapshot.operation,  # Retain the captured read operation.
        status="started",  # Persist intent only; no completed result is fabricated.
        reason_code="SIMULATION_STARTED",  # Use the existing reason contract.
    )
    original_start = dict(start)  # Preserve the expected original start before checks.

    def inspect_context(expected_starts):
        """Require exact saved context through independent readers without repair."""
        assert observed(reader, approval_id) == committed  # Keep both consumed IDs.
        with proof_connection(audit_reader) as connection:  # Separate read-only role.
            connection.row_factory = dict_row  # Compare every saved event field.
            policies = connection.execute(  # Use the original policy identity only.
                "SELECT * FROM gateway_audit.policy_decisions WHERE event_id = %s",
                (policy_id,),  # The candidate cannot choose expected policy evidence.
            ).fetchall()
            bindings = connection.execute(  # Independently retrieve the actual binding.
                "SELECT * FROM gateway_audit.request_bindings "  # Complete saved row.
                "WHERE policy_event_id = %s",  # Correlate with original policy.
                (policy_id,),  # Never replace the policy reference after rejection.
            ).fetchall()
            events = connection.execute(  # Detect any duplicate or terminal event.
                "SELECT * FROM gateway_audit.execution_events WHERE execution_id = %s",
                (str(execution_id),),  # Match the same active attempt as consumption.
            ).fetchall()
        assert policies == [original_policy]  # Keep the saved ALLOW and policy version.
        assert bindings == [original_binding]  # Missing/wrong setup must fail directly.
        # Compare exact rows without relying on PostgreSQL return order.
        assert sorted(events, key=lambda row: row["event_id"]) == sorted(
            expected_starts, key=lambda row: row["event_id"]
        )
        return bindings[0]  # Return real inspected data, not a fabricated expectation.

    inspect_context([])  # Confirm saved prerequisites and no existing start.
    receiver = start_module.create_postgresql_execution_receiver(audit_writer)
    # Configure the actual receiver without opening its connection yet.
    start_entries = []  # Count actual calls independently of acknowledgement flags.

    def observed_start(event):
        """Observe start entry while retaining actual PostgreSQL persistence."""
        start_entries.append(event["event_id"])  # Count even a failing receiver call.
        return receiver(event)  # Normal return must include actual commit and close.

    assert binding_acknowledged and consumption_acknowledged and consumption_verified
    # Require every earlier gate before the single actual start delivery.
    start_result = observed_start(start)  # No retry, alternative event, or invocation.
    start_acknowledged = start_result is None  # Set only after normal receiver return.
    assert start_acknowledged is True  # Unacknowledged start is a setup failure.
    assert start_entries == [start_id]  # Exactly one start delivery on this attempt.
    assert inspect_context([original_start]) == original_binding  # Real rows exist.
    candidate_request = {  # Candidate claims cannot replace saved evidence.
        "tool": "fixture_store",  # Use the supported synthetic tool.
        "operation": "READ_ITEM",  # Retain the original operation.
        "arguments": {"item_id": candidate_item},  # Keep the saved binding at item 1.
    }
    candidate = capture_request_snapshot(  # Validate without granting authority.
        candidate_request,  # Keep candidate input separate from expected saved context.
        principal_id="reliability-reader",  # Synthetic principal only.
    )
    candidate_decision = evaluate_request(  # Permission cannot fill a lookup gap.
        candidate.to_policy_request(),  # Evaluate this candidate, including item 2.
        principal_id=candidate.principal_id,  # Keep the validated fixture principal.
    )
    assert candidate_decision["decision"] == "ALLOW"  # Permission is insufficient.
    assert candidate_decision["execution_status"] == "not_executed"  # No execution.
    candidate_binding = build_request_binding(  # Retain existing structural validation.
        policy_event_id=policy_id,  # Link to the original acknowledged policy.
        principal_id=candidate.principal_id,  # Do not borrow expected values.
        tool=candidate.tool,  # Preserve the proposed tool.
        operation=candidate.operation,  # Preserve the proposed operation.
        item_id=candidate.item_id,  # Keep candidate values separate from saved context.
    )
    candidate_before = dict(candidate_binding)  # Detect repair or substitution.
    lookup_entries = []  # Count only the processing lookup, not diagnostic reads.
    gate_trace = []  # Independently require the actual order of processing entries.
    phases = []  # Require the real read and normal close before result substitution.
    real_results = []  # Keep actual saved evidence separate from delivered copies.
    lookup_connections = []  # Independently verify normal connection closure.

    def substituted_binding_lookup():
        """Read and close normally, then deliver synthetic result cardinality."""
        gate_trace.append("lookup")  # Lookup must precede every processing gate.
        lookup_entries.append(policy_id)  # Never choose a candidate-supplied lookup ID.
        lookup_connection = proof_connection(audit_reader)  # Existing bounded reader.
        lookup_connections.append(lookup_connection)  # Preserve the real handle.
        with (
            lookup_connection as connection
        ):  # Let real query and close errors surface.
            connection.row_factory = dict_row  # Inspect the complete real saved row.
            rows = connection.execute(  # Query before any synthetic substitution.
                "SELECT * FROM gateway_audit.request_bindings "  # No storage mutation.
                "WHERE policy_event_id = %s",  # Keep original policy linkage.
                (policy_id,),  # Candidate input cannot choose expected evidence.
            ).fetchall()
            assert rows == [original_binding]  # Invalid setup must fail separately.
            real_results.append(rows)  # Preserve the original single-result read.
            phases.append("read_verified")  # Actual read succeeded before close.
        assert (
            lookup_connection.closed
        )  # Close failure cannot become cardinality proof.
        phases.append("connection_closed")  # Only normal close permits substitution.
        delivered = [
            dict(rows[0]) for _ in range(result_count)
        ]  # Separate copies only.
        phases.append("result_substituted")  # Never insert duplicates into PostgreSQL.
        return delivered  # Preserve the selected scenario shape without deduplication.

    delivered_bindings = substituted_binding_lookup()  # Read errors stay outside catch.
    delivered_before = [
        dict(record) for record in delivered_bindings
    ]  # Value evidence.
    delivered_objects = tuple(delivered_bindings)  # Preserve each separate object too.
    assert len(delivered_bindings) == result_count  # Confirm the actual injected shape.
    assert delivered_bindings == [original_binding] * result_count  # Both copies match.
    if result_count == 2:  # Matching values must not justify first-record selection.
        assert delivered_bindings[0] is not delivered_bindings[1]  # No shared alias.
        assert all(record is not real_results[0][0] for record in delivered_bindings)
        # The original query record remains separate from either delivered copy.
    cardinality_entries = []  # Count checks independently of the expected error value.
    selection_entries = []  # Make any premature first-record selection observable.
    validation_entries = []  # Observe real delivered-record validator entry.
    reference_entries = []  # Observe actual policy-reference alignment entry.
    comparison_entries = []  # Observe item equality before it is evaluated.
    comparison_passed = False  # No selected binding can establish a match yet.
    binding_failure = None  # Keep missing and ambiguous rejections distinct.
    checked_binding = None  # No validated delivered record exists before the gate.

    def check_cardinality():
        """Reject absence or ambiguity before accessing an individual result."""
        gate_trace.append("cardinality")  # Count ordering even for rejection.
        cardinality_entries.append("checked")  # Exactly one gate entry, no retry.
        if len(delivered_bindings) == 0:  # Retain the existing empty-result outcome.
            raise LookupError("POST_START_BINDING_MISSING")  # Never invent evidence.
        if len(delivered_bindings) != 1:  # Matching duplicates remain ambiguous.
            raise LookupError("POST_START_BINDING_AMBIGUOUS")  # Never deduplicate.

    def validate_delivered(record):
        """Observe and delegate any downstream call to the unchanged validator."""
        gate_trace.append("validation")  # Require selection before real validation.
        validation_entries.append("validated")  # Observe the unchanged validator entry.
        assert record is delivered_bindings[0]  # No candidate or diagnostic fallback.
        return validate_request_binding(record)  # Real validation, no fabricated pass.

    def align_reference(record):
        """Observe downstream reference alignment against original policy evidence."""
        gate_trace.append("reference")  # Format validation must already have passed.
        reference_entries.append("checked")  # Zero entries after cardinality rejection.
        assert record is checked_binding  # Align the actual returned validated copy.
        if record["policy_event_id"] != original_policy["event_id"]:
            raise LookupError("POST_START_POLICY_REFERENCE_MISMATCH")  # Separate gate.

    try:  # Catch only the cardinality check, never read, close, or later errors.
        check_cardinality()  # No record selection or downstream validation here.
    except LookupError as failure:  # Preserve the actual cardinality rejection.
        binding_failure = failure  # Later diagnostics cannot relabel or repair it.
    else:  # Only successful cardinality allows real downstream processing.
        gate_trace.append("selection")  # Observe before indexing the delivered record.
        selection_entries.append("selected")  # Observe before indexing the first row.
        checked_binding = validate_delivered(delivered_bindings[0])  # Never fallback.
        align_reference(checked_binding)  # Match original policy before item equality.
        gate_trace.append("comparison")  # Reference alignment must finish first.
        comparison_entries.append("compared")  # Observe even a false comparison.
        comparison_passed = candidate_binding["item_id"] == checked_binding["item_id"]
        # A valid item 2 must produce False here, never a fabricated comparison pass.
    assert cardinality_entries == ["checked"]  # Exactly one gate entry for all cases.
    if result_count == 1:  # Require genuine singleton progression through every stage.
        assert expected_error is None and binding_failure is None  # No hidden error.
        assert selection_entries == ["selected"]  # Select the sole delivered record.
        assert validation_entries == ["validated"]  # Real validator delegated once.
        assert reference_entries == ["checked"]  # Compare original policy linkage once.
        assert comparison_entries == ["compared"]  # Actual equality evaluated once.
        assert type(comparison_passed) is bool  # Do not accept a truthy status marker.
        assert comparison_passed is expected_match  # Item 1 matches; item 2 does not.
        assert checked_binding == original_binding  # Candidate cannot replace evidence.
        assert checked_binding is not delivered_bindings[0]  # Real validator copies.
        assert checked_binding is not candidate_binding  # No candidate substitution.
        assert checked_binding["policy_event_id"] == original_policy["event_id"]
        assert checked_binding["policy_event_id"] == original_start["policy_event_id"]
        # The original acknowledged policy and start independently retain linkage.
        assert type(checked_binding["item_id"]) is int  # Keep saved item typing strict.
        assert checked_binding["item_id"] == 1  # Never repair it to the candidate item.
        expected_trace = [  # Require the order of actual observed processing entries.
            "lookup",
            "cardinality",
            "selection",
            "validation",
            "reference",
            "comparison",
        ]
    else:  # Preserve the explicit zero- and two-result rejection assertions.
        assert type(binding_failure) is LookupError  # No arbitrary failure may pass.
        assert str(binding_failure) == expected_error  # Exact missing/ambiguous cause.
        assert selection_entries == validation_entries == reference_entries == []
        # Reject before selecting, validating, or aligning any delivered record.
        assert comparison_entries == [] and comparison_passed is False  # Never compare.
        assert checked_binding is None  # Rejection cannot produce checked evidence.
        expected_trace = ["lookup", "cardinality"]  # No downstream stage is allowed.
    assert gate_trace == expected_trace  # Detect reordered or repeated stage entries.
    final_policy_entries = []  # Observe each final evaluation request independently.

    class FinalPolicyEvaluationError(RuntimeError):
        """Identify the injected evaluator fault independently of policy denial."""

    evaluator_fault = FinalPolicyEvaluationError("Injected evaluator failure")

    class CompletionAcknowledgementLost(RuntimeError):
        """Represent the injected loss after normal receiver return."""

    acknowledgement_fault = CompletionAcknowledgementLost(
        "Injected loss of completion acknowledgement"
    )
    completion_entries = []  # Count actual delivery attempts.
    completion_committed = []  # Count normal receiver returns.

    def evaluate_final_policy(request, *, principal_id):
        """Simulate the selected result for the same captured request."""
        gate_trace.append("final_policy")  # Record entry after the binding comparison.
        final_policy_entries.append((request, principal_id))  # Capture evaluated input.
        assert request == snapshot.to_policy_request()  # Recheck the original request.
        assert principal_id == snapshot.principal_id  # Keep the original principal.
        assert simulator_calls == []  # Evaluation must precede invocation.
        if final_policy_outcome == "exception":
            raise evaluator_fault  # Fail before delivering a decision.
        if final_policy_outcome in (
            "allow",
            "allow_lost_ack",
            "allow_rollback",
            "allow_close",
        ):
            return dict(decision)  # Deliver ALLOW through the final evaluator.
        return {
            "decision": "DENY",  # Deliberate test response at the policy boundary.
            "reason_code": "NOT_AUTHORIZED",  # Use the existing policy result contract.
            "policy_version": decision["policy_version"],  # Isolate decision changes.
            "execution_status": "not_executed",  # Evaluation has no tool effects.
        }

    expected_events = [original_start]  # Start is the only event before dispatch.

    rollback_fault = RuntimeError("Injected completion pre-commit failure")
    rollback_phases = []  # Record actual database operations.
    rollback_connections = []  # Inspect the receiver-owned connection.
    real_connect = psycopg.connect  # Restore ordinary reads after delivery.

    class CompletionRollbackConnection:
        """Observe real INSERT, rollback, and close before commit."""

        def __init__(self, connection):
            self.connection = connection

        @property
        def isolation_level(self):
            return self.connection.isolation_level

        @isolation_level.setter
        def isolation_level(self, value):
            self.connection.isolation_level = value

        def execute(self, statement, params=None):
            result = self.connection.execute(statement, params)
            if statement == start_module._INSERT:
                assert params[9] == "completed"
                assert self.connection.info.transaction_status == (
                    psycopg.pq.TransactionStatus.INTRANS
                )
                rollback_phases.append("insert_returned")
                raise rollback_fault  # The INSERT succeeded, but commit has not run.
            return result

        def commit(self):
            rollback_phases.append("commit_entered")  # Any commit fails this proof.
            self.connection.commit()

        def rollback(self):
            self.connection.rollback()
            assert self.connection.info.transaction_status == (
                psycopg.pq.TransactionStatus.IDLE
            )
            rollback_phases.append("rollback_returned")

        def close(self):
            self.connection.close()
            assert self.connection.closed
            rollback_phases.append("close_returned")

    def completion_connect(conninfo, **kwargs):
        assert conninfo == audit_writer  # Wrap only the completion writer.
        connection = real_connect(conninfo, **kwargs)
        rollback_connections.append(connection)
        rollback_phases.append("connected")
        return CompletionRollbackConnection(connection)

    close_fault = RuntimeError("Injected completion close-report failure")
    close_phases = []  # Observe real database operations in order.
    close_connections = []  # Inspect actual receiver-owned resource state.
    completion_candidates = []  # Preserve the attempted completion before delivery.

    class CompletionCloseConnection(CompletionRollbackConnection):
        """Reuse connection settings while observing successful commit and close."""

        def execute(self, statement, params=None):
            result = self.connection.execute(statement, params)
            if statement == start_module._INSERT:
                assert params[9] == "completed"
                assert self.connection.info.transaction_status == (
                    psycopg.pq.TransactionStatus.INTRANS
                )
                close_phases.append("insert_returned")
            return result

        def commit(self):
            self.connection.commit()
            assert self.connection.info.transaction_status == (
                psycopg.pq.TransactionStatus.IDLE
            )
            close_phases.append("commit_returned")

        def rollback(self):
            self.connection.rollback()
            close_phases.append("rollback_returned")  # Unexpected for this case.

        def close(self):
            self.connection.close()
            assert self.connection.closed
            close_phases.append("close_returned")
            raise close_fault  # Report failure only after real resource release.

    def close_connect(conninfo, **kwargs):
        assert conninfo == audit_writer
        connection = real_connect(conninfo, **kwargs)
        close_connections.append(connection)
        close_phases.append("connected")
        return CompletionCloseConnection(connection)

    def deliver_completion(event):
        if final_policy_outcome == "allow_rollback":
            with monkeypatch.context() as patch:
                patch.setattr(start_module.psycopg, "connect", completion_connect)
                return receiver(event)  # The real receiver owns rollback and close.
        if final_policy_outcome == "allow_close":
            with monkeypatch.context() as patch:
                patch.setattr(start_module.psycopg, "connect", close_connect)
                return receiver(event)  # Propagate the error from real close.
        return receiver(event)

    def dispatch_after_final_policy():
        """Attempt synthetic dispatch only after the final evaluator returns ALLOW."""
        final_decision = evaluate_final_policy(
            snapshot.to_policy_request(),  # Retain the captured request for recheck.
            principal_id=snapshot.principal_id,  # Retain the captured caller.
        )
        if final_decision["decision"] == "ALLOW":  # Exercise the guarded call site.
            result = fixture_simulator.simulate_read_item(snapshot.item_id)
            assert result == {
                "item_id": original_binding["item_id"],
                "label": f"Synthetic item {original_binding['item_id']}",
            }
            # An independent read must still show only the start after the return.
            assert inspect_context([original_start]) == original_binding
            completion = build_execution_event(
                event_id=f"61000000-0000-4000-8000-{case_index:012d}",
                execution_id=original_start["execution_id"],
                policy_event_id=original_policy["event_id"],
                occurred_at="2026-01-01T00:00:02Z",
                principal_id=snapshot.principal_id,
                tool=snapshot.tool,
                operation=snapshot.operation,
                status="completed",
                reason_code="SIMULATION_COMPLETED",
            )
            expected_completion = dict(completion)  # Preserve expected row contents.
            completion_candidates.append(dict(expected_completion))
            completion_entries.append(completion["event_id"])
            assert deliver_completion(completion) is None  # Require acknowledgement.
            completion_committed.append(completion["event_id"])
            expected_events.append(expected_completion)
            if final_policy_outcome == "allow_lost_ack":
                raise acknowledgement_fault  # Commit and close already succeeded.
            dispatch_outcome = "invoked"  # Record synthetic progression.
        else:
            dispatch_outcome = "blocked_by_final_policy"  # Preserve the distinct stop.
        return final_decision, dispatch_outcome  # Return only after evaluation.

    # Expect one call with the independently established saved item.
    expected_calls = (
        [original_binding["item_id"]]
        if final_policy_outcome
        in ("allow", "allow_lost_ack", "allow_rollback", "allow_close")
        else []
    )
    if final_policy_outcome is not None:
        assert comparison_passed is True  # Final evaluation requires a matching item.
        if final_policy_outcome == "exception":
            with pytest.raises(FinalPolicyEvaluationError) as evaluation_failure:
                dispatch_after_final_policy()  # Observe the raised fault.
            assert (
                evaluation_failure.value is evaluator_fault
            )  # Require the same fault.
        elif final_policy_outcome == "allow_lost_ack":
            with pytest.raises(CompletionAcknowledgementLost) as receipt_failure:
                dispatch_after_final_policy()  # Require the injected fault.
            assert receipt_failure.value is acknowledgement_fault
            assert len(expected_events) == 2  # Preserve committed completion.
        elif final_policy_outcome == "allow_rollback":
            with pytest.raises(RuntimeError) as rollback_failure:
                dispatch_after_final_policy()
            assert rollback_failure.value is rollback_fault
            assert rollback_phases == [
                "connected",
                "insert_returned",
                "rollback_returned",
                "close_returned",
            ]
            assert len(rollback_connections) == 1
            assert rollback_connections[0].closed
            assert expected_events == [original_start]  # No completion survived.
        elif final_policy_outcome == "allow_close":
            with pytest.raises(RuntimeError) as close_failure:
                dispatch_after_final_policy()
            assert close_failure.value is close_fault
            assert close_phases == [
                "connected",
                "insert_returned",
                "commit_returned",
                "close_returned",
            ]
            assert len(close_connections) == 1 and close_connections[0].closed
            assert len(completion_candidates) == 1
            expected_events.append(completion_candidates[0])
        else:
            final_decision, dispatch_outcome = dispatch_after_final_policy()
            if final_policy_outcome == "allow":
                assert final_decision["decision"] == "ALLOW"
                assert dispatch_outcome == "invoked"
                assert len(expected_events) == 2  # Require start and completion.
            else:
                assert final_decision["decision"] == "DENY"
                assert dispatch_outcome == "blocked_by_final_policy"
            saved_final_result = final_decision.copy(), dispatch_outcome
        expected_trace.append("final_policy")
        assert gate_trace == expected_trace  # Final evaluation follows comparison once.
    original_failure = binding_failure  # Diagnosis must retain the original outcome.
    original_comparison = comparison_passed  # Inspection must not recompute equality.
    original_checked = checked_binding  # No later inspection copy may replace it.
    assert simulator_calls == expected_calls  # Verify the actual simulator calls.
    expected_completion_ids = (
        [f"61000000-0000-4000-8000-{case_index:012d}"] if expected_calls else []
    )
    assert completion_entries == expected_completion_ids  # No delivery retry.
    assert completion_committed == (
        []
        if final_policy_outcome in ("allow_rollback", "allow_close")
        else expected_completion_ids
    )  # A rolled-back delivery never returns normally.
    assert inspect_context(expected_events) == original_binding  # Read committed rows.
    with proof_connection(writer) as later_writer:  # Probe spent state, not a retry.
        assert claim(later_writer, approval_id, SECOND_EXECUTION) == 0  # Reject reuse.
    assert inspect_context(expected_events) == original_binding  # Check after claim.
    assert binding_acknowledged and consumption_acknowledged and consumption_verified
    # Neither rejection nor a comparison result can undo confirmed prerequisites.
    assert start_acknowledged is True  # Preserve normal start delivery confirmation.
    assert start_entries == [start_id]  # No second start or replacement identity.
    assert lookup_entries == [policy_id]  # Reconciliation cannot retry verification.
    assert binding_failure is original_failure  # No diagnostic promotion or relabeling.
    assert cardinality_entries == ["checked"]  # Diagnosis cannot rerun this gate.
    if result_count == 1:  # Independent reads cannot rerun successful stages either.
        assert selection_entries == ["selected"] and validation_entries == ["validated"]
        assert reference_entries == ["checked"] and comparison_entries == ["compared"]
        assert comparison_passed is expected_match  # Preserve the real item outcome.
        assert checked_binding == original_binding  # No diagnostic item normalization.
    else:  # Keep both rejected cases stopped after cardinality.
        assert selection_entries == validation_entries == reference_entries == []
        assert comparison_entries == [] and comparison_passed is False  # No late match.
    assert gate_trace == expected_trace  # No processing entry during diagnosis.
    assert comparison_passed is original_comparison  # No recomputed or repaired result.
    assert checked_binding is original_checked  # Keep actual validator-result identity.
    assert (
        delivered_bindings == delivered_before
    )  # Never deduplicate or repair results.
    assert len(delivered_bindings) == result_count  # Preserve exact delivered shape.
    assert all(
        current is original
        for current, original in zip(delivered_bindings, delivered_objects, strict=True)
    )  # No diagnostic copy may replace either rejected result object.
    assert real_results == [[original_binding]]  # Original read is still a singleton.
    assert len(lookup_connections) == 1 and lookup_connections[0].closed
    # The same real lookup closed normally and was not reopened after rejection.
    assert phases == ["read_verified", "connection_closed", "result_substituted"]
    # Enforce injection ordering independently of the rejection exception.
    assert gate_trace == expected_trace  # Neither rejection nor comparison may resume.
    if final_policy_outcome is not None:  # Diagnosis cannot reopen either attempt.
        assert final_policy_entries == [
            (snapshot.to_policy_request(), snapshot.principal_id)
        ]  # Exactly one evaluation for the original request and caller.
        if final_policy_outcome == "exception":
            assert evaluation_failure.value is evaluator_fault
        elif final_policy_outcome == "allow_lost_ack":
            assert receipt_failure.value is acknowledgement_fault
        elif final_policy_outcome == "allow_rollback":
            assert rollback_failure.value is rollback_fault
            assert rollback_phases == [
                "connected",
                "insert_returned",
                "rollback_returned",
                "close_returned",
            ]
            assert len(rollback_connections) == 1
            assert rollback_connections[0].closed
        elif final_policy_outcome == "allow_close":
            assert close_failure.value is close_fault
            assert close_phases == [
                "connected",
                "insert_returned",
                "commit_returned",
                "close_returned",
            ]
            assert len(close_connections) == 1 and close_connections[0].closed
            assert len(completion_candidates) == 1
        else:
            assert (final_decision, dispatch_outcome) == saved_final_result
    else:
        assert final_policy_entries == []  # Earlier controls stop before final policy.
    assert candidate_binding == candidate_before  # Preserve the candidate unchanged.
    assert candidate_request == {  # Preserve its original input, not just the binding.
        "tool": "fixture_store",  # No tool replacement.
        "operation": "READ_ITEM",  # No operation replacement.
        "arguments": {"item_id": candidate_item},  # Preserve the actual proposed item.
    }
    assert (  # Preserve the separately captured immutable context.
        snapshot.principal_id,  # Original principal.
        snapshot.tool,  # Original tool.
        snapshot.operation,  # Original operation.
        snapshot.item_id,  # Original item.
    ) == original_context
    assert policy == original_policy and binding == original_binding  # No rewriting.
    assert start == original_start  # Original start remains evidence of intent only.
    assert simulator_calls == expected_calls  # Reconciliation adds no calls.
    expected_completion_ids = (
        [f"61000000-0000-4000-8000-{case_index:012d}"] if expected_calls else []
    )
    assert completion_entries == expected_completion_ids  # No delivery retry.
    assert completion_committed == (
        []
        if final_policy_outcome in ("allow_rollback", "allow_close")
        else expected_completion_ids
    )  # A rolled-back delivery never returns normally.


def test_post_start_binding_reader_exception(
    proof_database,  # Use the existing dedicated proof writer and reader roles.
    simulator_calls,  # Observe actual simulator entries even after reconciliation.
):
    """Preserve an injected reader exception and stop before item comparison."""
    case_index = 17  # Reserve a separate seeded approval and fixed event identities.
    writer, reader = (
        proof_database  # Keep proof-role grants separate from audit grants.
    )
    audit_writer = os.environ.get("GATEWAY_TEST_WRITER_DSN")  # Existing audit writer.
    audit_reader = os.environ.get("GATEWAY_TEST_READER_DSN")  # Existing read-only role.
    assert audit_writer and audit_reader  # Missing setup must not select another DB.
    for dsn, role in (  # Independently verify both existing audit-role connections.
        (audit_writer, "gateway_audit_writer"),  # Never use an owner for start writes.
        (audit_reader, "gateway_audit_reader"),  # Inspect without writer privileges.
    ):
        with proof_connection(dsn) as connection:  # Retain bounded SQL and lock waits.
            assert connection.execute(  # Reject the wrong database or current role.
                "SELECT current_database(), current_user"  # No caller SQL is accepted.
            ).fetchone() == ("gateway_audit_test", role)  # Require the disposable DB.

    approval_id = UUID(  # Match the separately seeded row for this scenario only.
        f"30000000-0000-4000-8000-{case_index:012d}"  # Synthetic identity only.
    )
    execution_id = UUID(  # Use one execution reference across consumption and start.
        f"40000000-0000-4000-8000-{case_index:012d}"  # Never replace it after an error.
    )
    policy_id = (
        f"50000000-0000-4000-8000-{case_index:012d}"  # Link the real audit pair.
    )
    start_id = f"60000000-0000-4000-8000-{case_index:012d}"  # One original start event.
    snapshot = capture_request_snapshot(  # Retain immutable fixed request context.
        {  # This is synthetic fixture input, not a human approval request.
            "tool": "fixture_store",  # Only the existing practice tool is selected.
            "operation": "READ_ITEM",  # No operational write or external tool call.
            "arguments": {"item_id": 1},  # Bind the same fixed item throughout.
        },
        principal_id="reliability-reader",  # No human authentication.
    )
    decision = evaluate_request(  # Reuse the existing policy rather than forge ALLOW.
        snapshot.to_policy_request(),  # Evaluate the captured request values only.
        principal_id=snapshot.principal_id,  # Preserve the separately supplied caller.
    )
    assert decision["decision"] == "ALLOW"  # A denial must stop before persistence.
    policy = build_audit_event(  # Use the checked non-executing policy event contract.
        decision,  # Preserve the actual policy result and its not_executed status.
        principal_id=snapshot.principal_id,  # Correlate policy and binding context.
        event_id=policy_id,  # Keep the scenario's exact policy-event reference.
        occurred_at="2026-01-01T00:00:00Z",  # Synthetic time only.
    )
    binding = build_request_binding(  # Use the existing fixed binding contract.
        policy_event_id=policy_id,  # Link the binding to the real saved policy event.
        principal_id=snapshot.principal_id,  # Keep the captured caller unchanged.
        tool=snapshot.tool,  # Match the fixed request's tool.
        operation=snapshot.operation,  # Match the fixed read operation.
        item_id=snapshot.item_id,  # Preserve the exact captured practice item.
    )
    pair_result = create_postgresql_binding_receiver(audit_writer)(policy, binding)
    # Normal receiver return includes commit and close of the saved pair.
    binding_acknowledged = pair_result is None  # Set only from normal completion.
    assert (
        binding_acknowledged is True
    )  # Setup failure cannot become mismatch evidence.

    original_policy = dict(policy)  # Preserve expected policy values before comparison.
    original_binding = dict(binding)  # Do not derive expected data from the candidate.
    original_context = (  # Retain immutable values captured before candidate creation.
        snapshot.principal_id,  # Original separately supplied synthetic principal.
        snapshot.tool,  # Original practice tool.
        snapshot.operation,  # Original read operation.
        snapshot.item_id,  # Original item 1, independently of the parameter candidate.
    )
    with proof_connection(writer) as connection:  # Retain bounded actual consumption.
        changed = competing_claim(connection, approval_id, execution_id)  # Commit pair.
    consumption_acknowledged = (
        changed == 1
    )  # Only a normal winning return confirms use.
    assert consumption_acknowledged is True  # Rejection is a setup failure here.
    committed = [("consumed", execution_id, execution_id, "consumed")]  # Exact pair.
    consumption_verified = observed(reader, approval_id) == committed  # Real reader.
    assert (
        consumption_verified is True
    )  # Reader/setup failure cannot count as mismatch.
    start = build_execution_event(  # Use the original attempt's checked start schema.
        event_id=start_id,  # Keep one original start identity throughout.
        execution_id=str(execution_id),  # Match both verified consumption references.
        policy_event_id=policy_id,  # Match the acknowledged original policy/binding.
        occurred_at="2026-01-01T00:00:01Z",  # Fixed fixture time, not trusted UTC.
        principal_id=snapshot.principal_id,  # Retain the captured caller.
        tool=snapshot.tool,  # Retain the captured practice tool.
        operation=snapshot.operation,  # Retain the captured read operation.
        status="started",  # Persist intent only; no completed result is fabricated.
        reason_code="SIMULATION_STARTED",  # Use the existing reason contract.
    )
    original_start = dict(start)  # Preserve the expected original start before checks.

    def inspect_context(expected_starts):
        """Require exact saved context through independent readers without repair."""
        assert observed(reader, approval_id) == committed  # Keep both consumed IDs.
        with proof_connection(audit_reader) as connection:  # Separate read-only role.
            connection.row_factory = dict_row  # Compare every saved event field.
            policies = connection.execute(  # Use the original policy identity only.
                "SELECT * FROM gateway_audit.policy_decisions WHERE event_id = %s",
                (policy_id,),  # The candidate cannot choose expected policy evidence.
            ).fetchall()
            bindings = connection.execute(  # Independently retrieve the actual binding.
                "SELECT * FROM gateway_audit.request_bindings "  # Complete saved row.
                "WHERE policy_event_id = %s",  # Correlate with original policy.
                (policy_id,),  # Never replace the policy reference after rejection.
            ).fetchall()
            events = connection.execute(  # Detect any duplicate or terminal event.
                "SELECT * FROM gateway_audit.execution_events WHERE execution_id = %s",
                (str(execution_id),),  # Match the same active attempt as consumption.
            ).fetchall()
        assert policies == [original_policy]  # Keep the saved ALLOW and policy version.
        assert bindings == [original_binding]  # Missing/wrong setup must fail directly.
        assert events == expected_starts  # Require no extra start or terminal event.
        return bindings[0]  # Return real inspected data, not a fabricated expectation.

    inspect_context([])  # Confirm saved prerequisites and no existing start.
    receiver = start_module.create_postgresql_execution_receiver(audit_writer)
    # Configure the actual receiver without opening its connection yet.
    start_entries = []  # Count actual calls independently of acknowledgement flags.

    def observed_start(event):
        """Observe start entry while retaining actual PostgreSQL persistence."""
        start_entries.append(event["event_id"])  # Count even a failing receiver call.
        return receiver(event)  # Normal return must include actual commit and close.

    assert binding_acknowledged and consumption_acknowledged and consumption_verified
    # Require every earlier gate before the single actual start delivery.
    start_result = observed_start(start)  # No retry, alternative event, or invocation.
    start_acknowledged = start_result is None  # Set only after normal receiver return.
    assert start_acknowledged is True  # Unacknowledged start is a setup failure.
    assert start_entries == [start_id]  # Exactly one start delivery on this attempt.
    assert inspect_context([original_start]) == original_binding  # Real rows exist.
    candidate_request = {  # Candidate claims cannot replace saved evidence.
        "tool": "fixture_store",  # Use the supported synthetic tool.
        "operation": "READ_ITEM",  # Retain the original operation.
        "arguments": {"item_id": 1},  # Match the original item to expose fallback bugs.
    }
    candidate = capture_request_snapshot(  # Validate without granting authority.
        candidate_request,  # Keep candidate input separate from expected saved context.
        principal_id="reliability-reader",  # Synthetic principal only.
    )
    candidate_decision = evaluate_request(  # Permission cannot fill a lookup gap.
        candidate.to_policy_request(),  # Evaluate the actual matching candidate.
        principal_id=candidate.principal_id,  # Keep the validated fixture principal.
    )
    assert candidate_decision["decision"] == "ALLOW"  # Permission is insufficient.
    assert candidate_decision["execution_status"] == "not_executed"  # No execution.
    candidate_binding = build_request_binding(  # Retain existing structural validation.
        policy_event_id=policy_id,  # Link to the original acknowledged policy.
        principal_id=candidate.principal_id,  # Do not borrow expected values.
        tool=candidate.tool,  # Preserve the proposed tool.
        operation=candidate.operation,  # Preserve the proposed operation.
        item_id=candidate.item_id,  # This item agrees but cannot replace evidence.
    )
    candidate_before = dict(candidate_binding)  # Detect repair or substitution.
    lookup_entries = []  # Count the single verification read separately from diagnosis.
    phases = []  # Prove the injected failure follows a real read and normal close.
    lookup_entries.append(policy_id)  # No retry or replacement verification identity.
    with proof_connection(audit_reader) as lookup_connection:  # Read-only role.
        lookup_connection.row_factory = dict_row  # Verify the complete saved binding.
        rows = lookup_connection.execute(  # Use a real bounded PostgreSQL query.
            "SELECT * FROM gateway_audit.request_bindings "  # Read all saved fields.
            "WHERE policy_event_id = %s",  # Keep the original policy reference.
            (policy_id,),  # Candidate claims cannot select expected evidence.
        ).fetchall()
        assert rows == [original_binding]  # Setup/read failures must fail directly.
        phases.append("read_verified")  # The fault cannot stand in for a failed query.
    assert lookup_connection.closed  # Require normal real close before injection.
    phases.append("connection_closed")  # Keep close failures outside the handler.
    injected_failure = psycopg.OperationalError(  # Synthetic boundary failure only.
        "POST_START_BINDING_READER_ERROR"  # Distinct from missing evidence or mismatch.
    )

    def fail_result_delivery():
        """Inject only after the actual lookup and close have succeeded."""
        phases.append("error_injected")  # Independently prove the fault was reached.
        raise injected_failure  # Preserve the original exception object, not a label.

    delivered_bindings = None  # No verification result was successfully delivered.
    comparison_entries = []  # Reader failure must stop before equality evaluation.
    comparison_passed = False  # Candidate or snapshot cannot grant a comparison pass.
    binding_failure = None  # Retain the reader error without translating its cause.
    try:  # Only the deliberate result-delivery fault belongs in this handler.
        delivered_bindings = fail_result_delivery()  # No retry or alternative lookup.
    except psycopg.OperationalError as failure:  # Do not catch unrelated failure types.
        if failure is not injected_failure:  # An unexpected error is not proof success.
            raise  # Surface the original unexpected exception without relabeling it.
        binding_failure = failure  # Keep the exact synthetic reader exception.
    else:  # A bypass must become visible rather than silently count as safe failure.
        comparison_entries.append("compared")  # Detect any forbidden comparison entry.
        comparison_passed = candidate_binding == delivered_bindings[0]  # No invocation.
    expected_phases = [  # Require the full operation order, not just an error message.
        "read_verified",  # The real query returned the original saved binding.
        "connection_closed",  # The real database connection closed normally.
        "error_injected",  # The deliberate exception followed both operations.
    ]
    assert phases == expected_phases  # No setup failure may masquerade as injection.
    assert binding_failure is injected_failure  # Require the intended exception object.
    assert type(binding_failure) is psycopg.OperationalError  # Reader failure only.
    assert str(binding_failure) == "POST_START_BINDING_READER_ERROR"  # Exact cause.
    assert delivered_bindings is None  # No empty-result or candidate fallback.
    assert comparison_entries == [] and comparison_passed is False  # Gate blocked.
    assert simulator_calls == []  # No actual fixed-simulator invocation.
    assert inspect_context([original_start]) == original_binding  # Read-only diagnosis.
    with proof_connection(writer) as later_writer:  # Probe spent state only.
        assert claim(later_writer, approval_id, SECOND_EXECUTION) == 0  # Reject reuse.
    assert inspect_context([original_start]) == original_binding  # No terminal event.
    assert binding_acknowledged and consumption_acknowledged and consumption_verified
    # A later lookup error cannot undo the confirmed prerequisite operations.
    assert start_acknowledged is True  # Preserve the original normal start completion.
    assert start_entries == [start_id]  # No replacement start or additional delivery.
    assert lookup_entries == [policy_id]  # Diagnostics cannot retry verification.
    assert lookup_connection.closed  # No reopened or retained verification connection.
    assert phases == expected_phases  # Reconciliation cannot re-enter fault delivery.
    assert binding_failure is injected_failure  # No repair, resume, or translation.
    assert delivered_bindings is None  # Later discovery cannot fill this failed result.
    assert comparison_entries == [] and comparison_passed is False  # Never resume.
    assert candidate_binding == candidate_before  # Preserve the candidate unchanged.
    assert candidate_request == {  # Preserve original candidate input as well.
        "tool": "fixture_store",  # No tool substitution.
        "operation": "READ_ITEM",  # No operation substitution.
        "arguments": {"item_id": 1},  # No item repair.
    }
    assert (  # Retain the independently captured immutable original context.
        snapshot.principal_id,  # Original synthetic principal.
        snapshot.tool,  # Original fixed tool.
        snapshot.operation,  # Original operation.
        snapshot.item_id,  # Original item.
    ) == original_context
    assert policy == original_policy and binding == original_binding  # No rewriting.
    assert start == original_start  # The original start remains evidence of intent.
    assert simulator_calls == []  # Finish without invocation or a terminal audit.


def test_malformed_post_start_candidate(
    proof_database,  # Use the existing dedicated proof writer and reader roles.
    simulator_calls,  # Observe actual simulator entries even after reconciliation.
    monkeypatch,  # Observe candidate-only processing after prerequisite setup.
):
    """Reject a boolean candidate item before policy, binding, or comparison."""
    case_index = 18  # Reserve a separate seeded approval and fixed event identities.
    writer, reader = (
        proof_database  # Keep proof-role grants separate from audit grants.
    )
    audit_writer = os.environ.get("GATEWAY_TEST_WRITER_DSN")  # Existing audit writer.
    audit_reader = os.environ.get("GATEWAY_TEST_READER_DSN")  # Existing read-only role.
    assert audit_writer and audit_reader  # Missing setup must not select another DB.
    for dsn, role in (  # Independently verify both existing audit-role connections.
        (audit_writer, "gateway_audit_writer"),  # Never use an owner for start writes.
        (audit_reader, "gateway_audit_reader"),  # Inspect without writer privileges.
    ):
        with proof_connection(dsn) as connection:  # Retain bounded SQL and lock waits.
            assert connection.execute(  # Reject the wrong database or current role.
                "SELECT current_database(), current_user"  # No caller SQL is accepted.
            ).fetchone() == ("gateway_audit_test", role)  # Require the disposable DB.

    approval_id = UUID(  # Match the separately seeded row for this scenario only.
        f"30000000-0000-4000-8000-{case_index:012d}"  # Synthetic identity only.
    )
    execution_id = UUID(  # Use one execution reference across consumption and start.
        f"40000000-0000-4000-8000-{case_index:012d}"  # Never replace it after an error.
    )
    policy_id = (
        f"50000000-0000-4000-8000-{case_index:012d}"  # Link the real audit pair.
    )
    start_id = f"60000000-0000-4000-8000-{case_index:012d}"  # One original start event.
    snapshot = capture_request_snapshot(  # Retain immutable fixed request context.
        {  # This is synthetic fixture input, not a human approval request.
            "tool": "fixture_store",  # Only the existing practice tool is selected.
            "operation": "READ_ITEM",  # No operational write or external tool call.
            "arguments": {"item_id": 1},  # Bind the same fixed item throughout.
        },
        principal_id="reliability-reader",  # No human authentication.
    )
    decision = evaluate_request(  # Reuse the existing policy rather than forge ALLOW.
        snapshot.to_policy_request(),  # Evaluate the captured request values only.
        principal_id=snapshot.principal_id,  # Preserve the separately supplied caller.
    )
    assert decision["decision"] == "ALLOW"  # A denial must stop before persistence.
    policy = build_audit_event(  # Use the checked non-executing policy event contract.
        decision,  # Preserve the actual policy result and its not_executed status.
        principal_id=snapshot.principal_id,  # Correlate policy and binding context.
        event_id=policy_id,  # Keep the scenario's exact policy-event reference.
        occurred_at="2026-01-01T00:00:00Z",  # Synthetic time only.
    )
    binding = build_request_binding(  # Use the existing fixed binding contract.
        policy_event_id=policy_id,  # Link the binding to the real saved policy event.
        principal_id=snapshot.principal_id,  # Keep the captured caller unchanged.
        tool=snapshot.tool,  # Match the fixed request's tool.
        operation=snapshot.operation,  # Match the fixed read operation.
        item_id=snapshot.item_id,  # Preserve the exact captured practice item.
    )
    pair_result = create_postgresql_binding_receiver(audit_writer)(policy, binding)
    # Normal receiver return includes commit and close of the saved pair.
    binding_acknowledged = pair_result is None  # Set only from normal completion.
    assert (
        binding_acknowledged is True
    )  # Setup failure cannot become mismatch evidence.

    original_policy = dict(policy)  # Preserve expected policy values before comparison.
    original_binding = dict(binding)  # Do not derive expected data from the candidate.
    original_context = (  # Retain immutable values captured before candidate creation.
        snapshot.principal_id,  # Original separately supplied synthetic principal.
        snapshot.tool,  # Original practice tool.
        snapshot.operation,  # Original read operation.
        snapshot.item_id,  # Original item 1, independently of the parameter candidate.
    )
    with proof_connection(writer) as connection:  # Retain bounded actual consumption.
        changed = competing_claim(connection, approval_id, execution_id)  # Commit pair.
    consumption_acknowledged = (
        changed == 1
    )  # Only a normal winning return confirms use.
    assert consumption_acknowledged is True  # Rejection is a setup failure here.
    committed = [("consumed", execution_id, execution_id, "consumed")]  # Exact pair.
    consumption_verified = observed(reader, approval_id) == committed  # Real reader.
    assert (
        consumption_verified is True
    )  # Reader/setup failure cannot count as mismatch.
    start = build_execution_event(  # Use the original attempt's checked start schema.
        event_id=start_id,  # Keep one original start identity throughout.
        execution_id=str(execution_id),  # Match both verified consumption references.
        policy_event_id=policy_id,  # Match the acknowledged original policy/binding.
        occurred_at="2026-01-01T00:00:01Z",  # Fixed fixture time, not trusted UTC.
        principal_id=snapshot.principal_id,  # Retain the captured caller.
        tool=snapshot.tool,  # Retain the captured practice tool.
        operation=snapshot.operation,  # Retain the captured read operation.
        status="started",  # Persist intent only; no completed result is fabricated.
        reason_code="SIMULATION_STARTED",  # Use the existing reason contract.
    )
    original_start = dict(start)  # Preserve the expected original start before checks.

    def inspect_context(expected_starts):
        """Require exact saved context through independent readers without repair."""
        assert observed(reader, approval_id) == committed  # Keep both consumed IDs.
        with proof_connection(audit_reader) as connection:  # Separate read-only role.
            connection.row_factory = dict_row  # Compare every saved event field.
            policies = connection.execute(  # Use the original policy identity only.
                "SELECT * FROM gateway_audit.policy_decisions WHERE event_id = %s",
                (policy_id,),  # The candidate cannot choose expected policy evidence.
            ).fetchall()
            bindings = connection.execute(  # Independently retrieve the actual binding.
                "SELECT * FROM gateway_audit.request_bindings "  # Complete saved row.
                "WHERE policy_event_id = %s",  # Correlate with original policy.
                (policy_id,),  # Never replace the policy reference after rejection.
            ).fetchall()
            events = connection.execute(  # Detect any duplicate or terminal event.
                "SELECT * FROM gateway_audit.execution_events WHERE execution_id = %s",
                (str(execution_id),),  # Match the same active attempt as consumption.
            ).fetchall()
        assert policies == [original_policy]  # Keep the saved ALLOW and policy version.
        assert bindings == [original_binding]  # Missing/wrong setup must fail directly.
        assert events == expected_starts  # Require no extra start or terminal event.
        return bindings[0]  # Return real inspected data, not a fabricated expectation.

    inspect_context([])  # Confirm saved prerequisites and no existing start.
    receiver = start_module.create_postgresql_execution_receiver(audit_writer)
    # Configure the actual receiver without opening its connection yet.
    start_entries = []  # Count actual calls independently of acknowledgement flags.

    def observed_start(event):
        """Observe start entry while retaining actual PostgreSQL persistence."""
        start_entries.append(event["event_id"])  # Count even a failing receiver call.
        return receiver(event)  # Normal return must include actual commit and close.

    assert binding_acknowledged and consumption_acknowledged and consumption_verified
    # Require every earlier gate before the single actual start delivery.
    start_result = observed_start(start)  # No retry, alternative event, or invocation.
    start_acknowledged = start_result is None  # Set only after normal receiver return.
    assert start_acknowledged is True  # Unacknowledged start is a setup failure.
    assert start_entries == [start_id]  # Exactly one start delivery on this attempt.
    assert inspect_context([original_start]) == original_binding  # Real rows exist.
    saved_binding = inspect_context([original_start])  # Verify saved context.
    assert saved_binding == original_binding  # Do not use candidate claims as evidence.
    candidate_request = {  # This malformed input must remain unchanged after rejection.
        "tool": "fixture_store",  # Keep the supported tool to isolate the type failure.
        "operation": "READ_ITEM",  # Keep the supported read operation.
        "arguments": {"item_id": True},  # A boolean is not a valid integer item ID.
    }
    capture_entries = []  # Count actual candidate capture calls separately from setup.
    policy_entries = []  # Observe real candidate policy entry, not status claims.
    binding_entries = []  # Observe real candidate binding construction entry.
    comparison_entries = []  # Reject malformed input before any item comparison.
    real_capture = capture_request_snapshot  # Keep the existing validator unchanged.
    real_evaluate = evaluate_request  # Preserve the original policy implementation.
    real_build_binding = build_request_binding  # Preserve the existing binding builder.

    def observed_capture(request, *, principal_id):
        """Count candidate capture and delegate to the unchanged validator."""
        capture_entries.append("captured")  # Count even a rejecting capture call.
        assert request is candidate_request  # Do not accept repaired replacement input.
        return real_capture(request, principal_id=principal_id)  # Actual validation.

    def observed_policy(request, *, principal_id):
        """Detect any candidate policy call made after failed validation."""
        policy_entries.append("evaluated")  # Record entry even if policy would deny.
        return real_evaluate(request, principal_id=principal_id)  # Existing evaluator.

    def observed_binding(**fields):
        """Detect any candidate binding build after failed validation."""
        binding_entries.append("built")  # Record attempted construction independently.
        return real_build_binding(**fields)  # Delegate actual validation.

    monkeypatch.setitem(  # Restore the module function automatically after this test.
        globals(),  # Observe calls through this test module only.
        "capture_request_snapshot",  # Keep the original callable name.
        observed_capture,  # Candidate calls only.
    )
    monkeypatch.setitem(  # Prerequisite policy evaluation has already completed.
        globals(),  # Scope observation to the test composition.
        "evaluate_request",  # Count only calls after prerequisite setup.
        observed_policy,  # Candidate policy entry.
    )
    monkeypatch.setitem(  # Prerequisite binding persistence has already completed.
        globals(),  # Restore automatically after this scenario.
        "build_request_binding",  # Detect any candidate binding construction.
        observed_binding,  # Candidate builder entry.
    )
    candidate_snapshot = None  # No valid candidate snapshot may be produced.
    comparison_passed = False  # Invalid input cannot pass a saved-context comparison.
    validation_failure = None  # Keep malformed input separate from lookup/mismatch.
    try:  # Only the candidate capture belongs in the expected-error handler.
        candidate_snapshot = capture_request_snapshot(  # Real capture once.
            candidate_request,  # Never coerce True into integer 1.
            principal_id="reliability-reader",  # Synthetic identity only.
        )
    except RequestSnapshotValidationError as failure:  # Catch the specific input error.
        validation_failure = failure  # Preserve the original validator exception.
    else:  # An accidental validator bypass must produce visible downstream counts.
        candidate_decision = evaluate_request(  # Observe any forbidden policy entry.
            candidate_snapshot.to_policy_request(),  # Use the returned candidate only.
            principal_id=candidate_snapshot.principal_id,  # Preserve candidate context.
        )
        candidate_binding = build_request_binding(  # Observe forbidden builder entry.
            policy_event_id=policy_id,  # Original policy identity is never replaced.
            principal_id=candidate_snapshot.principal_id,  # Candidate principal.
            tool=candidate_snapshot.tool,  # Returned candidate tool.
            operation=candidate_snapshot.operation,  # Returned candidate operation.
            item_id=candidate_snapshot.item_id,  # Never repair it from saved context.
        )
        comparison_entries.append("compared")  # Detect any equality evaluation entry.
        comparison_passed = candidate_binding == saved_binding  # No invocation branch.
        assert candidate_decision["execution_status"] == "not_executed"  # No authority.
    assert type(validation_failure) is RequestSnapshotValidationError  # Exact category.
    assert str(validation_failure) == "Invalid request snapshot"  # Existing message.
    original_failure = validation_failure  # Retain the actual validator exception.
    assert candidate_snapshot is None  # No replacement or normalized snapshot.
    assert capture_entries == ["captured"]  # Exactly one validation attempt.
    assert policy_entries == [] and binding_entries == []  # No downstream processing.
    assert comparison_entries == [] and comparison_passed is False  # Gate blocked.
    assert simulator_calls == []  # No actual fixed-simulator call.
    assert inspect_context([original_start]) == original_binding  # Read-only diagnosis.
    with proof_connection(writer) as later_writer:  # Probe the spent approval only.
        assert claim(later_writer, approval_id, SECOND_EXECUTION) == 0  # Reject reuse.
    assert inspect_context([original_start]) == original_binding  # No terminal event.
    assert binding_acknowledged and consumption_acknowledged and consumption_verified
    # Failed candidate capture cannot erase confirmed prerequisite operations.
    assert start_acknowledged is True  # Keep the original normal start acknowledgement.
    assert start_entries == [start_id]  # No new start delivery or replacement event.
    assert validation_failure is original_failure  # No diagnostic repair or relabeling.
    assert candidate_snapshot is None  # Later readers cannot replace failed validation.
    assert capture_entries == ["captured"]  # No capture retry after diagnosis.
    assert policy_entries == [] and binding_entries == []  # No late processing.
    assert comparison_entries == [] and comparison_passed is False  # Never resume.
    assert candidate_request == {  # Preserve the full malformed input shape.
        "tool": "fixture_store",  # No tool substitution.
        "operation": "READ_ITEM",  # No operation substitution.
        "arguments": {"item_id": True},  # Keep the actual boolean, not integer 1.
    }
    assert candidate_request["arguments"]["item_id"] is True  # No numeric coercion.
    assert type(candidate_request["arguments"]["item_id"]) is bool  # Retain bool type.
    assert (  # Retain the separately captured immutable original context.
        snapshot.principal_id,  # Original synthetic principal.
        snapshot.tool,  # Original fixed tool.
        snapshot.operation,  # Original operation.
        snapshot.item_id,  # Original integer item 1.
    ) == original_context
    assert type(snapshot.item_id) is int  # Original context stays an actual integer.
    assert policy == original_policy and binding == original_binding  # No rewriting.
    assert start == original_start  # Preserve the original intent record unchanged.
    assert simulator_calls == []  # Finish without invocation or terminal audit.


@pytest.mark.parametrize(  # Reuse identical setup while keeping outcomes explicit.
    "case_index,failure_kind",  # Keep approvals and expected gates separate.
    [
        (19, "unsupported_format"),  # Preserve unsupported schema rejection.
        (20, "policy_reference"),  # Preserve structurally valid reference rejection.
        (21, "boolean_item"),  # Reject bool before it can equal integer item 1.
    ],
)
def test_post_start_binding_result_gate(
    case_index,  # Select the separate seeded approval for this scenario.
    failure_kind,  # Preserve distinct format and reference failure classifications.
    proof_database,  # Use the existing dedicated proof writer and reader roles.
    simulator_calls,  # Observe actual simulator entries even after reconciliation.
):
    """Reject invalid delivered types or references before item comparison."""
    writer, reader = (
        proof_database  # Keep proof-role grants separate from audit grants.
    )
    audit_writer = os.environ.get("GATEWAY_TEST_WRITER_DSN")  # Existing audit writer.
    audit_reader = os.environ.get("GATEWAY_TEST_READER_DSN")  # Existing read-only role.
    assert audit_writer and audit_reader  # Missing setup must not select another DB.
    for dsn, role in (  # Independently verify both existing audit-role connections.
        (audit_writer, "gateway_audit_writer"),  # Never use an owner for start writes.
        (audit_reader, "gateway_audit_reader"),  # Inspect without writer privileges.
    ):
        with proof_connection(dsn) as connection:  # Retain bounded SQL and lock waits.
            assert connection.execute(  # Reject the wrong database or current role.
                "SELECT current_database(), current_user"  # No caller SQL is accepted.
            ).fetchone() == ("gateway_audit_test", role)  # Require the disposable DB.

    approval_id = UUID(  # Match the separately seeded row for this scenario only.
        f"30000000-0000-4000-8000-{case_index:012d}"  # Synthetic identity only.
    )
    execution_id = UUID(  # Use one execution reference across consumption and start.
        f"40000000-0000-4000-8000-{case_index:012d}"  # Never replace it after an error.
    )
    policy_id = (
        f"50000000-0000-4000-8000-{case_index:012d}"  # Link the real audit pair.
    )
    start_id = f"60000000-0000-4000-8000-{case_index:012d}"  # One original start event.
    snapshot = capture_request_snapshot(  # Retain immutable fixed request context.
        {  # This is synthetic fixture input, not a human approval request.
            "tool": "fixture_store",  # Only the existing practice tool is selected.
            "operation": "READ_ITEM",  # No operational write or external tool call.
            "arguments": {"item_id": 1},  # Bind the same fixed item throughout.
        },
        principal_id="reliability-reader",  # No human authentication.
    )
    decision = evaluate_request(  # Reuse the existing policy rather than forge ALLOW.
        snapshot.to_policy_request(),  # Evaluate the captured request values only.
        principal_id=snapshot.principal_id,  # Preserve the separately supplied caller.
    )
    assert decision["decision"] == "ALLOW"  # A denial must stop before persistence.
    policy = build_audit_event(  # Use the checked non-executing policy event contract.
        decision,  # Preserve the actual policy result and its not_executed status.
        principal_id=snapshot.principal_id,  # Correlate policy and binding context.
        event_id=policy_id,  # Keep the scenario's exact policy-event reference.
        occurred_at="2026-01-01T00:00:00Z",  # Synthetic time only.
    )
    binding = build_request_binding(  # Use the existing fixed binding contract.
        policy_event_id=policy_id,  # Link the binding to the real saved policy event.
        principal_id=snapshot.principal_id,  # Keep the captured caller unchanged.
        tool=snapshot.tool,  # Match the fixed request's tool.
        operation=snapshot.operation,  # Match the fixed read operation.
        item_id=snapshot.item_id,  # Preserve the exact captured practice item.
    )
    pair_result = create_postgresql_binding_receiver(audit_writer)(policy, binding)
    # Normal receiver return includes commit and close of the saved pair.
    binding_acknowledged = pair_result is None  # Set only from normal completion.
    assert (
        binding_acknowledged is True
    )  # Setup failure cannot become mismatch evidence.

    original_policy = dict(policy)  # Preserve expected policy values before comparison.
    original_binding = dict(binding)  # Do not derive expected data from the candidate.
    original_context = (  # Retain immutable values captured before candidate creation.
        snapshot.principal_id,  # Original separately supplied synthetic principal.
        snapshot.tool,  # Original practice tool.
        snapshot.operation,  # Original read operation.
        snapshot.item_id,  # Original item 1, independently of the parameter candidate.
    )
    with proof_connection(writer) as connection:  # Retain bounded actual consumption.
        changed = competing_claim(connection, approval_id, execution_id)  # Commit pair.
    consumption_acknowledged = (
        changed == 1
    )  # Only a normal winning return confirms use.
    assert consumption_acknowledged is True  # Rejection is a setup failure here.
    committed = [("consumed", execution_id, execution_id, "consumed")]  # Exact pair.
    consumption_verified = observed(reader, approval_id) == committed  # Real reader.
    assert (
        consumption_verified is True
    )  # Reader/setup failure cannot count as mismatch.
    start = build_execution_event(  # Use the original attempt's checked start schema.
        event_id=start_id,  # Keep one original start identity throughout.
        execution_id=str(execution_id),  # Match both verified consumption references.
        policy_event_id=policy_id,  # Match the acknowledged original policy/binding.
        occurred_at="2026-01-01T00:00:01Z",  # Fixed fixture time, not trusted UTC.
        principal_id=snapshot.principal_id,  # Retain the captured caller.
        tool=snapshot.tool,  # Retain the captured practice tool.
        operation=snapshot.operation,  # Retain the captured read operation.
        status="started",  # Persist intent only; no completed result is fabricated.
        reason_code="SIMULATION_STARTED",  # Use the existing reason contract.
    )
    original_start = dict(start)  # Preserve the expected original start before checks.

    def inspect_context(expected_starts):
        """Require exact saved context through independent readers without repair."""
        assert observed(reader, approval_id) == committed  # Keep both consumed IDs.
        with proof_connection(audit_reader) as connection:  # Separate read-only role.
            connection.row_factory = dict_row  # Compare every saved event field.
            policies = connection.execute(  # Use the original policy identity only.
                "SELECT * FROM gateway_audit.policy_decisions WHERE event_id = %s",
                (policy_id,),  # The candidate cannot choose expected policy evidence.
            ).fetchall()
            bindings = connection.execute(  # Independently retrieve the actual binding.
                "SELECT * FROM gateway_audit.request_bindings "  # Complete saved row.
                "WHERE policy_event_id = %s",  # Correlate with original policy.
                (policy_id,),  # Never replace the policy reference after rejection.
            ).fetchall()
            events = connection.execute(  # Detect any duplicate or terminal event.
                "SELECT * FROM gateway_audit.execution_events WHERE execution_id = %s",
                (str(execution_id),),  # Match the same active attempt as consumption.
            ).fetchall()
        assert policies == [original_policy]  # Keep the saved ALLOW and policy version.
        assert bindings == [original_binding]  # Missing/wrong setup must fail directly.
        assert events == expected_starts  # Require no extra start or terminal event.
        return bindings[0]  # Return real inspected data, not a fabricated expectation.

    inspect_context([])  # Confirm saved prerequisites and no existing start.
    receiver = start_module.create_postgresql_execution_receiver(audit_writer)
    # Configure the actual receiver without opening its connection yet.
    start_entries = []  # Count actual calls independently of acknowledgement flags.

    def observed_start(event):
        """Observe start entry while retaining actual PostgreSQL persistence."""
        start_entries.append(event["event_id"])  # Count even a failing receiver call.
        return receiver(event)  # Normal return must include actual commit and close.

    assert binding_acknowledged and consumption_acknowledged and consumption_verified
    # Require every earlier gate before the single actual start delivery.
    start_result = observed_start(start)  # No retry, alternative event, or invocation.
    start_acknowledged = start_result is None  # Set only after normal receiver return.
    assert start_acknowledged is True  # Unacknowledged start is a setup failure.
    assert start_entries == [start_id]  # Exactly one start delivery on this attempt.
    assert inspect_context([original_start]) == original_binding  # Real rows exist.
    saved_binding = inspect_context([original_start])  # Verify saved context.
    assert saved_binding == original_binding  # Do not use candidate claims as evidence.
    candidate_request = {  # Keep item input valid to isolate the binding failure.
        "tool": "fixture_store",  # Preserve the supported synthetic tool.
        "operation": "READ_ITEM",  # Preserve the supported read operation.
        "arguments": {"item_id": 1},  # Matching item alone cannot bypass validation.
    }
    candidate_snapshot = capture_request_snapshot(  # Real candidate capture must pass.
        candidate_request,  # No malformed item is injected in this case.
        principal_id="reliability-reader",  # Synthetic caller only.
    )
    candidate_binding = build_request_binding(  # Build a valid independent candidate.
        policy_event_id=policy_id,  # Keep the original policy reference.
        principal_id=candidate_snapshot.principal_id,  # Preserve captured caller.
        tool=candidate_snapshot.tool,  # Preserve captured tool.
        operation=candidate_snapshot.operation,  # Preserve captured operation.
        item_id=candidate_snapshot.item_id,  # Keep integer item 1.
    )
    candidate_before = dict(
        candidate_binding
    )  # Reject without repairing the candidate.
    lookup_entries = []  # Count the separate post-start lookup exactly once.
    phases = []  # Distinguish real read/close from deliberate result-copy alteration.
    lookup_connection = proof_connection(audit_reader)  # Keep bounded read-only access.
    with lookup_connection as connection:  # Let real query or close errors surface.
        lookup_entries.append(policy_id)  # Never choose a candidate-supplied lookup ID.
        connection.row_factory = dict_row  # Inspect the full actual saved binding.
        real_bindings = connection.execute(  # Query before fault injection.
            "SELECT * FROM gateway_audit.request_bindings WHERE policy_event_id = %s",
            (policy_id,),  # Preserve the original independently established identity.
        ).fetchall()
        assert real_bindings == [original_binding]  # Missing or wrong setup fails here.
        phases.append("read_verified")  # Confirm the original row before alteration.
    assert lookup_connection.closed  # A close failure must not count as this proof.
    phases.append("connection_closed")  # Record normal real close before injection.
    delivered_binding = dict(
        real_bindings[0]
    )  # Alter only a separate lookup-result copy.
    replacement_policy_id = "70000000-0000-4000-8000-000000000020"
    # A distinct canonical UUID is structurally valid but has no authority here.
    if failure_kind == "unsupported_format":  # Preserve the original version case.
        delivered_binding["schema_version"] = 2  # Change only the unsupported format.
        altered_field = "schema_version"  # Keep the injected boundary explicit.
        altered_value = 2  # Never normalize this version after rejection.
    elif failure_kind == "boolean_item":  # Isolate the delivered item type boundary.
        delivered_binding["item_id"] = True  # Never coerce this flag into integer 1.
        altered_field = "item_id"  # All other delivered fields retain original values.
        altered_value = True  # Preserve the rejected boolean during later diagnosis.
        assert type(original_binding["item_id"]) is int  # Verify valid saved setup.
        assert type(delivered_binding["item_id"]) is bool  # Equality alone is unsafe.
        assert delivered_binding["item_id"] == original_binding["item_id"]
        # Demonstrate why unchecked equality would falsely accept this result.
    else:  # Exercise valid format with an unrelated policy reference.
        assert failure_kind == "policy_reference"  # Reject unknown scenario names.
        assert (
            replacement_policy_id != policy_id
        )  # Never compare a reference to itself.
        delivered_binding["policy_event_id"] = replacement_policy_id  # Copy only.
        altered_field = "policy_event_id"  # No item or format change in this case.
        altered_value = replacement_policy_id  # No substitute authority is persisted.
    phases.append("altered_copy_created")  # Never update the database record.
    delivered_before = dict(delivered_binding)  # Retain the original rejected result.
    assert real_bindings == [original_binding]  # Original read evidence is unchanged.
    assert delivered_binding == {**original_binding, altered_field: altered_value}
    # Isolate one deliberate field alteration from all setup and read failures.
    validation_entries = []  # Count actual validator calls rather than status flags.
    comparison_entries = []  # Record whether equality is ever evaluated.
    checked_binding = None  # Keep format acceptance separate from reference alignment.
    comparison_passed = False  # Matching item values cannot establish a valid format.
    validation_failure = None  # Keep read failures separate from format rejection.

    def observed_validation(record):
        """Count and delegate one attempt to the existing real binding validator."""
        validation_entries.append("validated")  # Count even a rejecting validator call.
        assert record is delivered_binding  # No fallback to an intact diagnostic copy.
        return validate_request_binding(record)  # Keep all existing rules unchanged.

    reference_entries = []  # Observe reference alignment separately from item equality.
    reference_failure = None  # Format errors must not masquerade as reference errors.
    expected_policy_id = original_policy["event_id"]  # Original acknowledged policy.
    assert expected_policy_id == policy_id == saved_binding["policy_event_id"]
    # Independently inspected original binding establishes expected policy linkage.
    assert original_start["policy_event_id"] == expected_policy_id  # Original start.
    if failure_kind in ("unsupported_format", "boolean_item"):  # Format/type gates.
        try:  # Only the validator belongs inside this format-error handler.
            checked_binding = observed_validation(delivered_binding)  # Validate once.
        except RequestBindingValidationError as failure:  # Specific format category.
            validation_failure = failure  # Retain the actual original exception.
        else:  # A validator bypass must make forbidden comparison visible.
            comparison_entries.append("compared")  # Count before equality runs.
            comparison_passed = candidate_binding == checked_binding  # No invocation.
        assert type(validation_failure) is RequestBindingValidationError
        # Each format/type case must reject through the actual shared validator.
        assert str(validation_failure) == "Invalid request binding"  # Existing error.
        assert checked_binding is None and reference_entries == []  # Stop at format.
    else:  # A policy-reference mismatch must first pass actual format validation.
        checked_binding = observed_validation(delivered_binding)  # Errors surface here.
        assert checked_binding == delivered_before  # Valid format, wrong reference.
        assert checked_binding is not delivered_binding  # Existing validator copies.
        assert validation_failure is None  # Do not classify this as a format error.

        def check_reference():
            """Reject an unrelated delivered policy without repairing the record."""
            reference_entries.append("checked")  # Count the actual gate entry once.
            if checked_binding["policy_event_id"] != expected_policy_id:
                # Compare against original evidence, never the delivered value itself.
                raise LookupError("POST_START_POLICY_REFERENCE_MISMATCH")

        try:  # Only reference alignment belongs in this expected-error handler.
            check_reference()  # No SQL, close, or format validation inside the handler.
        except LookupError as failure:  # Keep explicit identity rejection distinct.
            reference_failure = failure  # Retain the original mismatch outcome.
        else:  # Expose any accidental acceptance before an item equality operation.
            comparison_entries.append("compared")  # Detect the forbidden progression.
            comparison_passed = (
                candidate_binding["item_id"] == checked_binding["item_id"]
            )
            # Matching items cannot compensate for a failed policy reference gate.
        assert type(reference_failure) is LookupError  # Exact reference rejection.
        assert str(reference_failure) == "POST_START_POLICY_REFERENCE_MISMATCH"
        assert reference_entries == ["checked"]  # No retry or replacement reference.
    original_failure = validation_failure  # Preserve format outcome during diagnosis.
    original_reference_failure = reference_failure  # Preserve reference outcome too.
    expected_phases = [  # Require setup success before deliberate copy alteration.
        "read_verified",  # Real PostgreSQL returned the original supported record.
        "connection_closed",  # The actual read connection closed normally.
        "altered_copy_created",  # Only then was the separate copy changed.
    ]
    assert phases == expected_phases  # No unrelated failure may satisfy this scenario.
    assert validation_entries == ["validated"]  # Exactly one real validation call.
    # Each scenario stops at its own gate without a normalized or fallback binding.
    assert comparison_entries == [] and comparison_passed is False  # Never compare.
    assert simulator_calls == []  # No actual simulator entry after rejection.
    assert inspect_context([original_start]) == original_binding  # Read-only diagnosis.
    with proof_connection(writer) as later_writer:  # Probe spent state without repair.
        assert claim(later_writer, approval_id, SECOND_EXECUTION) == 0  # Reject reuse.
    assert inspect_context([original_start]) == original_binding  # No terminal event.
    assert binding_acknowledged and consumption_acknowledged and consumption_verified
    # Either rejection leaves the earlier confirmed prerequisites intact.
    assert start_acknowledged is True and start_entries == [start_id]  # Original start.
    assert (
        lookup_entries == [policy_id] and lookup_connection.closed
    )  # No lookup retry.
    assert phases == expected_phases  # Diagnosis cannot repeat the injection sequence.
    assert validation_failure is original_failure  # No relabeling or resumed gate.
    assert validation_entries == ["validated"]  # Exactly one real validation call.
    assert reference_failure is original_reference_failure  # No diagnostic relabeling.
    if failure_kind in ("unsupported_format", "boolean_item"):  # No checked result.
        assert checked_binding is None and reference_entries == []  # No later gate.
    else:  # Keep the validated copy without promoting it to a matched reference.
        assert checked_binding == delivered_before  # No reference normalization.
        assert reference_entries == ["checked"]  # No resumed reference check.
        assert validation_failure is None  # Keep failure classifications separate.
    # Later storage observations cannot replace the rejected result.
    assert (
        comparison_entries == [] and comparison_passed is False
    )  # No late comparison.
    assert delivered_binding == delivered_before  # Never repair the altered result.
    assert (
        type(delivered_binding["schema_version"]) is int
    )  # Keep the real version type.
    assert delivered_binding[altered_field] == altered_value  # Preserve injected value.
    if failure_kind == "boolean_item":  # Detect normalization hidden by True == 1.
        assert type(delivered_binding["item_id"]) is bool  # Original fault remains.
        assert type(delivered_before["item_id"]) is bool  # Retained evidence too.
        assert type(real_bindings[0]["item_id"]) is int  # Real read stays unaltered.
        assert type(candidate_binding["item_id"]) is int  # Valid candidate stays valid.
    assert real_bindings == [original_binding]  # Original read evidence stays intact.
    assert candidate_binding == candidate_before  # Never rewrite candidate identity.
    assert candidate_request == {  # Preserve the original valid candidate input.
        "tool": "fixture_store",  # No tool substitution.
        "operation": "READ_ITEM",  # No operation substitution.
        "arguments": {"item_id": 1},  # No item substitution.
    }
    assert (  # Preserve the independent immutable original request context.
        snapshot.principal_id,  # Original synthetic principal.
        snapshot.tool,  # Original fixed tool.
        snapshot.operation,  # Original fixed read operation.
        snapshot.item_id,  # Original integer item 1.
    ) == original_context
    assert policy == original_policy and binding == original_binding  # No rewriting.
    assert start == original_start and simulator_calls == []  # No invocation evidence.
