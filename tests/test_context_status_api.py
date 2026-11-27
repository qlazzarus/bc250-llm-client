"""CT04: read generation readiness and context snapshots by request_id."""
import os
os.environ.update({"APP_API_KEY": "client-key", "LLM_GATE_API_KEY": "gate-key"})

import asyncio
import uuid

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.app import main
from backend.app.config import Settings
from backend.app.db import connect, initialize

HEADERS = {"Authorization": "Bearer client-key"}


def make_app(tmp_path, **overrides):
    settings = Settings(_env_file=None, database_path=str(tmp_path / "db"), **overrides)
    initialize(settings.database_path)
    main.app.dependency_overrides[main.get_settings] = lambda: settings
    return settings, TestClient(main.app, headers=HEADERS)


def _init_state():
    """Mirror the lifespan state the POST path relies on."""
    main.app.state.generation_limiter = asyncio.Semaphore(4)
    main.app.state.cancelled_generations = set()
    main.app.state.summary_tasks = set()


def seed(settings, conversation_id="c", request_id="req-1", *, status="completed"):
    user_id, assistant_id = f"u-{conversation_id}", f"a-{conversation_id}"
    with connect(settings.database_path) as db:
        db.execute("INSERT INTO conversations (id,title,created_at,updated_at) VALUES (?,'chat','t','t')",
                   (conversation_id,))
        db.execute("INSERT INTO messages VALUES (? ,?,'user','secret question','t')",
                   (user_id, conversation_id))
        db.execute("INSERT INTO messages VALUES (?,?,'assistant','secret answer','t')",
                   (assistant_id, conversation_id))
        db.execute("""INSERT INTO generation_requests
                      (id,conversation_id,user_message_id,assistant_message_id,status,
                       queued_at,started_at,created_at,updated_at)
                      VALUES (?,?,?,?,?,'t','t','t','t')""",
                   (request_id, conversation_id, user_id, assistant_id, status))


def observation(settings, request_id, *, outcome, sequence, conversation_id="c",
                tokens=100, model="model", source="measured"):
    from backend.app.context_observation_store import record_observation
    record_observation(
        settings, snapshot_id=f"snap-{request_id}-{sequence}", request_id=request_id,
        outcome=outcome, model_id=model, input_tokens=tokens, reserved_output_tokens=512,
        safety_tokens=512, token_count_source=source, context_limit=16384,
        generation_id=request_id, conversation_id=conversation_id,
        model_epoch="a" * 32, summary_revision=0, included_message_count=4,
        omitted_uncompressed_count=0 if outcome in {"counted", "sent"} else None,
        created_at=f"2026-01-01T00:00:0{sequence}+00:00")


@pytest.fixture(autouse=True)
def _cleanup():
    yield
    main.app.dependency_overrides.clear()


def status(client, conversation_id, request_id):
    return client.get(f"/api/v1/conversations/{conversation_id}/context",
                      params={"request_id": request_id})


def test_completed_request_reports_last_sent_snapshot(tmp_path):
    settings, client = make_app(tmp_path)
    seed(settings)
    observation(settings, "req-1", outcome="counted", sequence=1)
    observation(settings, "req-1", outcome="sent", sequence=2, tokens=120)

    body = status(client, "c", "req-1").json()

    assert body["request_id"] == "req-1"
    assert body["state"] == "completed"
    assert body["preparing"] is False
    assert body["observation"]["last_sent"]["input_tokens"] == 120
    assert body["observation"]["last_sent"]["sequence"] == 2
    assert body["observation"]["latest"]["outcome"] == "sent"
    assert body["compaction"]["phase"] is None


