"""Append-only storage for per-request context observations.

Each row is an immutable record of one counted payload. Rows are never updated
or overwritten: a retried request, a second compaction pass, or a failure that
follows a successful count appends a new row with the next ``sequence``.

``outcome`` separates a payload that was actually transmitted from one that was
only counted, so a report never presents an unsent budget as a delivered
request:

- ``counted``          preflight accepted the payload; not yet transmitted
- ``sent``             the gate accepted the transmission of that payload
- ``budget_exceeded``  preflight rejected it; the overflow is real but unsent
- ``count_unavailable`` the gate could not count it; tokens stay unknown
- ``context_changed``  epoch/revision/output reservation moved after counting
- ``request_failed``   the request ended without a completed answer
"""

from __future__ import annotations

import sqlite3
import uuid
from typing import Any

from .context_observation import (
    TOKEN_COUNT_SOURCES,
    ObservationError,
    evaluate_budget,
    send_mismatch_reasons,
)
from .db import connect

OBSERVATION_OUTCOMES: tuple[str, ...] = (
    "counted", "sent", "budget_exceeded", "count_unavailable", "context_changed", "request_failed")
# Outcomes whose numbers describe a strict full-history payload.
FULL_HISTORY_OUTCOMES: frozenset[str] = frozenset({"counted", "sent"})
MAX_APPEND_ATTEMPTS = 8


def _validate(*, outcome: str, token_count_source: str, input_tokens: int | None,
              context_limit: int | None, reserved_output_tokens: int, safety_tokens: int,
              omitted_uncompressed_count: int | None, model_id: str,
              request_id: str, sequence: int | None) -> None:
    if outcome not in OBSERVATION_OUTCOMES:
        raise ObservationError(f"unknown observation outcome: {outcome}")
    if token_count_source not in TOKEN_COUNT_SOURCES:
        raise ObservationError(f"unknown token count source: {token_count_source}")
    if not request_id:
        raise ObservationError("request_id is required")
    if sequence is not None and (type(sequence) is not int or sequence < 1):
        raise ObservationError("sequence must be a positive integer")
    if not model_id:
        raise ObservationError("model_id is required")
    if type(reserved_output_tokens) is not int or reserved_output_tokens < 0:
        raise ObservationError("reserved_output_tokens must be a non-negative integer")
    if type(safety_tokens) is not int or safety_tokens < 0:
        raise ObservationError("safety_tokens must be a non-negative integer")
    if context_limit is not None and (type(context_limit) is not int or context_limit <= 0):
        raise ObservationError("context_limit must be a positive integer or None")
    # A strict request never omits unsummarized history.
    if omitted_uncompressed_count not in (0, None):
        raise ObservationError("omitted_uncompressed_count must be 0 or None")
    if token_count_source == "unknown":
        if input_tokens is not None:
            raise ObservationError("unknown token count must not report input_tokens")
    elif type(input_tokens) is not int or input_tokens < 1:
        raise ObservationError("measured/estimated token count requires input_tokens")


def _insert(settings, values: dict[str, Any], sequence: int) -> None:
    with connect(settings.database_path) as db:
        db.execute("""INSERT INTO context_observations
            (snapshot_id,request_id,generation_id,conversation_id,sequence,outcome,model_id,
             model_epoch,summary_revision,context_limit,input_tokens,reserved_output_tokens,
             safety_tokens,remaining_tokens,overflow_tokens,token_count_source,
             included_message_count,omitted_uncompressed_count,created_at)
            VALUES (:snapshot_id,:request_id,:generation_id,:conversation_id,:sequence,:outcome,:model_id,
                    :model_epoch,:summary_revision,:context_limit,:input_tokens,:reserved_output_tokens,
                    :safety_tokens,:remaining_tokens,:overflow_tokens,:token_count_source,
                    :included_message_count,:omitted_uncompressed_count,:created_at)""",
                   {**values, "sequence": sequence})


