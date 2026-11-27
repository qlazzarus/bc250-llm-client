"""Append-only ledger of compaction phases.

The ledger is separate from ``context_observations``: observations record what
one request counted, while this records how a summary job progressed. Rows are
never updated, so a retry or restart appends a new ``sequence`` instead of
rewriting history.

``committed`` is only written after the summary transaction actually committed.
Every other outcome leaves the previous good summary in place, which is why
``previous_summary_retained`` is recorded explicitly.
"""

from __future__ import annotations

import sqlite3
import uuid
from datetime import UTC, datetime
from typing import Any

from .context_observation import ObservationError
from .db import connect

COMPACTION_PHASES: tuple[str, ...] = (
    "queued", "running", "validating", "committed", "failed", "cancelled",
    # A request that could not get under budget while waiting on a job. It is a
    # request event, never the job's own outcome, so it cannot create the
    # contradiction "this job failed and then committed".
    "request_blocked")
COMPACTION_SOURCES: tuple[str, ...] = ("worker", "request")
# Phases that may only follow a durable write.
COMMITTED_PHASE = "committed"
# Creating the job is allowed from either side; its outcome is worker-owned.
QUEUED_PHASE = "queued"
WORKER_PHASES: frozenset[str] = frozenset(
    {"running", "validating", "committed", "failed", "cancelled"})
REQUEST_ONLY_PHASES: frozenset[str] = frozenset({"request_blocked"})
WORKER_TRANSITIONS: dict[str, frozenset[str | None]] = {
    # A retry legitimately starts again from a previous failure.
    "running": frozenset({None, QUEUED_PHASE, "failed", "cancelled"}),
    "validating": frozenset({"running"}),
    # Only a validated attempt may claim a durable commit.
    "committed": frozenset({"validating"}),
    "failed": frozenset({None, QUEUED_PHASE, "running", "validating"}),
    "cancelled": frozenset({None, QUEUED_PHASE, "running", "validating"}),
}
MAX_APPEND_ATTEMPTS = 8


def _validate(*, phase: str, source: str, job_id: str, conversation_id: str,
              reason: str | None, retained: bool | None, tokens_before: int | None,
              tokens_after: int | None, token_count_source: str,
              revision_before: int | None, revision_after: int | None) -> None:
    if phase not in COMPACTION_PHASES:
        raise ObservationError(f"unknown compaction phase: {phase}")
    if source not in COMPACTION_SOURCES:
        raise ObservationError(f"unknown compaction source: {source}")
    if not job_id or not conversation_id:
        raise ObservationError("job_id and conversation_id are required")
    if retained is not None and type(retained) is not bool:
        raise ObservationError("previous_summary_retained must be a bool or None")
    for value in (tokens_before, tokens_after):
        if value is not None and (type(value) is not int or value < 0):
            raise ObservationError("token counts must be non-negative integers or None")
    if any(type(value) is not int or value < 0 for value in (revision_before, revision_after)
           if value is not None):
        raise ObservationError("revisions must be non-negative integers or None")
    if token_count_source not in ("measured", "estimated", "unknown"):
        raise ObservationError(f"unknown token count source: {token_count_source}")
    if token_count_source == "unknown" and (tokens_before is not None or tokens_after is not None):
        raise ObservationError("unknown token count must not report token values")
    if phase == COMMITTED_PHASE:
        # A commit claim needs the revision it produced; otherwise it is a guess.
        if revision_after is None:
            raise ObservationError("committed requires summary_revision_after")
        # "retained" answers whether an older good summary survived. A first
        # summary has none to retain, so False is correct and 0/1 is ambiguous.
        if retained is not False:
            raise ObservationError("committed replaces the previous summary")
    if phase in {"failed", "cancelled"} and retained is False:
        # False would claim the older summary was replaced, which never happens
        # without a durable write. Use None when no older summary existed.
        raise ObservationError("a non-committed phase never replaces the previous summary")
    if phase == "request_blocked":
        # The job is untouched: whatever summary exists is still the good one.
        if source != "request":
            raise ObservationError("request_blocked is a request-side event")
        if retained is False:
            raise ObservationError("request_blocked never replaces the previous summary")
    if phase in WORKER_PHASES and source != "worker":
        raise ObservationError(f"{phase} is a worker-owned phase")
    if phase in REQUEST_ONLY_PHASES and source != "request":
        raise ObservationError(f"{phase} is a request-owned phase")


