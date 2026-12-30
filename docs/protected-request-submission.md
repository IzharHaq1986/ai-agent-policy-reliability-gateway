# Opt-in protected request submission

The separate `gateway.request_submission_startup:create_request_submission_app`
factory adds authenticated `POST /v1/requests`. It stores an exact request;
it does not create a pending approval, reserve an item, or invoke a simulator.
The original factories and default container command do not expose this route.

## Trusted setup

Apply the existing migrations and provision the existing narrow application
roles through the administrator. No new migration or grant is required.
Configure these settings without putting credentials in shell history or logs:

| Setting | Meaning |
| --- | --- |
| `GATEWAY_API_TOKEN` | Existing server-configured service credential |
| `GATEWAY_AUDIT_CONNINFO` | Existing policy-audit writer connection |
| `GATEWAY_REQUEST_CONNINFO` | Protected request writer connection, using the existing `gateway_approval_request_writer` privileges |
| `GATEWAY_REQUEST_ADAPTER_VERSION` | Explicit server-owned adapter version, 1–64 characters matching the protected writer's contract |

There is no adapter-version default. The operator must select the value that
identifies the deployed synthetic adapter. A well-formed value does not prove
compatibility with a future approval contract. Startup checks syntax only;
it does not establish database availability, role privileges, or schema readiness.
The requester actor and policy principal are both the fixed service identity
`reliability-reader`. This credential does not identify a human approver.

With those settings already provisioned, explicitly select the new factory:

```sh
python -m uvicorn gateway.request_submission_startup:create_request_submission_app \
  --factory --app-dir src --host 127.0.0.1 --port 8000
```

Keep the existing deployment authentication and network protections. Selecting
this factory is an explicit deployment choice, not part of applying the patch.

## HTTP contract

Authenticate using the existing Bearer header. The body is exactly:

```json
{"tool":"fixture_store","operation":"READ_ITEM","arguments":{"item_id":42}}
```

The item must be an integer from 1 through 1000. Boolean values, extra fields,
client IDs, identity claims, and version claims are rejected. Existing media-type,
duplicate-header, body-size, and strict JSON parsing rules apply.

The application evaluates policy internally and requires its audit acknowledgement.
Only ALLOW can reach the separately restricted submission scope. The application
captures immutable values, generates the request UUID, and calls the existing
protected writer once. A successful commit and close yields HTTP 201:

```json
{"request_id":"<server-generated UUIDv4>","status":"stored","execution_status":"not_executed"}
```

A policy content error returns 422; a policy denial returns 403. Rejected
submissions do not create protected request rows. Policy decisions can still
be audited, including DENY. This milestone does not atomically link that audit
event to the request or create a policy-event request link.

## Failure and reconciliation

Audit acknowledgement failure returns HTTP 503 with `AUDIT_UNCONFIRMED` and
the server-generated attempt `request_id`; the protected writer is not called.
Request acknowledgement failure returns HTTP 503 with
`REQUEST_WRITE_UNCONFIRMED` and the original `request_id`. The response and
application log omit raw driver errors and credentials. An error is not a
successful storage receipt and does not prove rollback.

The request writer may have committed before a commit/close acknowledgement
failed. An authorized operator must query `gateway_approval.requests` by the
original request ID, using the existing protected reader, and compare captured
values. No public read/reconciliation endpoint is added. Do not infer absence
from a failed read. Do not automatically resubmit after an ambiguous outcome.
Each HTTP submission generates a new request identity; this endpoint has no
idempotency key or cross-request deduplication guarantee. It adds no rate limit
or retention policy; deployment workload limits remain an operator responsibility.

A request receipt creates no approval identity, trusted creation timestamp,
expiry, human decision, consumption, execution binding, start, or completion.
Trusted-time-dependent approval creation remains disabled.

## Verification

`tests/test_request_submission.py` checks HTTP, configuration, acknowledgement
ordering, rejection, and no automatic retry with controlled sinks.
`tests/test_request_submission_postgresql.py` uses the existing authenticated
PostgreSQL acceptance connections to independently read exact captured rows,
check no approval/execution records, and exercise duplicate IDs and a real close
followed by an injected error after commit. It skips without those connections.
The existing acceptance runner discovers both files automatically.


The real-process controls in `tests/test_api_startup_process.py` also select the
submission factory on a reserved loopback socket. They verify unauthenticated
rejection, one successful submission, an independently read exact request and
policy audit, unchanged approval/execution records, and bounded child cleanup.
The database-backed control requires the existing isolated acceptance connections;
a separate unauthenticated control runs without a database. These are disposable
HTTP tests, not endpoint activation, deployment, or proof of simulator call counts
inside another process.
