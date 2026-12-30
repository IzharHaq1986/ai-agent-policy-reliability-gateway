"""Temporary bounded thread-origin evidence; no ownership-policy changes."""

import json
import threading
import traceback
from pathlib import Path

import pytest

_LIMIT = 512  # Retain objects so recycled identifiers cannot confuse attribution.
_records = []
_snapshots = []
_overflow = False
_context = ("collection", "collection")
_original_start = threading.Thread.start
_previous = None


def _start(thread, *args, **kwargs):
    """Observe a launch attempt while preserving its return value and failure."""
    global _overflow
    record = None
    if len(_records) < _LIMIT:
        record = {
            "thread": thread,
            "origin": _context,
            "frames": [
                [Path(frame.filename).name[:120], frame.name[:120], frame.lineno]
                for frame in traceback.extract_stack(limit=11)[:-1]
            ],
            "result": "attempted",
        }
        _records.append(record)
    else:
        _overflow = True
    try:
        result = _original_start(thread, *args, **kwargs)
    except BaseException:
        if record is not None:
            record["result"] = "raised"
        raise
    if record is not None:
        record["result"] = "returned"
    return result


def _observe(node, phase):
    """Keep bounded changes in live thread objects, without joining or stopping."""
    global _previous, _overflow
    active = threading.enumerate()
    signature = frozenset(id(thread) for thread in active)
    if signature == _previous:
        return
    _previous = signature
    if len(_snapshots) >= _LIMIT:
        _overflow = True
        return
    rows = []
    for thread in active[:16]:
        record = next((r for r in _records if r["thread"] is thread), None)
        rows.append(
            {
                "token": next(
                    (i + 1 for i, r in enumerate(_records) if r["thread"] is thread),
                    None,
                ),
                "name": thread.name[:80],
                "daemon": thread.daemon,
                "origin": record["origin"] if record else "unobserved",
            }
        )
    _snapshots.append({"test": node, "phase": phase, "live": rows})
    if len(active) > 16:
        _overflow = True


def pytest_configure(config):
    """Install once before test collection; never create a diagnostic thread."""
    threading.Thread.start = _start
    _observe("collection", "configure")


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_runtest_protocol(item, nextitem):
    """Attribute launches to the current test, including its fixtures."""
    global _context
    node = item.nodeid.split("[", 1)[0][:240]
    _context = (node, "protocol")
    _observe(node, "before")
    try:
        yield
    finally:
        _observe(node, "after_teardown")
        _context = ("between_tests", "between_tests")


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item):
    """Label launches during setup without changing test execution."""
    global _context
    _context = (item.nodeid.split("[", 1)[0][:240], "setup")


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_call(item):
    """Label launches during call without changing test execution."""
    global _context
    _context = (item.nodeid.split("[", 1)[0][:240], "call")


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_teardown(item):
    """Label launches during teardown without changing test execution."""
    global _context
    _context = (item.nodeid.split("[", 1)[0][:240], "teardown")


def pytest_terminal_summary(terminalreporter):
    """Print bounded provenance, without source text, locals, or environment."""
    for snapshot in _snapshots:
        terminalreporter.write_line("THREAD_BOUNDARY=" + json.dumps(snapshot))
    for index, record in enumerate(_records):
        terminalreporter.write_line(
            "THREAD_ORIGIN="
            + json.dumps(
                {
                    "token": index + 1,
                    "origin": record["origin"],
                    "frames": record["frames"],
                    "start_result": record["result"],
                    "alive_at_summary": record["thread"].is_alive(),
                }
            )
        )
    terminalreporter.write_line("THREAD_TRACE_TRUNCATED=" + str(_overflow))


def pytest_unconfigure(config):
    """Restore only our own wrapper; do not overwrite another replacement."""
    if threading.Thread.start is _start:
        threading.Thread.start = _original_start