def record_phase(settings, *, job_id: str, conversation_id: str, phase: str, source: str,
                 reason: str | None = None, previous_summary_retained: bool | None = None,
                 summary_revision_before: int | None = None, summary_revision_after: int | None = None,
                 input_tokens_before: int | None = None, input_tokens_after: int | None = None,
                 token_count_source: str = "unknown", created_at: str | None = None,
                 state_id: str | None = None) -> int:
    """Append one phase transition and return its sequence for this job.

    A worker phase is refused when it would contradict the job's own history,
    so a job can never show ``failed`` followed by ``committed``.
    """
    _validate(phase=phase, source=source, job_id=job_id, conversation_id=conversation_id,
              reason=reason, retained=previous_summary_retained, tokens_before=input_tokens_before,
              tokens_after=input_tokens_after, token_count_source=token_count_source,
              revision_before=summary_revision_before, revision_after=summary_revision_after)
    if phase in WORKER_PHASES:
        # Request-side events describe a waiting request, not the job itself, so
        # they must not break the job's own phase chain.
        previous_phase = _last_worker_phase(settings, job_id)
        if previous_phase not in WORKER_TRANSITIONS[phase]:
            raise ObservationError(
                f"{phase} cannot follow {previous_phase} for job {job_id}")
    if phase == QUEUED_PHASE and latest_phase(settings, job_id) is not None:
        # A job is queued exactly once; a re-queue means a different job.
        raise ObservationError(f"queued already recorded for job {job_id}")
    values = {
        "state_id": state_id or str(uuid.uuid4()), "job_id": job_id,
        "conversation_id": conversation_id, "source": source, "phase": phase, "reason": reason,
        "previous_summary_retained": previous_summary_retained,
        "summary_revision_before": summary_revision_before,
        "summary_revision_after": summary_revision_after,
        "input_tokens_before": input_tokens_before, "input_tokens_after": input_tokens_after,
        "token_count_source": token_count_source,
        "created_at": created_at or datetime.now(UTC).isoformat(),
    }
    for _ in range(MAX_APPEND_ATTEMPTS):
        with connect(settings.database_path) as db:
            row = db.execute("SELECT COALESCE(MAX(sequence),0)+1 FROM compaction_states WHERE job_id=?",
                             (job_id,)).fetchone()
        sequence = row[0]
        try:
            with connect(settings.database_path) as db:
                db.execute("""INSERT INTO compaction_states
                    (state_id,job_id,conversation_id,sequence,source,phase,reason,
                     previous_summary_retained,summary_revision_before,summary_revision_after,
                     input_tokens_before,input_tokens_after,token_count_source,created_at)
                    VALUES (:state_id,:job_id,:conversation_id,:sequence,:source,:phase,:reason,
                            :previous_summary_retained,:summary_revision_before,:summary_revision_after,
                            :input_tokens_before,:input_tokens_after,:token_count_source,:created_at)""",
                           {**values, "sequence": sequence})
            return sequence
        except sqlite3.IntegrityError:
            continue
    raise ObservationError("could not append compaction phase without collision")


def job_history(settings, job_id: str) -> list[dict[str, Any]]:
    with connect(settings.database_path) as db:
        rows = db.execute("SELECT * FROM compaction_states WHERE job_id=? ORDER BY sequence",
                          (job_id,)).fetchall()
    return [dict(row) for row in rows]


def latest_phase(settings, job_id: str) -> dict[str, Any] | None:
    with connect(settings.database_path) as db:
        row = db.execute("SELECT * FROM compaction_states WHERE job_id=? ORDER BY sequence DESC LIMIT 1",
                         (job_id,)).fetchone()
    return dict(row) if row else None


def _last_worker_phase(settings, job_id: str) -> str | None:
    """The job's own last phase, ignoring request-side observations."""
    with connect(settings.database_path) as db:
        row = db.execute("""SELECT phase FROM compaction_states
                            WHERE job_id=? AND source='worker'
                            ORDER BY sequence DESC LIMIT 1""", (job_id,)).fetchone()
    return row["phase"] if row else None


def worker_history(settings, job_id: str) -> list[dict[str, Any]]:
    with connect(settings.database_path) as db:
        rows = db.execute("""SELECT * FROM compaction_states
                             WHERE job_id=? AND source='worker' ORDER BY sequence""",
                          (job_id,)).fetchall()
    return [dict(row) for row in rows]


def committed_phase(settings, job_id: str) -> dict[str, Any] | None:
    """The durable commit for this job, or None if it never committed."""
    with connect(settings.database_path) as db:
        row = db.execute("""SELECT * FROM compaction_states WHERE job_id=? AND phase='committed'
                            ORDER BY sequence DESC LIMIT 1""", (job_id,)).fetchone()
    return dict(row) if row else None