def record_observation(settings, *, snapshot_id: str, request_id: str, outcome: str, model_id: str,
                       input_tokens: int | None, reserved_output_tokens: int, safety_tokens: int,
                       token_count_source: str, created_at: str, context_limit: int | None = None,
                       generation_id: str | None = None, conversation_id: str | None = None,
                       model_epoch: str | None = None, summary_revision: int | None = None,
                       included_message_count: int | None = None,
                       omitted_uncompressed_count: int | None = None) -> int:
    """Append one immutable observation and return its sequence number."""
    _validate(outcome=outcome, token_count_source=token_count_source, input_tokens=input_tokens,
              context_limit=context_limit, reserved_output_tokens=reserved_output_tokens,
              safety_tokens=safety_tokens, omitted_uncompressed_count=omitted_uncompressed_count,
              model_id=model_id, request_id=request_id, sequence=None)
    derived = evaluate_budget(context_limit=context_limit, input_tokens=input_tokens,
                              reserved_output_tokens=reserved_output_tokens,
                              safety_tokens=safety_tokens)
    values = {
        "snapshot_id": snapshot_id, "request_id": request_id, "generation_id": generation_id,
        "conversation_id": conversation_id, "outcome": outcome, "model_id": model_id,
        "model_epoch": model_epoch, "summary_revision": summary_revision,
        "context_limit": context_limit, "input_tokens": input_tokens,
        "reserved_output_tokens": reserved_output_tokens, "safety_tokens": safety_tokens,
        "remaining_tokens": derived.remaining_tokens, "overflow_tokens": derived.overflow_tokens,
        "token_count_source": token_count_source,
        "included_message_count": included_message_count,
        "omitted_uncompressed_count": omitted_uncompressed_count, "created_at": created_at,
    }
    _assert_request_identity(settings, values)
    # MAX(sequence)+1 with a UNIQUE(request_id,sequence) guard makes concurrent
    # appends for one request retry instead of overwriting each other.
    for _ in range(MAX_APPEND_ATTEMPTS):
        with connect(settings.database_path) as db:
            row = db.execute("SELECT COALESCE(MAX(sequence),0)+1 FROM context_observations WHERE request_id=?",
                             (request_id,)).fetchone()
        sequence = row[0]
        try:
            _insert(settings, values, sequence)
            return sequence
        except sqlite3.IntegrityError:
            continue
    raise ObservationError("could not append observation without collision")


def _assert_request_identity(settings, values: dict[str, Any]) -> None:
    """One request ID must not be silently relinked to another conversation."""
    with connect(settings.database_path) as db:
        row = db.execute("""SELECT conversation_id, generation_id FROM context_observations
                            WHERE request_id=? LIMIT 1""", (values["request_id"],)).fetchone()
    if row is None:
        return
    if values["conversation_id"] is not None and row["conversation_id"] not in (None, values["conversation_id"]):
        raise ObservationError("request_id already belongs to another conversation")
    if (values["generation_id"] is not None and row["generation_id"] is not None
            and row["generation_id"] != values["generation_id"]):
        raise ObservationError("request_id already belongs to another generation")


def observation_history(settings, request_id: str) -> list[dict[str, Any]]:
    """Every append for one request, oldest first."""
    with connect(settings.database_path) as db:
        rows = db.execute("""SELECT * FROM context_observations WHERE request_id=?
                             ORDER BY sequence""", (request_id,)).fetchall()
    return [_as_dict(row) for row in rows]


def previous_model_id(settings, request_id: str) -> str | None:
    """The last observed model for this request, used to inherit on failure."""
    with connect(settings.database_path) as db:
        row = db.execute("""SELECT model_id FROM context_observations
                            WHERE request_id=? AND model_id IS NOT NULL AND model_id <> 'unknown'
                            ORDER BY sequence DESC LIMIT 1""", (request_id,)).fetchone()
    return row["model_id"] if row else None


def latest_observation(settings, request_id: str) -> dict[str, Any] | None:
    with connect(settings.database_path) as db:
        row = db.execute("""SELECT * FROM context_observations WHERE request_id=?
                            ORDER BY sequence DESC LIMIT 1""", (request_id,)).fetchone()
    return _as_dict(row) if row else None


