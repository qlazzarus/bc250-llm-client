"""CT02: persist one immutable budget observation per counted payload."""
import os
os.environ.setdefault("APP_API_KEY", "client-key")
os.environ.setdefault("LLM_GATE_API_KEY", "gate-key")

import threading
import sqlite3

import httpx
import pytest

from backend.app import main
from backend.app.config import Settings
from backend.app.context_observation import ObservationError, ObservationTarget
from backend.app.context_observation_store import (
    OBSERVATION_OUTCOMES,
    last_sent_observation,
    latest_observation,
    observation_history,
    record_observation,
    request_observation_status,
)
from backend.app.db import LATEST_SCHEMA_VERSION, connect, initialize

EPOCH = "a" * 32


def setup_chat(tmp_path, **overrides):
    settings = Settings(_env_file=None, database_path=str(tmp_path / "db"), **overrides)
    initialize(settings.database_path)
    with connect(settings.database_path) as db:
        db.execute("INSERT INTO conversations (id,title,created_at,updated_at) VALUES ('c','chat','t','t')")
        db.execute("INSERT INTO messages VALUES ('m0','c','user','hello','t')")
    return settings


def target(**overrides):
    values = dict(request_id="req-1", generation_id="req-1", conversation_id="c",
                  model_epoch=EPOCH, summary_revision=0, reserved_output_tokens=1024)
    values.update(overrides)
    return ObservationTarget(**values)


def record(settings, *, outcome="counted", input_tokens=100, source="measured", context_limit=16384,
           reserved_output_tokens=1024, safety_tokens=512, omitted=0, **overrides):
    values = dict(
        snapshot_id=overrides.pop("snapshot_id", f"s-{outcome}-{input_tokens}"),
        request_id=overrides.pop("request_id", "req-1"),
        generation_id=overrides.pop("generation_id", "req-1"),
        conversation_id=overrides.pop("conversation_id", "c"),
        outcome=outcome,
        model_id="model",
        model_epoch=overrides.pop("model_epoch", EPOCH),
        summary_revision=overrides.pop("summary_revision", 0),
        context_limit=context_limit,
        input_tokens=input_tokens,
        reserved_output_tokens=reserved_output_tokens,
        safety_tokens=safety_tokens,
        token_count_source=source,
        included_message_count=3,
        omitted_uncompressed_count=omitted,
        created_at="2026-11-21T00:00:00+00:00",
    )
    values.update(overrides)
    return record_observation(settings, **values)


def gate_client(count=None, fail=False):
    def handle(request):
        if fail:
            return httpx.Response(503, json={"error": "unavailable"})
        value = count(request) if callable(count) else (count or 100)
        return httpx.Response(200, json={"input_tokens": value})
    return httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="http://gate")


def payload(max_tokens=1024):
    return {"model": "model", "messages": [{"role": "user", "content": "hello"}],
            "max_tokens": max_tokens}


def test_migration_is_repeatable_and_keeps_existing_generation_rows(tmp_path):
    settings = Settings(_env_file=None, database_path=str(tmp_path / "db"))
    initialize(settings.database_path)
    with connect(settings.database_path) as db:
        db.execute("INSERT INTO conversations (id,title,created_at,updated_at) VALUES ('legacy','old','t','t')")
        db.execute("INSERT INTO messages VALUES ('lm','legacy','user','kept','t')")
        db.execute("""INSERT INTO generation_requests
                      (id,conversation_id,user_message_id,assistant_message_id,status,queued_at,created_at,updated_at)
                      VALUES ('g-legacy','legacy','lm',NULL,'completed','t','t','t')""")

    initialize(settings.database_path)
    initialize(settings.database_path)

    with connect(settings.database_path) as db:
        versions = [row["version"] for row in db.execute("SELECT version FROM schema_migrations")]
        legacy = db.execute("SELECT * FROM generation_requests WHERE id='g-legacy'").fetchone()
        columns = {row["name"] for row in db.execute("PRAGMA table_info(context_observations)")}
        table = db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='context_observations'").fetchone()
        kept = db.execute("SELECT content FROM messages WHERE id='lm'").fetchone()

    assert versions == list(range(1, LATEST_SCHEMA_VERSION + 1))
    assert LATEST_SCHEMA_VERSION == 26
    assert legacy["status"] == "completed"
    assert kept["content"] == "kept"
    assert table is not None
    assert {"snapshot_id", "request_id", "generation_id", "sequence", "outcome", "context_limit",
            "input_tokens", "reserved_output_tokens", "safety_tokens", "remaining_tokens",
            "overflow_tokens", "token_count_source", "model_id", "model_epoch", "summary_revision",
            "included_message_count", "omitted_uncompressed_count", "created_at"} <= columns