def recovered_commit(settings, job_id: str) -> dict[str, Any] | None:
    """Recover a commit that happened but whose ledger row was lost.

    ``summary_jobs.status='completed'`` is the authoritative record of a durable
    summary write, so it can stand in when appending ``committed`` failed. The
    result is flagged as recovered and never claims more than the DB shows.
    """
    with connect(settings.database_path) as db:
        job = db.execute("SELECT * FROM summary_jobs WHERE id=?", (job_id,)).fetchone()
        if not job or job["status"] != "completed" or not job["through_message_id"]:
            return None
        conversation = db.execute(
            "SELECT summary_revision,summary_up_to_message_id FROM conversations WHERE id=?",
            (job["conversation_id"],)).fetchone()
    if not conversation or conversation["summary_up_to_message_id"] != job["through_message_id"]:
        # The cursor does not point at this job's range, so it is not its commit.
        return None
    return {
        "state_id": None, "job_id": job_id, "conversation_id": job["conversation_id"],
        "sequence": None, "source": "worker", "phase": COMMITTED_PHASE, "reason": None,
        "previous_summary_retained": None, "summary_revision_before": None,
        "summary_revision_after": conversation["summary_revision"],
        "input_tokens_before": None, "input_tokens_after": None,
        "token_count_source": "unknown", "created_at": job["updated_at"],
        "recovered": True,
    }


def effective_commit(settings, job_id: str) -> dict[str, Any] | None:
    """The ledger commit if present, else the one recoverable from the DB."""
    recorded = committed_phase(settings, job_id)
    if recorded:
        return {**recorded, "recovered": False}
    return recovered_commit(settings, job_id)


def conversation_latest(settings, conversation_id: str) -> dict[str, Any] | None:
    with connect(settings.database_path) as db:
        row = db.execute("""SELECT * FROM compaction_states WHERE conversation_id=?
                            ORDER BY created_at DESC, sequence DESC LIMIT 1""",
                         (conversation_id,)).fetchone()
    return dict(row) if row else None


def live_state(settings, conversation_id: str) -> dict[str, Any]:
    """Describe a conversation, reconciled against the authoritative job row.

    ``summary_jobs.status`` and ``conversations.summary_revision`` are the source
    of truth. The ledger only explains how the job got there, so a missing or
    stale ledger row can never make the job look unfinished or finished early.
    """
    with connect(settings.database_path) as db:
        job = db.execute("""SELECT * FROM summary_jobs WHERE conversation_id=?
                            ORDER BY created_at DESC, id DESC LIMIT 1""",
                         (conversation_id,)).fetchone()
        conversation = db.execute(
            "SELECT summary_revision,summary_up_to_message_id,summary FROM conversations WHERE id=?",
            (conversation_id,)).fetchone()
    base = {"conversation_id": conversation_id,
            "summary_revision": conversation["summary_revision"] if conversation else None,
            "has_previous_summary": bool(conversation and conversation["summary"])}
    if job is None:
        return {**base, "job_id": None, "phase": None, "sequence": None, "reason": None,
                "previous_summary_retained": None, "committed_revision": None,
                "job_status": None, "is_committed": False, "commit_recovered": False,
                "is_terminal": True}
    phase = latest_phase(settings, job["id"])
    commit = effective_commit(settings, job["id"])
    committed_phase_name = commit is not None
    # A terminal job row outranks the ledger: the ledger may have lost a write,
    # but it must never hide a completed job behind its last non-terminal phase.
    if job["status"] == "completed":
        current_phase = COMMITTED_PHASE
    elif job["status"] == "failed":
        current_phase = "failed"
    elif phase is not None:
        current_phase = phase["phase"]
    else:
        current_phase = "queued" if job["status"] == "pending" else "running"
    return {
        **base,
        "job_id": job["id"],
        "phase": current_phase,
        "sequence": phase["sequence"] if phase else None,
        "reason": phase["reason"] if phase else job["error_message"],
        # SQLite stores booleans as 0/1, so normalize before publishing.
        "previous_summary_retained": (
            None if not phase or phase["previous_summary_retained"] is None
            else bool(phase["previous_summary_retained"]))
        if phase else (False if committed_phase_name else None),
        "committed_revision": commit["summary_revision_after"] if commit else None,
        "job_status": job["status"],
        # Commit is decided by durable state, not by the ledger row existing.
        "is_committed": committed_phase_name,
        "commit_recovered": bool(commit and commit.get("recovered")),
        "is_terminal": job["status"] in {"completed", "failed"},
    }