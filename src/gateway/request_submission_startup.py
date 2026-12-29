"""Opt-in authenticated request capture; no approval lifecycle or execution."""

import os  # Read configuration only when trusted setup invokes the factory.
from collections.abc import Callable  # Check the configured writer acknowledgement.
from uuid import uuid4  # Supply a validation-only identifier during setup.

from fastapi import FastAPI  # Describe the configured HTTP application.
from psycopg import ProgrammingError  # Normalize connection syntax errors.
from psycopg.conninfo import conninfo_to_dict  # Validate without database access.

from gateway.api import create_app  # Reuse authentication and bounded HTTP parsing.
from gateway.postgresql_audit_receiver import create_postgresql_audit_receiver
from gateway.postgresql_protected_request_writer import (
    protected_request_values,
    write_postgresql_protected_request,
)
from gateway.request_snapshot import RequestSnapshot  # Preserve immutable values.


def create_request_submission_app() -> FastAPI:
    """Require separate audit/request configuration and an explicit adapter version."""
    settings = []  # Retain server-owned settings without logging secrets.
    for name in ("GATEWAY_AUDIT_CONNINFO", "GATEWAY_REQUEST_CONNINFO"):
        value = os.environ.get(name)
        if value is None or not value.strip():
            raise RuntimeError("Invalid request submission configuration")
        try:
            conninfo_to_dict(value)  # Startup validates syntax, not database readiness.
        except (ProgrammingError, ValueError):
            raise RuntimeError("Invalid request submission configuration") from None
        settings.append(value)
    audit_conninfo, request_conninfo = (
        settings  # Keep role-specific connections separate.
    )
    adapter_version = os.environ.get("GATEWAY_REQUEST_ADAPTER_VERSION")
    try:
        protected_request_values(
            request_id=str(uuid4()),
            snapshot=RequestSnapshot(
                "reliability-reader", "fixture_store", "READ_ITEM", 1
            ),
            requester_actor_id="reliability-reader",
            policy_version="policy-core-v1",
            adapter_version=adapter_version,
        )  # Reuse the storage contract to reject missing or malformed versions.
    except ValueError:
        raise RuntimeError("Invalid request submission configuration") from None

    def store(request_id: str, snapshot: RequestSnapshot, policy_version: str) -> None:
        checked_writer: Callable[..., object] = write_postgresql_protected_request
        acknowledgement = checked_writer(
            request_conninfo,
            request_id=request_id,
            snapshot=snapshot,
            requester_actor_id="reliability-reader",  # Fixed service actor.
            policy_version=policy_version,
            adapter_version=adapter_version,  # Captured trusted version.
        )  # No retry: wait for commit and close.
        if acknowledgement is not None:
            raise RuntimeError("Invalid protected request acknowledgement")

    return create_app(
        audit_sink=create_postgresql_audit_receiver(audit_conninfo),
        request_sink=store,
    )  # Only this factory enables request capture; no simulator is connected.