def last_sent_observation(settings, request_id: str) -> dict[str, Any] | None:
    """The most recent payload that actually reached the gate.

    ``MAX(sequence)`` is the latest event of any kind, so a failure appended
    after a successful send would otherwise be mistaken for the last budget.
    Readers that want the delivered budget must use this instead.
    """
    with connect(settings.database_path) as db:
        row = db.execute("""SELECT * FROM context_observations
                            WHERE request_id=? AND outcome='sent'
                            ORDER BY sequence DESC LIMIT 1""", (request_id,)).fetchone()
    return _as_dict(row) if row else None


def request_observation_status(settings, request_id: str) -> dict[str, Any] | None:
    """Summarize one request for CT04 without exposing conversation text."""
    history = observation_history(settings, request_id)
    if not history:
        return None
    sent = next((row for row in reversed(history) if row["outcome"] == "sent"), None)
    return {
        "request_id": request_id,
        "observation_count": len(history),
        "latest": history[-1],
        "latest_sequence": history[-1]["sequence"],
        "last_sent": sent,
        "last_sent_sequence": sent["sequence"] if sent else None,
        "has_sent": sent is not None,
        # True when the newest event is not a delivery, e.g. a failure after a send.
        "latest_is_not_last_sent": history[-1]["outcome"] != "sent",
    }


def _as_dict(row) -> dict[str, Any]:
    """Serialize a row, deriving ratios from C/I/O/S instead of inventing them."""
    result = dict(row)
    budget = evaluate_budget(context_limit=result.get("context_limit"),
                             input_tokens=result.get("input_tokens"),
                             reserved_output_tokens=result["reserved_output_tokens"],
                             safety_tokens=result["safety_tokens"])
    ratios = budget.ratios()
    result["ratios"] = {"input_percent": ratios.input_percent,
                        "occupancy_percent": ratios.occupancy_percent,
                        "headroom_percent": ratios.headroom_percent}
    result["input_parts"] = None
    result["input_parts_source"] = None
    return result


def observe_counted_payload(settings, *, target, outcome: str, model_id: str,
                            input_tokens: int | None, reserved_output_tokens: int,
                            safety_tokens: int, token_count_source: str,
                            send_epoch: str | None = None, send_revision: int | None = None,
                            included_message_count: int | None = None,
                            created_at: str | None = None) -> int:
    """Record what preflight counted, downgrading a send that no longer matches.

    ``outcome="counted"`` means only that the payload passed the strict check;
    transmission is confirmed separately with ``outcome="sent"``. A ``sent`` or
    ``counted`` row is downgraded to ``context_changed`` when ``send_epoch``/
    ``send_revision`` no longer reproduce the count-time target, so an unsent
    budget is never presented as a delivered request.

    The row is stored against ``request_id`` even when no generation row is
    attached yet, so CT04 can read request state during POST.
    """
    from datetime import UTC, datetime

    if outcome in FULL_HISTORY_OUTCOMES:
        reasons = send_mismatch_reasons(target, model_epoch=send_epoch,
                                        summary_revision=send_revision,
                                        reserved_output_tokens=reserved_output_tokens)
        if reasons:
            outcome = "context_changed"
    return record_observation(
        settings, snapshot_id=str(uuid.uuid4()), request_id=target.request_id, outcome=outcome,
        model_id=model_id, input_tokens=input_tokens,
        reserved_output_tokens=reserved_output_tokens, safety_tokens=safety_tokens,
        token_count_source=token_count_source,
        created_at=created_at or datetime.now(UTC).isoformat(),
        context_limit=getattr(settings, "llm_context_tokens", None),
        generation_id=target.generation_id, conversation_id=target.conversation_id,
        model_epoch=target.model_epoch, summary_revision=target.summary_revision,
        included_message_count=included_message_count,
        omitted_uncompressed_count=0 if outcome in FULL_HISTORY_OUTCOMES else None)