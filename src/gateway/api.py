"""Local authenticated HTTP boundary for the non-executing policy core."""

import inspect
import json
import logging
import os
import re
import secrets
from collections.abc import Callable
from datetime import UTC, datetime
from uuid import uuid4

from fastapi import FastAPI, Request
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect
from starlette.responses import JSONResponse

from gateway.audit import AuditEvent, build_audit_event
from gateway.json_validation import reject_constant as _reject_constant
from gateway.json_validation import unique_object as _unique_object
from gateway.policy import evaluate_request
from gateway.request_snapshot import RequestSnapshot, capture_request_snapshot

_TOKEN = re.compile(r"[A-Za-z0-9_-]{32,128}")
_BEARER = re.compile(r"Bearer ([A-Za-z0-9_-]{32,128})", re.IGNORECASE)
_JSON_TYPE = re.compile(
    r'application/json(?:\s*;\s*charset\s*=\s*(?:utf-8|"utf-8"))?\s*',
    re.IGNORECASE,
)
_MAX_BODY_BYTES = 4096
_LOG = logging.getLogger(__name__)  # Record attempt references without credentials.


def _error(status: int, code: str) -> JSONResponse:
    headers = {"WWW-Authenticate": "Bearer"} if status == 401 else None
    return JSONResponse(
        {"error": {"code": code}},
        status_code=status,
        headers=headers,
    )


def create_app(
    *,
    audit_sink: Callable[[AuditEvent], None] | None = None,
    request_sink: Callable[[str, RequestSnapshot, str], None] | None = None,
) -> FastAPI:
    """Create the local API with optional trusted audit delivery."""
    if audit_sink is not None:
        if (
            not callable(audit_sink)
            or inspect.iscoroutinefunction(audit_sink)
            or inspect.iscoroutinefunction(type(audit_sink).__call__)
        ):
            raise RuntimeError("Invalid audit sink configuration")

    if (
        request_sink is not None
    ):  # Submission always requires acknowledged policy audit.
        if (
            audit_sink is None
            or not callable(request_sink)
            or inspect.iscoroutinefunction(request_sink)
            or inspect.iscoroutinefunction(type(request_sink).__call__)
        ):
            raise RuntimeError("Invalid request sink configuration")

    token = os.environ.get("GATEWAY_API_TOKEN")
    if token is None or _TOKEN.fullmatch(token) is None:
        raise RuntimeError("Invalid gateway credential configuration")

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.exception_handler(Exception)
    async def unexpected_error(request: Request, exc: Exception) -> JSONResponse:
        return _error(500, "INTERNAL_ERROR")

    async def handle(request: Request, *, submit: bool) -> JSONResponse:
        # Share authentication and bounded parsing across both non-executing routes.
        authorization = request.headers.getlist("authorization")
        if len(authorization) != 1:
            return _error(401, "UNAUTHENTICATED")

        match = _BEARER.fullmatch(authorization[0])
        if match is None or not secrets.compare_digest(match.group(1), token):
            return _error(401, "UNAUTHENTICATED")

        content_types = request.headers.getlist("content-type")
        if len(content_types) != 1 or _JSON_TYPE.fullmatch(content_types[0]) is None:
            return _error(415, "UNSUPPORTED_MEDIA_TYPE")

        body = bytearray()
        try:
            async for chunk in request.stream():
                if len(chunk) > _MAX_BODY_BYTES - len(body):
                    return _error(413, "BODY_TOO_LARGE")
                body.extend(chunk)
        except ClientDisconnect:
            return _error(422, "INVALID_REQUEST")

        try:
            payload: object = json.loads(
                body.decode("utf-8"),
                object_pairs_hook=_unique_object,
                parse_constant=_reject_constant,
            )
        except (ValueError, RecursionError):
            return _error(422, "INVALID_REQUEST")

        result = evaluate_request(payload, principal_id="reliability-reader")
        # Generate an attempt reference before persistence; never recreate on failure.
        request_id = str(uuid4()) if submit else None
        if audit_sink is not None:
            event = build_audit_event(
                result,
                principal_id="reliability-reader",
                event_id=str(uuid4()),
                occurred_at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            )
            checked_sink: Callable[[AuditEvent], object] = audit_sink
            try:  # Audit acknowledgement must precede protected request storage.
                delivery_result = await run_in_threadpool(checked_sink, event)
                if delivery_result is not None:
                    raise RuntimeError("Invalid audit sink result")
            except Exception as exc:
                if not submit:
                    raise  # Preserve the existing policy route's exception behavior.
                _LOG.error(
                    "Submission audit acknowledgement unconfirmed: %s (%s)",
                    request_id,
                    type(exc).__name__,
                )
                return JSONResponse(
                    {"error": {"code": "AUDIT_UNCONFIRMED", "request_id": request_id}},
                    status_code=503,
                )  # Expose only the attempt reference, never driver details.
        if result["reason_code"] == "INVALID_REQUEST":
            return _error(422, "INVALID_REQUEST")

        if submit:
            if result["decision"] != "ALLOW":  # Policy cannot grant submission alone.
                return _error(403, "NOT_AUTHORIZED")
            snapshot = capture_request_snapshot(
                payload, principal_id="reliability-reader"
            )  # Reject extra fields and retain only checked immutable values.
            if not (
                snapshot.principal_id == "reliability-reader"
                and snapshot.tool == "fixture_store"
                and snapshot.operation == "READ_ITEM"
            ):  # Keep the submission grant separate from the policy decision.
                return _error(403, "NOT_AUTHORIZED")
            assert request_sink is not None and request_id is not None
            try:
                checked_writer: Callable[[str, RequestSnapshot, str], object] = (
                    request_sink
                )
                written = await run_in_threadpool(
                    checked_writer, request_id, snapshot, result["policy_version"]
                )
                if written is not None:
                    raise RuntimeError("Invalid request sink result")
            except Exception as exc:
                _LOG.error(
                    "Submission request acknowledgement unconfirmed: %s (%s)",
                    request_id,
                    type(exc).__name__,
                )
                return JSONResponse(
                    {
                        "error": {
                            "code": "REQUEST_WRITE_UNCONFIRMED",
                            "request_id": request_id,
                        }
                    },
                    status_code=503,
                )  # A failed acknowledgement may still leave a committed request.
            return JSONResponse(
                {
                    "request_id": request_id,
                    "status": "stored",
                    "execution_status": "not_executed",
                },
                status_code=201,
            )  # This receipt grants no approval or execution authority.
        return JSONResponse(result)

    @app.post("/v1/policy/evaluate", response_model=None)
    async def evaluate(request: Request) -> JSONResponse:
        return await handle(
            request, submit=False
        )  # Retain the original route contract.

    if (
        request_sink is not None
    ):  # Only explicit trusted composition exposes submission.

        @app.post("/v1/requests", response_model=None)
        async def submit_request(request: Request) -> JSONResponse:
            return await handle(request, submit=True)

    return app
