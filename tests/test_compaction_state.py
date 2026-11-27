"""CT03: publish real compaction phases without ever faking completion."""
import os
os.environ.setdefault("APP_API_KEY", "client-key")
os.environ.setdefault("LLM_GATE_API_KEY", "gate-key")

import asyncio
import sqlite3
import hashlib
import sqlite3
import subprocess
import sys

import httpx
import pytest

from backend.app import main
from backend.app.compaction_state import (
    COMPACTION_PHASES,
    committed_phase,
    effective_commit,
    job_history,
    latest_phase,
    live_state,
    record_phase,
    recovered_commit,
)
from backend.app.config import Settings
from backend.app.context_observation import ObservationError
from backend.app.db import LATEST_SCHEMA_VERSION, connect, initialize


def setup_chat(tmp_path, **overrides):
    settings = Settings(_env_file=None, database_path=str(tmp_path / "db"), **overrides)
    initialize(settings.database_path)
    with connect(settings.database_path) as db:
        db.execute("INSERT INTO conversations (id,title,created_at,updated_at) VALUES ('c','chat','t','t')")
        for i in range(22):
            db.execute("INSERT INTO messages VALUES (?,?,?,?,?)",
                       (f"m{i:03}", "c", "user" if i % 2 == 0 else "assistant", f"fact {i}", f"{i:03}"))
    return settings


def mock_gate(monkeypatch, settings, *, response=None, count=None):
    import json
    calls = []

    async def resolve(_):
        if settings.model_control_enabled:
            return main.GateModel("model", "a" * 32, settings.llm_context_tokens)
        return "model"

    monkeypatch.setattr(main, "resolve_gate_model", resolve)
    monkeypatch.setattr(main, "require_model_capabilities", lambda *_: None)
    main.app.state.generation_limiter = asyncio.Semaphore(2)
    main.app.state.summary_tasks = set()

    def handle(request):
        payload = json.loads(request.content)
        calls.append((request.url.path, payload))
        if request.url.path.endswith("input_tokens"):
            return httpx.Response(200, json={"input_tokens": count(payload) if count else 100})
        if response:
            return response(payload)
        return httpx.Response(200, json={"choices": [
            {"finish_reason": "stop", "message": {"content": "saved facts"}}]})

    original = httpx.AsyncClient
    monkeypatch.setattr(main.httpx, "AsyncClient",
                        lambda **kw: original(transport=httpx.MockTransport(handle), **kw))
    return calls


def conversation(settings):
    with connect(settings.database_path) as db:
        return dict(db.execute("SELECT * FROM conversations WHERE id='c'").fetchone())


def test_migration_creates_phase_ledger_and_is_repeatable(tmp_path):
    path = str(tmp_path / "db")
    initialize(path)
    initialize(path)
    with connect(path) as db:
        versions = [row["version"] for row in db.execute("SELECT version FROM schema_migrations")]
        columns = {row["name"] for row in db.execute("PRAGMA table_info(compaction_states)")}
        observations = db.execute("PRAGMA table_info(context_observations)").fetchall()
    assert versions == list(range(1, LATEST_SCHEMA_VERSION + 1))
    assert {"state_id", "job_id", "conversation_id", "sequence", "source", "phase", "reason",
            "previous_summary_retained", "summary_revision_before", "summary_revision_after",
            "input_tokens_before", "input_tokens_after", "token_count_source",
            "created_at"} <= columns
    # CT03 must not alter the CT02 observation schema.
    assert {row["name"] for row in observations} >= {"snapshot_id", "outcome", "sequence"}


def test_phase_ledger_is_separate_from_observations(tmp_path):
    settings = setup_chat(tmp_path)
    record_phase(settings, job_id="j1", conversation_id="c", phase="queued", source="worker")
    with connect(settings.database_path) as db:
        states = db.execute("SELECT count(*) FROM compaction_states").fetchone()[0]
        observations = db.execute("SELECT count(*) FROM context_observations").fetchone()[0]
    assert (states, observations) == (1, 0)