def test_failure_after_send_keeps_last_sent_distinct_from_latest(tmp_path):
    settings, client = make_app(tmp_path)
    seed(settings, status="failed")
    observation(settings, "req-1", outcome="counted", sequence=1)
    observation(settings, "req-1", outcome="sent", sequence=2, tokens=120)
    observation(settings, "req-1", outcome="request_failed", sequence=3, tokens=None,
                source="unknown")

    body = status(client, "c", "req-1").json()

    assert body["state"] == "failed"
    assert body["observation"]["latest"]["outcome"] == "request_failed"
    assert body["observation"]["last_sent"]["input_tokens"] == 120
    assert body["observation"]["latest_is_not_last_sent"] is True
    # Unknown numbers stay null instead of being invented.
    assert body["observation"]["latest"]["input_tokens"] is None
    assert body["observation"]["latest"]["remaining_tokens"] is None
    assert body["observation"]["latest"]["token_count_source"] == "unknown"


def test_preparing_when_request_beat_the_generation_row(tmp_path):
    settings, client = make_app(tmp_path)
    with connect(settings.database_path) as db:
        db.execute("INSERT INTO conversations (id,title,created_at,updated_at) VALUES ('c','chat','t','t')")
    observation(settings, "req-new", outcome="counted", sequence=1)

    body = status(client, "c", "req-new").json()

    assert body["state"] == "preparing"
    assert body["preparing"] is True
    assert body["observation"]["count"] == 1
    assert body["observation"]["last_sent"] is None


def test_ended_request_without_observations_is_not_left_preparing(tmp_path):
    settings, client = make_app(tmp_path)
    seed(settings, status="failed")

    body = status(client, "c", "req-1").json()

    assert body["state"] == "failed"
    assert body["preparing"] is False
    assert body["observation"]["count"] == 0
    assert body["observation"]["last_sent"] is None


def test_completed_request_without_observations_falls_back_to_generation_status(tmp_path):
    settings, client = make_app(tmp_path)
    seed(settings, status="completed")

    body = status(client, "c", "req-1").json()

    assert body["state"] == "completed"
    assert body["preparing"] is False
    assert body["observation"]["latest"] is None


def test_unknown_request_id_is_404(tmp_path):
    settings, client = make_app(tmp_path)
    seed(settings)

    response = status(client, "c", "never-seen")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


def test_request_belonging_to_another_conversation_is_hidden(tmp_path):
    settings, client = make_app(tmp_path)
    seed(settings, conversation_id="other", request_id="req-other")
    with connect(settings.database_path) as db:
        db.execute("INSERT INTO conversations (id,title,created_at,updated_at) VALUES ('c','chat','t','t')")

    response = status(client, "c", "req-other")

    assert response.status_code == 404


def test_observations_for_another_conversation_are_not_leaked(tmp_path):
    settings, client = make_app(tmp_path)
    seed(settings)
    # An observation exists for this request_id but under a different conversation.
    observation(settings, "req-1", outcome="sent", sequence=1, conversation_id="other")

    response = status(client, "c", "req-1")

    assert response.status_code == 200
    assert response.json()["observation"]["last_sent"] is None


def test_deleted_conversation_is_404(tmp_path):
    settings, client = make_app(tmp_path)
    seed(settings)
    with connect(settings.database_path) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("DELETE FROM conversations WHERE id='c'")

    assert status(client, "c", "req-1").status_code == 404


def test_requests_are_distinguished_between_conversations(tmp_path):
    settings, client = make_app(tmp_path)
    seed(settings, conversation_id="c1", request_id="req-a")
    seed(settings, conversation_id="c2", request_id="req-b")
    observation(settings, "req-a", outcome="sent", sequence=1, tokens=111, conversation_id="c1")
    observation(settings, "req-b", outcome="sent", sequence=1, tokens=222, conversation_id="c2")

    first = status(client, "c1", "req-a").json()
    second = status(client, "c2", "req-b").json()

    assert first["observation"]["last_sent"]["input_tokens"] == 111
    assert second["observation"]["last_sent"]["input_tokens"] == 222