def test_v25_observation_table_upgrades_without_losing_rows(tmp_path):
    """An existing CT02 database keeps its rows when "counted" is added."""
    path = str(tmp_path / "db")
    connection = sqlite3.connect(path)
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
    """)
    connection.execute("INSERT INTO schema_migrations(version) VALUES (25)")
    connection.execute("""INSERT INTO context_observations
        (snapshot_id,request_id,conversation_id,sequence,outcome,model_id,context_limit,input_tokens,
         reserved_output_tokens,safety_tokens,remaining_tokens,overflow_tokens,token_count_source,
         included_message_count,omitted_uncompressed_count,created_at)
        VALUES ('old-1','old-req','c',1,'sent','legacy-model',16384,500,512,512,14860,0,'measured',2,0,'t')""")
    connection.commit()
    connection.close()

    initialize(path)

    settings = Settings(_env_file=None, database_path=path)
    history = observation_history(settings, "old-req")
    assert [(row["snapshot_id"], row["outcome"], row["input_tokens"]) for row in history] == [
        ("old-1", "sent", 500)]
    # The rebuilt table now accepts the new preflight outcome.
    assert record(settings, snapshot_id="new-1", outcome="counted",
                  request_id="old-req", generation_id="old-req") == 2


def test_existing_generation_api_contract_is_unchanged(tmp_path):
    settings = setup_chat(tmp_path)
    _, generation, _, _ = main.begin_generation("c", main.MessageCreate(content="next"), settings)

    shape = main.generation_dict(dict(generation))

    assert set(shape) == {
        "id", "conversation_id", "user_message_id", "assistant_message_id", "status", "error",
        "model_id", "requested_max_tokens", "estimated_input_tokens", "finish_reason", "usage",
        "queue_duration_ms", "generation_duration_ms", "queued_at", "started_at", "created_at",
        "updated_at",
    }
    assert "context" not in shape


@pytest.mark.asyncio
async def test_measured_source_records_exact_budget(tmp_path, monkeypatch):
    settings = setup_chat(tmp_path, model_control_enabled=True, llm_context_tokens=16384,
                          llm_context_safety_tokens=512)
    monkeypatch.setattr(main, "require_model_capabilities", lambda *_: None)
    async with gate_client(count=8192) as client:
        await main.check_payload_budget(settings, payload(), client,
                                        main.GateModel("model", EPOCH, 16384),
                                        observation=target())

    row = latest_observation(settings, "req-1")

    assert (row["token_count_source"], row["input_tokens"]) == ("measured", 8192)
    assert row["remaining_tokens"] == 16384 - 8192 - 1024 - 512
    assert row["overflow_tokens"] == 0
    assert row["context_limit"] == 16384
    # Preflight only counts; transmission is confirmed at the send boundary.
    assert row["outcome"] == "counted"


@pytest.mark.asyncio
async def test_disabled_model_control_reports_estimated_not_measured(tmp_path):
    settings = setup_chat(tmp_path, model_control_enabled=False, llm_context_tokens=16384,
                          llm_context_safety_tokens=512)
    async with gate_client() as client:
        counted = await main.check_payload_budget(settings, payload(), client, "model",
                                                  observation=target(model_epoch=None))

    row = latest_observation(settings, "req-1")

    assert row["token_count_source"] == "estimated"
    assert row["input_tokens"] == counted
    assert row["outcome"] == "counted"
    # An epoch that was never verified stays unknown instead of being invented.
    assert row["model_epoch"] is None


@pytest.mark.asyncio
async def test_count_failure_is_unknown_and_never_fabricates_zero(tmp_path, monkeypatch):
    settings = setup_chat(tmp_path, model_control_enabled=True, llm_context_tokens=16384)
    monkeypatch.setattr(main, "require_model_capabilities", lambda *_: None)
    async with gate_client(fail=True) as client:
        with pytest.raises(main.HTTPException):
            await main.check_payload_budget(settings, payload(), client,
                                            main.GateModel("model", EPOCH, 16384),
                                            observation=target())

    row = latest_observation(settings, "req-1")

    assert row["outcome"] == "count_unavailable"
    assert row["token_count_source"] == "unknown"
    assert row["input_tokens"] is None
    assert row["remaining_tokens"] is None and row["overflow_tokens"] is None
    assert row["ratios"]["input_percent"] is None


@pytest.mark.asyncio
async def test_budget_exceeded_keeps_overflow_but_is_not_a_sent_snapshot(tmp_path, monkeypatch):
    settings = setup_chat(tmp_path, model_control_enabled=True, llm_context_tokens=4096,
                          llm_context_safety_tokens=512)
    monkeypatch.setattr(main, "require_model_capabilities", lambda *_: None)
    async with gate_client(count=3800) as client:
        with pytest.raises(main.HTTPException) as error:
            await main.check_payload_budget(settings, payload(max_tokens=512), client,
                                            main.GateModel("model", EPOCH, 4096),
                                            observation=target())

    assert error.value.detail["code"] == "context_budget_exceeded"
    row = latest_observation(settings, "req-1")
    assert row["outcome"] == "budget_exceeded"
    assert row["input_tokens"] == 3800
    assert row["overflow_tokens"] == 3800 + 512 + 512 - 4096
    assert row["remaining_tokens"] == 0
    assert row["omitted_uncompressed_count"] is None


@pytest.mark.asyncio
async def test_summary_revision_change_is_not_confirmed_as_sent(tmp_path, monkeypatch):
    settings = setup_chat(tmp_path, model_control_enabled=True, llm_context_tokens=16384)
    monkeypatch.setattr(main, "require_model_capabilities", lambda *_: None)
    with connect(settings.database_path) as db:
        db.execute("UPDATE conversations SET summary_revision=4 WHERE id='c'")
    async with gate_client(count=100) as client:
        await main.check_payload_budget(settings, payload(), client,
                                        main.GateModel("model", EPOCH, 16384),
                                        observation=target(summary_revision=3))

    row = latest_observation(settings, "req-1")

    assert row["outcome"] == "context_changed"
    assert row["summary_revision"] == 3


@pytest.mark.asyncio
async def test_model_epoch_change_between_count_and_send_is_not_confirmed_as_sent(tmp_path, monkeypatch):
    settings = setup_chat(tmp_path, model_control_enabled=True, llm_context_tokens=16384)
    monkeypatch.setattr(main, "require_model_capabilities", lambda *_: None)
    async with gate_client(count=100) as client:
        await main.check_payload_budget(settings, payload(), client,
                                        main.GateModel("model", "b" * 32, 16384),
                                        observation=target(model_epoch=EPOCH))

    row = latest_observation(settings, "req-1")

    assert row["outcome"] == "context_changed"
    assert row["model_epoch"] == EPOCH


@pytest.mark.asyncio
async def test_reserved_output_mismatch_is_not_confirmed_as_sent(tmp_path):
    settings = setup_chat(tmp_path, model_control_enabled=False, llm_context_tokens=16384)
    async with gate_client() as client:
        await main.check_payload_budget(settings, payload(max_tokens=2048), client, "model",
                                        observation=target(reserved_output_tokens=1024))

    row = latest_observation(settings, "req-1")

    assert row["outcome"] == "context_changed"
    assert row["reserved_output_tokens"] == 2048


def test_request_failure_is_appended_without_rewriting_the_counted_row(tmp_path):
    settings = setup_chat(tmp_path)
    record(settings, outcome="counted")
    with connect(settings.database_path) as db:
        db.execute("""INSERT INTO generation_requests
                      (id,conversation_id,user_message_id,status,queued_at,created_at,updated_at)
                      VALUES ('req-1','c','m0','pending','t','t','t')""")

    main.mark_generation_terminal(settings, "req-1", "failed", "gate_unavailable", "down")

    history = observation_history(settings, "req-1")

    assert [row["outcome"] for row in history] == ["counted", "request_failed"]
    assert [row["sequence"] for row in history] == [1, 2]
    assert history[0]["input_tokens"] == 100
    assert history[1]["input_tokens"] is None
    assert history[1]["token_count_source"] == "unknown"
    # A failure inherits the model the same request actually used.
    assert history[1]["model_id"] == "model"


def test_failure_before_any_count_appends_nothing(tmp_path):
    settings = setup_chat(tmp_path)
    with connect(settings.database_path) as db:
        db.execute("""INSERT INTO generation_requests
                      (id,conversation_id,user_message_id,status,queued_at,created_at,updated_at)
                      VALUES ('never-counted','c','m0','pending','t','t','t')""")

    main.mark_generation_terminal(settings, "never-counted", "failed", "gate_unavailable", "down")

    assert observation_history(settings, "never-counted") == []


def test_pre_and_post_compaction_observations_are_both_retained(tmp_path):
    settings = setup_chat(tmp_path)
    record(settings, input_tokens=900, summary_revision=2, snapshot_id="before")
    record(settings, input_tokens=200, summary_revision=3, snapshot_id="after")

    history = observation_history(settings, "req-1")

    assert [(row["sequence"], row["input_tokens"], row["summary_revision"]) for row in history] == [
        (1, 900, 2), (2, 200, 3)]
    assert latest_observation(settings, "req-1")["input_tokens"] == 200


def test_duplicate_request_id_appends_instead_of_overwriting(tmp_path):
    settings = setup_chat(tmp_path)
    first = record(settings, snapshot_id="a", input_tokens=100)
    second = record(settings, snapshot_id="b", input_tokens=100)

    assert first != second
    assert len(observation_history(settings, "req-1")) == 2


def test_same_request_id_cannot_be_relinked_to_another_conversation(tmp_path):
    settings = setup_chat(tmp_path)
    record(settings)

    with pytest.raises(ObservationError):
        record(settings, snapshot_id="other", conversation_id="another")
    with pytest.raises(ObservationError):
        record(settings, snapshot_id="other-2", generation_id="g-other")


def test_concurrent_records_for_one_request_do_not_collide_or_overwrite(tmp_path):
    settings = setup_chat(tmp_path)
    record(settings, snapshot_id="seed")
    errors = []

    def worker(index):
        try:
            record(settings, snapshot_id=f"c{index}", input_tokens=100 + index)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(index,)) for index in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    history = observation_history(settings, "req-1")

    assert not errors
    assert len(history) == 7
    assert [row["sequence"] for row in history] == list(range(1, 8))
    assert len({row["snapshot_id"] for row in history}) == 7


def test_distinct_requests_keep_their_own_snapshots(tmp_path):
    settings = setup_chat(tmp_path)
    record(settings, request_id="req-a", generation_id="req-a", input_tokens=111)
    record(settings, request_id="req-b", generation_id="req-b", input_tokens=222)

    assert latest_observation(settings, "req-a")["input_tokens"] == 111
    assert latest_observation(settings, "req-b")["input_tokens"] == 222


def test_sent_strict_snapshot_records_zero_omissions(tmp_path):
    settings = setup_chat(tmp_path)
    record(settings, outcome="sent")

    row = latest_observation(settings, "req-1")

    assert row["outcome"] == "sent"
    assert row["omitted_uncompressed_count"] == 0
    with pytest.raises((ObservationError, ValueError)):
        record(settings, snapshot_id="bad", omitted=1)


def test_unsent_outcomes_never_claim_zero_omissions(tmp_path):
    settings = setup_chat(tmp_path)
    record(settings, snapshot_id="over", outcome="budget_exceeded", omitted=None)

    assert latest_observation(settings, "req-1")["omitted_uncompressed_count"] is None


# --- CT02 boundary conditions ----------------------------------------------

def test_counted_preflight_is_not_reported_as_transmitted(tmp_path, monkeypatch):
    """Condition 1: a passed preflight check alone must never read as delivered."""
    settings = setup_chat(tmp_path, model_control_enabled=True, llm_context_tokens=16384,
                          llm_context_safety_tokens=512)
    monkeypatch.setattr(main, "require_model_capabilities", lambda *_: None)
    import asyncio

    async def run():
        async with gate_client(count=100) as client:
            await main.check_payload_budget(settings, payload(), client,
                                            main.GateModel("model", EPOCH, 16384),
                                            observation=target())
    asyncio.run(run())

    history = observation_history(settings, "req-1")
    assert [row["outcome"] for row in history] == ["counted"]
    assert last_sent_observation(settings, "req-1") is None
    status = request_observation_status(settings, "req-1")
    assert status["has_sent"] is False and status["latest_is_not_last_sent"] is True


def test_latest_event_is_distinguished_from_last_sent(tmp_path):
    """Condition 2: MAX(sequence) is the newest event, not the delivered budget."""
    settings = setup_chat(tmp_path)
    record(settings, snapshot_id="c1", outcome="counted", input_tokens=900)
    record(settings, snapshot_id="s1", outcome="sent", input_tokens=900)
    record(settings, snapshot_id="f1", outcome="request_failed", input_tokens=None,
           source="unknown", omitted=None)

    latest = latest_observation(settings, "req-1")
    sent = last_sent_observation(settings, "req-1")
    status = request_observation_status(settings, "req-1")

    assert (latest["outcome"], latest["sequence"]) == ("request_failed", 3)
    assert (sent["outcome"], sent["sequence"], sent["input_tokens"]) == ("sent", 2, 900)
    assert status["latest_sequence"] == 3
    assert status["last_sent_sequence"] == 2
    assert status["has_sent"] is True
    assert status["latest_is_not_last_sent"] is True


def test_failure_without_prior_observation_is_explicitly_unknown(tmp_path):
    """Condition 3: nothing to inherit means the model is unknown, not invented."""
    settings = setup_chat(tmp_path)
    with connect(settings.database_path) as db:
        db.execute("""INSERT INTO generation_requests
                      (id,conversation_id,user_message_id,status,queued_at,created_at,updated_at)
                      VALUES ('fresh','c','m0','pending','t','t','t')""")
        db.execute("""INSERT INTO context_observations
                      (snapshot_id,request_id,conversation_id,sequence,outcome,model_id,
                       reserved_output_tokens,safety_tokens,token_count_source,created_at)
                      VALUES ('n1','fresh','c',1,'count_unavailable','unknown',0,0,'unknown','t')""")

    main.mark_generation_terminal(settings, "fresh", "failed", "gate_unavailable", "down")

    row = latest_observation(settings, "fresh")
    assert row["outcome"] == "request_failed"
    assert row["model_id"] == "unknown"


def test_request_status_is_available_before_a_generation_row_exists(tmp_path):
    """Condition 4: CT04 can answer during POST without a generation row."""
    settings = setup_chat(tmp_path)
    record(settings, snapshot_id="early", outcome="counted", input_tokens=42)
    with connect(settings.database_path) as db:
        assert db.execute("SELECT 1 FROM generation_requests WHERE id='req-1'").fetchone() is None

    status = request_observation_status(settings, "req-1")

    assert status is not None
    assert status["observation_count"] == 1
    assert status["latest"]["input_tokens"] == 42
    assert status["has_sent"] is False
    # Unknown request IDs return None so CT04 can tell "not started" from "unknown".
    assert request_observation_status(settings, "never-seen") is None


def test_missing_observation_does_not_imply_a_stuck_preparing_state(tmp_path):
    """Condition 4: a lost observation leaves the generation row as the source of truth."""
    settings = setup_chat(tmp_path)

    async def fail_recording(*_args, **_kwargs):
        raise sqlite3.OperationalError("disk full")

    with connect(settings.database_path) as db:
        db.execute("""INSERT INTO generation_requests
                      (id,conversation_id,user_message_id,status,queued_at,created_at,updated_at)
                      VALUES ('lost','c','m0','completed','t','t','t')""")

    assert request_observation_status(settings, "lost") is None
    with connect(settings.database_path) as db:
        row = db.execute("SELECT status FROM generation_requests WHERE id='lost'").fetchone()
    # CT04 must fall back to this terminal status rather than waiting forever.
    assert row["status"] == "completed"


def test_unknown_outcome_names_are_rejected(tmp_path):
    settings = setup_chat(tmp_path)

    assert OBSERVATION_OUTCOMES == (
        "counted", "sent", "budget_exceeded", "count_unavailable", "context_changed",
        "request_failed")
    with pytest.raises(ObservationError):
        record(settings, outcome="delivered")


# --- real request path ------------------------------------------------------

REQUEST_ID = "72c3ce72-04e3-48cc-b82f-ae27ab99dc4a"


def wire_request(monkeypatch, settings, *, count=123, completion_status=200):
    async def resolve(_settings):
        return main.GateModel("model", EPOCH, 16384)

    monkeypatch.setattr(main, "resolve_gate_model", resolve)
    monkeypatch.setattr(main, "require_model_capabilities", lambda *_: None)
    monkeypatch.setattr(main, "start_title_task", lambda *_: None)
    monkeypatch.setattr(main, "start_wiki_memory_task", lambda *_: None)
    main.app.state.cancelled_generations = set()
    main.app.state.summary_tasks = set()
    import asyncio
    main.app.state.generation_limiter = asyncio.Semaphore(2)

    def handle(request):
        if request.url.path.endswith("/input_tokens"):
            return httpx.Response(200, json={"input_tokens": count})
        if completion_status != 200:
            return httpx.Response(completion_status, json={"error": "down"})
        return httpx.Response(200, json={"choices": [
            {"finish_reason": "stop", "message": {"content": "answer"}}]})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(main.httpx, "AsyncClient",
                        lambda **kw: real_client(transport=httpx.MockTransport(handle), **kw))

    async def post(client):
        return await client.post(f"/api/v1/conversations/c/messages",
                                 headers={"Authorization": "Bearer client-key"},
                                 json={"content": "hi", "stream": False, "request_id": REQUEST_ID})

    return real_client, post


@pytest.mark.asyncio
async def test_real_send_persists_snapshot_against_request_id(tmp_path, monkeypatch):
    settings = setup_chat(tmp_path, model_control_enabled=True, llm_context_tokens=16384,
                          llm_context_safety_tokens=512)
    real_client, post = wire_request(monkeypatch, settings, count=123)
    main.app.dependency_overrides[main.get_settings] = lambda: settings
    try:
        async with real_client(transport=httpx.ASGITransport(app=main.app),
                               base_url="http://client") as client:
            response = await post(client)
    finally:
        main.app.dependency_overrides.clear()

    assert response.status_code == 200
    history = observation_history(settings, REQUEST_ID)
    # Preflight counts the payload, and only the accepted send confirms delivery.
    assert [row["outcome"] for row in history] == ["counted", "sent"]
    row = history[-1]
    assert row["generation_id"] == REQUEST_ID
    assert row["conversation_id"] == "c"
    assert row["input_tokens"] == 123
    assert row["token_count_source"] == "measured"
    assert row["omitted_uncompressed_count"] == 0
    assert row["model_epoch"] == EPOCH
    assert row["summary_revision"] == 0
    assert row["remaining_tokens"] == 16384 - 123 - 1024 - 512


@pytest.mark.asyncio
async def test_real_failed_send_keeps_counted_row_and_appends_failure(tmp_path, monkeypatch):
    settings = setup_chat(tmp_path, model_control_enabled=True, llm_context_tokens=16384,
                          llm_context_safety_tokens=512)
    real_client, post = wire_request(monkeypatch, settings, count=123, completion_status=503)
    main.app.dependency_overrides[main.get_settings] = lambda: settings
    try:
        async with real_client(transport=httpx.ASGITransport(app=main.app),
                               base_url="http://client") as client:
            response = await post(client)
    finally:
        main.app.dependency_overrides.clear()

    assert response.status_code >= 400
    history = observation_history(settings, REQUEST_ID)
    # The gate rejected the transmission, so no "sent" row is ever claimed.
    assert [row["outcome"] for row in history] == ["counted", "request_failed"]
    assert history[0]["input_tokens"] == 123
    with connect(settings.database_path) as db:
        status = db.execute("SELECT status FROM generation_requests WHERE id=?",
                            (REQUEST_ID,)).fetchone()["status"]
    assert status == "failed"


@pytest.mark.asyncio
async def test_replayed_completed_request_does_not_duplicate_its_snapshot(tmp_path, monkeypatch):
    settings = setup_chat(tmp_path, model_control_enabled=True, llm_context_tokens=16384,
                          llm_context_safety_tokens=512)
    real_client, post = wire_request(monkeypatch, settings, count=123)
    main.app.dependency_overrides[main.get_settings] = lambda: settings
    try:
        async with real_client(transport=httpx.ASGITransport(app=main.app),
                               base_url="http://client") as client:
            first = await post(client)
            second = await post(client)
    finally:
        main.app.dependency_overrides.clear()

    assert first.status_code == 200 and second.status_code == 200
    assert second.json()["replayed"] is True
    # A replay returns the stored answer; it must not re-count or overwrite the snapshot.
    assert [row["outcome"] for row in observation_history(settings, REQUEST_ID)] == ["counted", "sent"]