def test_sequence_increases_per_job_and_orders_history(tmp_path):
    settings = setup_chat(tmp_path)
    assert record_phase(settings, job_id="j1", conversation_id="c", phase="queued", source="worker") == 1
    assert record_phase(settings, job_id="j1", conversation_id="c", phase="running", source="worker") == 2
    assert record_phase(settings, job_id="j2", conversation_id="c", phase="queued", source="request") == 1

    history = job_history(settings, "j1")
    assert [row["phase"] for row in history] == ["queued", "running"]
    assert [row["sequence"] for row in history] == [1, 2]


def test_retry_appends_rather_than_overwriting(tmp_path):
    settings = setup_chat(tmp_path)
    record_phase(settings, job_id="j1", conversation_id="c", phase="queued", source="worker")
    record_phase(settings, job_id="j1", conversation_id="c", phase="running", source="worker")
    record_phase(settings, job_id="j1", conversation_id="c", phase="failed", source="worker",
                 reason="length", previous_summary_retained=True)
    record_phase(settings, job_id="j1", conversation_id="c", phase="running", source="worker")

    assert [row["phase"] for row in job_history(settings, "j1")] == [
        "queued", "running", "failed", "running"]


def test_committed_requires_a_durable_revision(tmp_path):
    settings = setup_chat(tmp_path)
    with pytest.raises(ObservationError):
        record_phase(settings, job_id="j1", conversation_id="c", phase="committed", source="worker")
    with pytest.raises(ObservationError):
        record_phase(settings, job_id="j1", conversation_id="c", phase="committed",
                     source="worker", summary_revision_after=1, previous_summary_retained=1)
    assert job_history(settings, "j1") == []


def test_failure_cannot_claim_the_summary_was_replaced(tmp_path):
    settings = setup_chat(tmp_path)
    with pytest.raises(ObservationError):
        record_phase(settings, job_id="j1", conversation_id="c", phase="failed", source="worker",
                     previous_summary_retained=0)


def test_unknown_token_counts_cannot_carry_numbers(tmp_path):
    settings = setup_chat(tmp_path)
    with pytest.raises(ObservationError):
        record_phase(settings, job_id="j1", conversation_id="c", phase="running", source="worker",
                     input_tokens_before=100, token_count_source="unknown")
    record_phase(settings, job_id="j1", conversation_id="c", phase="running", source="worker",
                 input_tokens_before=100, token_count_source="estimated")
    assert latest_phase(settings, "j1")["input_tokens_before"] == 100


def test_unknown_phase_and_source_are_rejected(tmp_path):
    settings = setup_chat(tmp_path)
    assert COMPACTION_PHASES == ("queued", "running", "validating", "committed", "failed",
                                 "cancelled", "request_blocked")
    with pytest.raises(ObservationError):
        record_phase(settings, job_id="j", conversation_id="c", phase="done", source="worker")
    with pytest.raises(ObservationError):
        record_phase(settings, job_id="j", conversation_id="c", phase="queued", source="cron")


@pytest.mark.asyncio
async def test_successful_job_publishes_running_validating_committed(tmp_path, monkeypatch):
    settings = setup_chat(tmp_path)
    mock_gate(monkeypatch, settings)
    job_id = main.queue_roleplay_summary(settings, "c", force=True)

    # Queueing publishes "queued" only after the job row is durable.
    assert latest_phase(settings, job_id)["phase"] == "queued"
    await main.run_summary_job(settings, job_id)

    assert [row["phase"] for row in job_history(settings, job_id)] == [
        "queued", "running", "validating", "committed"]
    committed = committed_phase(settings, job_id)
    assert committed["summary_revision_after"] == conversation(settings)["summary_revision"]
    assert committed["previous_summary_retained"] == 0
    assert conversation(settings)["summary"] == "saved facts"