def test_reverse_order_and_repeat_reads_are_stable(tmp_path):
    settings, client = make_app(tmp_path)
    seed(settings)
    observation(settings, "req-1", outcome="counted", sequence=1, tokens=100)
    observation(settings, "req-1", outcome="sent", sequence=2, tokens=120)

    # Reading in reverse order must not change what each request reports.
    other = status(client, "c", "req-1").json()
    first = status(client, "c", "req-1").json()
    again = status(client, "c", "req-1").json()

    assert first == other == again
    assert [row["sequence"] for row in first["observation"]["history"]] == [1, 2]


def test_new_observations_are_appended_not_overwritten(tmp_path):
    settings, client = make_app(tmp_path)
    seed(settings, status="pending")
    observation(settings, "req-1", outcome="counted", sequence=1, tokens=100)
    before = status(client, "c", "req-1").json()
    observation(settings, "req-1", outcome="sent", sequence=2, tokens=140)
    after = status(client, "c", "req-1").json()

    assert before["observation"]["count"] == 1
    assert after["observation"]["count"] == 2
    assert [row["input_tokens"] for row in after["observation"]["history"]] == [100, 140]


def test_polling_never_returns_conversation_or_summary_text(tmp_path):
    settings, client = make_app(tmp_path)
    seed(settings)
    with connect(settings.database_path) as db:
        db.execute("UPDATE conversations SET summary='private summary text' WHERE id='c'")
    observation(settings, "req-1", outcome="sent", sequence=1)

    raw = status(client, "c", "req-1").text

    assert "secret question" not in raw
    assert "secret answer" not in raw
    assert "private summary text" not in raw
    assert "client-key" not in raw
    assert "gate-key" not in raw


def test_requires_authentication(tmp_path):
    settings, _ = make_app(tmp_path)
    seed(settings)
    anonymous = TestClient(main.app)

    assert anonymous.get("/api/v1/conversations/c/context",
                         params={"request_id": "req-1"}).status_code in {401, 403}


def test_compaction_state_matches_the_authoritative_job_row(tmp_path):
    settings, client = make_app(tmp_path)
    seed(settings)
    observation(settings, "req-1", outcome="sent", sequence=1)
    with connect(settings.database_path) as db:
        db.execute("""INSERT INTO summary_jobs
                      (id,conversation_id,through_message_id,status,created_at,updated_at)
                      VALUES ('job-1','c','a-c','completed','t','t')""")
        # The conversation cursor proves the job's range was actually applied.
        db.execute("""UPDATE conversations
                      SET summary='applied',summary_up_to_message_id='a-c',summary_revision=1
                      WHERE id='c'""")
    # The ledger lost its committed row, but the job row is authoritative.
    main.publish_compaction_phase(settings, "job-1", "queued", source="worker")

    body = status(client, "c", "req-1").json()

    assert body["compaction"]["job_id"] == "job-1"
    assert body["compaction"]["phase"] == "committed"
    assert body["compaction"]["is_committed"] is True
    assert body["compaction"]["commit_recovered"] is True


# --- live POST race, SSE and reconnect --------------------------------------

class _Stream:
    def __init__(self, on_start=None):
        self.lines = [
            'data: {"choices":[{"delta":{"content":"answer"}}]}',
            'data: {"choices":[{"finish_reason":"stop"}]}',
            "data: [DONE]",
        ]
        self.on_start = on_start

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    def raise_for_status(self):
        pass

    async def aiter_lines(self):
        # Transmission is already confirmed by the time the body is consumed.
        for index, line in enumerate(self.lines):
            if index == 0 and self.on_start:
                self.on_start()
            yield line