@pytest.mark.asyncio
async def test_committed_is_not_published_before_the_database_write(tmp_path, monkeypatch):
    settings = setup_chat(tmp_path)
    mock_gate(monkeypatch, settings)
    job_id = main.queue_roleplay_summary(settings, "c", force=True)
    seen: list[int | None] = []
    original = main.compaction_state.record_phase

    def spy(settings_arg, **kwargs):
        if kwargs["phase"] == "committed":
            with connect(settings.database_path) as db:
                row = db.execute("SELECT summary_revision FROM conversations WHERE id=?",
                                 (kwargs["conversation_id"],)).fetchone()
                seen.append(row["summary_revision"])
        return original(settings_arg, **kwargs)

    monkeypatch.setattr(main.compaction_state, "record_phase", spy)
    await main.run_summary_job(settings, job_id)

    # The durable revision already existed when "committed" was appended.
    assert seen == [1]


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["length", "malformed", "empty"])
async def test_invalid_summary_fails_and_keeps_the_previous_one(tmp_path, monkeypatch, bad):
    settings = setup_chat(tmp_path)
    with connect(settings.database_path) as db:
        db.execute("UPDATE conversations SET summary='previous facts',summary_up_to_message_id='m001'")

    def response(_payload):
        if bad == "malformed":
            return httpx.Response(200, json={"choices": {"invalid": 1}})
        choice = {"finish_reason": "length" if bad == "length" else "stop",
                  "message": {"content": " " if bad == "empty" else "partial"}}
        return httpx.Response(200, json={"choices": [choice]})

    mock_gate(monkeypatch, settings, response=response)
    job_id = main.queue_roleplay_summary(settings, "c", force=True)
    await main.run_summary_job(settings, job_id)

    history = job_history(settings, job_id)
    # Each retry appends its own attempt; every one of them must be a failure.
    assert "committed" not in [row["phase"] for row in history]
    assert [row["phase"] for row in history][0] == "queued"
    assert set(row["phase"] for row in history) == {"queued", "running", "validating", "failed"}
    assert history[-1]["reason"] == "invalid_summary"
    assert history[-1]["previous_summary_retained"] == 1
    assert committed_phase(settings, job_id) is None
    assert conversation(settings)["summary"] == "previous facts"


@pytest.mark.asyncio
async def test_timeout_is_cancelled_and_keeps_the_previous_summary(tmp_path, monkeypatch):
    settings = setup_chat(tmp_path, summary_job_timeout_seconds=0.05)
    with connect(settings.database_path) as db:
        db.execute("UPDATE conversations SET summary='previous facts'")

    async def slow(_payload):
        await asyncio.sleep(10)
    mock_gate(monkeypatch, settings, response=slow)
    job_id = main.queue_roleplay_summary(settings, "c", force=True)
    await main.run_summary_job(settings, job_id)

    last = job_history(settings, job_id)[-1]
    assert (last["phase"], last["reason"], last["previous_summary_retained"]) == (
        "failed", "timeout", 1)
    assert conversation(settings)["summary"] == "previous facts"


@pytest.mark.asyncio
async def test_manual_edit_during_the_run_never_publishes_committed(tmp_path, monkeypatch):
    settings = setup_chat(tmp_path)

    def response(_payload):
        # The user edits the summary while the model call is in flight.
        with connect(settings.database_path) as db:
            db.execute("""UPDATE conversations SET summary='manual edit',
                          summary_revision=summary_revision+1 WHERE id='c'""")
        return httpx.Response(200, json={"choices": [
            {"finish_reason": "stop", "message": {"content": "generated"}}]})

    mock_gate(monkeypatch, settings, response=response)
    job_id = main.queue_roleplay_summary(settings, "c", force=True)
    await main.run_summary_job(settings, job_id)

    history = job_history(settings, job_id)
    assert "committed" not in [row["phase"] for row in history]
    assert history[-1]["phase"] == "failed"
    assert history[-1]["reason"] == "summary_changed"
    assert history[-1]["previous_summary_retained"] == 1
    assert conversation(settings)["summary"] == "manual edit"


@pytest.mark.asyncio
async def test_owned_worker_publishes_nothing(tmp_path, monkeypatch):
    settings = setup_chat(tmp_path)
    mock_gate(monkeypatch, settings)
    job_id = main.queue_roleplay_summary(settings, "c", force=True)
    lock_dir = tmp_path / "db.summary-locks"
    lock_dir.mkdir()
    lock_path = lock_dir / hashlib.sha256(job_id.encode()).hexdigest()
    script = ("import fcntl,sys,time; f=open(sys.argv[1],'a'); fcntl.flock(f,fcntl.LOCK_EX);"
              " print('locked',flush=True); time.sleep(30)")
    process = subprocess.Popen([sys.executable, "-c", script, str(lock_path)],
                               stdout=subprocess.PIPE, text=True)
    try:
        assert process.stdout.readline().strip() == "locked"
        await main.run_summary_job(settings, job_id)
        # Only the queue-time phase exists; the owning worker published nothing.
        assert [row["phase"] for row in job_history(settings, job_id)] == ["queued"]
    finally:
        process.kill()
        process.wait()


@pytest.mark.asyncio
async def test_restart_publishes_exactly_one_commit(tmp_path, monkeypatch):
    settings = setup_chat(tmp_path)
    mock_gate(monkeypatch, settings)
    job_id = main.queue_roleplay_summary(settings, "c", force=True)
    with connect(settings.database_path) as db:
        db.execute("UPDATE summary_jobs SET status='running'")
    monkeypatch.setattr(main, "get_settings", lambda: settings)

    async with main.lifespan(main.app):
        await asyncio.gather(*list(main.app.state.summary_tasks))

    phases = [row["phase"] for row in job_history(settings, job_id)]
    assert phases.count("committed") == 1
    assert committed_phase(settings, job_id)["summary_revision_after"] == \
        conversation(settings)["summary_revision"]


@pytest.mark.asyncio
async def test_gate_failure_never_reports_a_commit(tmp_path, monkeypatch):
    settings = setup_chat(tmp_path, summary_job_max_attempts=1)

    def response(_payload):
        return httpx.Response(500, json={"error": "down"})
    mock_gate(monkeypatch, settings, response=response)
    job_id = main.queue_roleplay_summary(settings, "c", force=True)
    await main.run_summary_job(settings, job_id)

    assert committed_phase(settings, job_id) is None
    state = live_state(settings, "c")
    assert state["is_committed"] is False
    assert state["phase"] == "failed"
    # No earlier summary existed, so there was nothing to retain.
    assert state["previous_summary_retained"] is None
    assert state["has_previous_summary"] is False


@pytest.mark.asyncio
async def test_before_and_after_tokens_stay_unknown_without_a_comparable_measure(tmp_path, monkeypatch):
    settings = setup_chat(tmp_path)
    mock_gate(monkeypatch, settings, count=lambda _: 100)
    job_id = main.queue_roleplay_summary(settings, "c", force=True)
    await main.run_summary_job(settings, job_id)

    committed = committed_phase(settings, job_id)
    # The worker never measures in the same conditions as a chat request, so it
    # must not invent a before/after comparison.
    assert (committed["input_tokens_before"], committed["input_tokens_after"]) == (None, None)
    assert committed["token_count_source"] == "unknown"


@pytest.mark.asyncio
async def test_commit_failure_publishes_no_commit_and_keeps_previous_summary(tmp_path, monkeypatch):
    settings = setup_chat(tmp_path)
    mock_gate(monkeypatch, settings)
    with connect(settings.database_path) as db:
        db.execute("UPDATE conversations SET summary='previous facts'")
    job_id = main.queue_roleplay_summary(settings, "c", force=True)

    # Make the durable summary write itself fail.
    with connect(settings.database_path) as db:
        db.execute("""CREATE TRIGGER fail_summary_commit BEFORE UPDATE OF summary_revision
                      ON conversations WHEN NEW.summary_revision > OLD.summary_revision
                      BEGIN SELECT RAISE(ABORT,'disk I/O error'); END""")
    await main.run_summary_job(settings, job_id)

    assert committed_phase(settings, job_id) is None
    assert job_history(settings, job_id)[-1]["reason"] == "commit_failed"
    assert conversation(settings)["summary"] == "previous facts"
    assert conversation(settings)["summary_revision"] == 0


# --- boundary conditions 1-4 ------------------------------------------------