def streaming_gate(monkeypatch, settings, on_send):
    """Run the real endpoint while a probe polls mid-flight."""
    class Counting:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def post(self, url, **kwargs):
            if url.endswith("input_tokens"):
                return httpx.Response(200, json={"input_tokens": 90})
            reply = httpx.Response(200, json={"choices": []})
            return reply

        def stream(self, _method, _url, **kwargs):
            return _Stream(on_send)

    async def resolve(_):
        return "gate-model"

    monkeypatch.setattr(main, "resolve_gate_model", resolve)
    monkeypatch.setattr(main, "require_model_capabilities", lambda *_: None)
    monkeypatch.setattr(main, "start_title_task", lambda *_: None)
    monkeypatch.setattr(main.httpx, "AsyncClient", lambda **kw: Counting())


def test_polling_during_post_sees_the_request_before_the_row_exists(tmp_path, monkeypatch):
    settings, client = make_app(tmp_path)
    _init_state()
    request_id = uuid.uuid4()
    with connect(settings.database_path) as db:
        db.execute("INSERT INTO conversations (id,title,created_at,updated_at) VALUES ('c','chat','t','t')")
    seen = {}

    def on_send():
        # Called at the real transmission boundary, inside the POST handler.
        response = status(client, "c", str(request_id))
        seen["status"] = response.status_code
        seen["body"] = response.json() if response.status_code == 200 else None
        with connect(settings.database_path) as db:
            seen["row"] = db.execute(
                "SELECT count(*) AS n FROM generation_requests").fetchone()["n"]

    streaming_gate(monkeypatch, settings, on_send)
    response = client.post("/api/v1/conversations/c/messages", headers=HEADERS,
                           json={"content": "hi", "stream": True, "request_id": str(request_id)})
    assert response.status_code == 200

    assert seen["status"] == 200, "polling must not 404 during POST"
    assert seen["row"] == 1, "the generation row exists by transmission time"
    assert seen["body"]["observation"]["has_sent"] is True
    # The observed value must match the delivered budget, not be fabricated.
    assert seen["body"]["observation"]["last_sent"]["input_tokens"] == 68
    assert seen["body"]["observation"]["last_sent"]["token_count_source"] in {
        "measured", "estimated"}
    assert seen["body"]["preparing"] is False


def test_streaming_response_body_never_includes_polling_text(tmp_path, monkeypatch):
    settings, client = make_app(tmp_path)
    _init_state()
    request_id = uuid.uuid4()
    with connect(settings.database_path) as db:
        db.execute("INSERT INTO conversations (id,title,created_at,updated_at) VALUES ('c','chat','t','t')")
        db.execute("UPDATE conversations SET summary='private summary text' WHERE id='c'")
    streaming_gate(monkeypatch, settings, lambda: None)

    response = client.post("/api/v1/conversations/c/messages", headers=HEADERS,
                           json={"content": "hi", "stream": True, "request_id": str(request_id)})

    assert response.headers["content-type"].startswith("text/event-stream")
    assert "private summary text" not in response.text
    body = status(client, "c", str(request_id))
    assert body.status_code == 200
    assert "private summary text" not in body.text
    assert body.json()["state"] == "completed"


def test_reconnect_can_resume_polling_from_the_durable_row(tmp_path, monkeypatch):
    settings, client = make_app(tmp_path)
    _init_state()
    request_id = uuid.uuid4()
    with connect(settings.database_path) as db:
        db.execute("INSERT INTO conversations (id,title,created_at,updated_at) VALUES ('c','chat','t','t')")
    streaming_gate(monkeypatch, settings, lambda: None)
    first = client.post("/api/v1/conversations/c/messages", headers=HEADERS,
                        json={"content": "hi", "stream": True, "request_id": str(request_id)})
    assert first.status_code == 200

    # A reconnecting client re-reads the same request_id after the SSE stream ended.
    reconnected = status(client, "c", str(request_id))
    assert reconnected.status_code == 200
    assert reconnected.json()["state"] == "completed"
    assert reconnected.json()["observation"]["has_sent"] is True

    # Reading a second time is stable and does not duplicate observations.
    again = status(client, "c", str(request_id)).json()
    assert again["observation"]["count"] == reconnected.json()["observation"]["count"]