@pytest.mark.asyncio
async def test_request_budget_failure_never_contradicts_a_worker_commit(tmp_path, monkeypatch):
    """Condition 1: a request-side block is its own event, not the job's failure."""
    settings = setup_chat(tmp_path, max_history_messages=20, model_control_enabled=True,
                          llm_context_tokens=2000)
    job_id = main.queue_roleplay_summary(settings, "c", force=True)
    with connect(settings.database_path) as db:
        db.execute("UPDATE summary_jobs SET status='running' WHERE id=?", (job_id,))

    # Publish the request-side block exactly as prepare_chat_context does.
    main.publish_compaction_phase(settings, job_id, "request_blocked", source="request",
                                  reason="context_budget_exceeded",
                                  previous_summary_retained=None)

    phases = [row["phase"] for row in job_history(settings, job_id)]
    assert phases == ["queued", "request_blocked"]
    assert "failed" not in phases

    # A worker commit afterwards must still be accepted, with no contradiction.
    mock_gate(monkeypatch, settings)
    main.publish_compaction_phase(settings, job_id, "running", source="worker")
    main.publish_compaction_phase(settings, job_id, "validating", source="worker")
    main.publish_compaction_phase(settings, job_id, "committed", source="worker",
                                  summary_revision_after=1, previous_summary_retained=False)
    final = [row["phase"] for row in job_history(settings, job_id)]
    assert final.count("committed") == 1
    assert "failed" not in final


def test_a_job_cannot_report_failed_then_committed(tmp_path):
    """Condition 1: the ledger refuses the contradiction outright."""
    settings = setup_chat(tmp_path)
    record_phase(settings, job_id="j1", conversation_id="c", phase="queued", source="worker")
    record_phase(settings, job_id="j1", conversation_id="c", phase="running", source="worker")
    record_phase(settings, job_id="j1", conversation_id="c", phase="failed", source="worker",
                 reason="timeout", previous_summary_retained=None)

    with pytest.raises(ObservationError):
        record_phase(settings, job_id="j1", conversation_id="c", phase="committed",
                     source="worker", summary_revision_after=1,
                     previous_summary_retained=False)
    assert [row["phase"] for row in job_history(settings, "j1")] == ["queued", "running", "failed"]


def test_committed_requires_a_validated_attempt(tmp_path):
    """Condition 1: a commit cannot skip validation."""
    settings = setup_chat(tmp_path)
    record_phase(settings, job_id="j1", conversation_id="c", phase="queued", source="worker")
    record_phase(settings, job_id="j1", conversation_id="c", phase="running", source="worker")

    with pytest.raises(ObservationError):
        record_phase(settings, job_id="j1", conversation_id="c", phase="committed",
                     source="worker", summary_revision_after=1,
                     previous_summary_retained=False)


def test_request_blocked_is_request_owned_and_never_replaces_the_summary(tmp_path):
    settings = setup_chat(tmp_path)
    record_phase(settings, job_id="j1", conversation_id="c", phase="queued", source="worker")
    with pytest.raises(ObservationError):
        record_phase(settings, job_id="j1", conversation_id="c", phase="request_blocked",
                     source="worker", reason="context_budget_exceeded")
    with pytest.raises(ObservationError):
        record_phase(settings, job_id="j1", conversation_id="c", phase="request_blocked",
                     source="request", previous_summary_retained=False)
    record_phase(settings, job_id="j1", conversation_id="c", phase="request_blocked",
                 source="request", reason="context_budget_exceeded",
                 previous_summary_retained=True)
    assert latest_phase(settings, "j1")["phase"] == "request_blocked"


def test_retained_is_unknown_when_no_earlier_summary_existed(tmp_path):
    """Condition 2: nothing to retain is None, not a false 'replaced' claim."""
    settings = setup_chat(tmp_path)
    record_phase(settings, job_id="j1", conversation_id="c", phase="queued", source="worker")
    record_phase(settings, job_id="j1", conversation_id="c", phase="running", source="worker")
    record_phase(settings, job_id="j1", conversation_id="c", phase="failed", source="worker",
                 reason="timeout", previous_summary_retained=None)

    assert latest_phase(settings, "j1")["previous_summary_retained"] is None
    state = live_state(settings, "c")
    assert state["has_previous_summary"] is False
    assert state["previous_summary_retained"] is None


def test_retained_is_true_when_an_older_summary_survives(tmp_path):
    settings = setup_chat(tmp_path)
    with connect(settings.database_path) as db:
        db.execute("UPDATE conversations SET summary='older facts'")
        db.execute("""INSERT INTO summary_jobs
                      (id,conversation_id,through_message_id,status,created_at,updated_at)
                      VALUES ('j1','c','m001','failed','t','t')""")
    record_phase(settings, job_id="j1", conversation_id="c", phase="queued", source="worker")
    record_phase(settings, job_id="j1", conversation_id="c", phase="running", source="worker")
    record_phase(settings, job_id="j1", conversation_id="c", phase="failed", source="worker",
                 reason="timeout", previous_summary_retained=True)

    state = live_state(settings, "c")
    assert state["has_previous_summary"] is True
    assert state["previous_summary_retained"] is True


def test_rejects_non_boolean_retained(tmp_path):
    """Condition 2: 0/1 is ambiguous now, so only bools describe intent."""
    settings = setup_chat(tmp_path)
    with pytest.raises(ObservationError):
        record_phase(settings, job_id="j1", conversation_id="c", phase="queued",
                     source="worker", previous_summary_retained=1)


@pytest.mark.asyncio
async def test_lost_commit_ledger_row_is_recoverable_from_the_job_row(tmp_path, monkeypatch):
    """Condition 3: a durable commit is never invisible because a row was lost."""
    settings = setup_chat(tmp_path)
    mock_gate(monkeypatch, settings)
    job_id = main.queue_roleplay_summary(settings, "c", force=True)
    # Simulate the ledger append failing after the summary transaction committed.
    monkeypatch.setattr(main.compaction_state, "record_phase",
                        lambda *a, **k: (_ for _ in ()).throw(ObservationError("ledger down")))
    await main.run_summary_job(settings, job_id)
    monkeypatch.undo()

    assert committed_phase(settings, job_id) is None
    assert conversation(settings)["summary"] == "saved facts"
    recovered = recovered_commit(settings, job_id)
    assert recovered is not None and recovered["recovered"] is True
    effective = effective_commit(settings, job_id)
    assert effective["recovered"] is True
    assert effective["summary_revision_after"] == conversation(settings)["summary_revision"]
    state = live_state(settings, "c")
    assert state["is_committed"] is True
    assert state["commit_recovered"] is True
    assert state["phase"] == "committed"


def test_recovery_does_not_invent_a_commit_for_an_unfinished_job(tmp_path):
    """Condition 3: recovery is limited to jobs the DB says completed."""
    settings = setup_chat(tmp_path)
    with connect(settings.database_path) as db:
        db.execute("""INSERT INTO summary_jobs
                      (id,conversation_id,through_message_id,status,created_at,updated_at)
                      VALUES ('j1','c','m001','failed','t','t')""")

    assert recovered_commit(settings, "j1") is None
    assert effective_commit(settings, "j1") is None
    assert live_state(settings, "c")["is_committed"] is False


# --- condition 4: v26 rebuild safety ---------------------------------------

def _v25_database(path):
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    connection.executescript("""
        CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE context_observations (
            snapshot_id TEXT PRIMARY KEY, request_id TEXT NOT NULL, generation_id TEXT,
            conversation_id TEXT, sequence INTEGER NOT NULL CHECK(sequence >= 1),
            outcome TEXT NOT NULL CHECK(outcome IN
                ('sent','budget_exceeded','count_unavailable','context_changed','request_failed')),
            model_id TEXT NOT NULL, model_epoch TEXT, summary_revision INTEGER, context_limit INTEGER,
            input_tokens INTEGER, reserved_output_tokens INTEGER NOT NULL, safety_tokens INTEGER NOT NULL,
            remaining_tokens INTEGER, overflow_tokens INTEGER,
            token_count_source TEXT NOT NULL CHECK(token_count_source IN ('measured','estimated','unknown')),
            included_message_count INTEGER,
            omitted_uncompressed_count INTEGER CHECK(omitted_uncompressed_count IS NULL OR omitted_uncompressed_count = 0),
            created_at TEXT NOT NULL, UNIQUE(request_id, sequence));
        CREATE INDEX idx_context_observations_conversation
            ON context_observations(conversation_id, created_at);
    """)
    connection.execute("INSERT INTO schema_migrations(version) VALUES (25)")
    for index in range(3):
        connection.execute(
            """INSERT INTO context_observations
               (snapshot_id,request_id,conversation_id,sequence,outcome,model_id,context_limit,
                input_tokens,reserved_output_tokens,safety_tokens,remaining_tokens,overflow_tokens,
                token_count_source,included_message_count,omitted_uncompressed_count,created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'t')""",
            (f"s{index}", f"req{index}", "c", 1, "sent", "legacy-model", 16384, 500 + index,
             512, 512, 14000, 0, "measured", 2, 0))
    connection.commit()
    connection.close()


def test_v26_rebuild_preserves_rows_constraints_and_index(tmp_path):
    """Condition 4: the rebuilt table keeps its data, UNIQUE and index."""
    path = str(tmp_path / "db")
    _v25_database(path)
    initialize(path)

    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    try:
        rows = connection.execute(
            "SELECT snapshot_id,outcome,input_tokens FROM context_observations ORDER BY snapshot_id").fetchall()
        indexes = {row["name"] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='context_observations'")}
        table_sql = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='context_observations'").fetchone()["sql"]
        # CHECK constraints survived the rebuild.
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                """INSERT INTO context_observations
                   (snapshot_id,request_id,sequence,outcome,model_id,reserved_output_tokens,
                    safety_tokens,token_count_source,created_at)
                   VALUES ('bad','r',1,'delivered','m',0,0,'measured','t')""")
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                """INSERT INTO context_observations
                   (snapshot_id,request_id,sequence,outcome,model_id,reserved_output_tokens,
                    safety_tokens,token_count_source,omitted_uncompressed_count,created_at)
                   VALUES ('bad2','r2',1,'sent','m',0,0,'measured',7,'t')""")
        # UNIQUE(request_id, sequence) survived.
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                """INSERT INTO context_observations
                   (snapshot_id,request_id,sequence,outcome,model_id,reserved_output_tokens,
                    safety_tokens,token_count_source,created_at)
                   VALUES ('dup','req0',1,'sent','m',0,0,'measured','t')""")
    finally:
        connection.close()

    assert [tuple(row) for row in rows] == [
        ("s0", "sent", 500), ("s1", "sent", 501), ("s2", "sent", 502)]
    assert "idx_context_observations_conversation" in indexes
    assert "'counted'" in table_sql


def test_v26_rebuild_failure_leaves_v25_intact_and_is_retryable(tmp_path, monkeypatch):
    """Condition 4: a failed rebuild rolls back and can simply be retried."""
    path = str(tmp_path / "db")
    _v25_database(path)
    real_connect = sqlite3.connect
    state = {"fail": True}

    class FailingConnection(sqlite3.Connection):
        def execute(self, sql, *args):
            if state["fail"] and "INSERT INTO context_observations(" in sql:
                raise sqlite3.OperationalError("disk I/O error")
            return super().execute(sql, *args)

    def patched_connect(target):
        connection = real_connect(target, factory=FailingConnection)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    monkeypatch.setattr("backend.app.db.connect", patched_connect)
    with pytest.raises(sqlite3.OperationalError):
        initialize(path)

    # The version-25 table and its rows are untouched, and 26 was not recorded.
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    try:
        versions = [row["version"] for row in connection.execute("SELECT version FROM schema_migrations")]
        table = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='context_observations'").fetchone()["sql"]
        rows = connection.execute("SELECT count(*) AS n FROM context_observations").fetchone()["n"]
    finally:
        connection.close()
    assert 26 not in versions
    assert "'counted'" not in table
    assert rows == 3

    # Retrying with a healthy connection completes the migration.
    state["fail"] = False
    monkeypatch.undo()
    initialize(path)
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    try:
        assert 26 in [row["version"] for row in connection.execute("SELECT version FROM schema_migrations")]
        assert connection.execute("SELECT count(*) AS n FROM context_observations").fetchone()["n"] == 3
        assert "compaction_states" in {row["name"] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        connection.close()


def test_v26_records_version_last(tmp_path):
    """Condition 4: a half-applied migration is never marked complete."""
    path = str(tmp_path / "db")
    _v25_database(path)
    initialize(path)
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    try:
        versions = [row["version"] for row in connection.execute(
            "SELECT version FROM schema_migrations ORDER BY version")]
    finally:
        connection.close()
    assert versions == list(range(1, LATEST_SCHEMA_VERSION + 1))