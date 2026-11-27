"""Context observation contract: report only observed C/I/O/S numbers."""
import os
os.environ.setdefault("APP_API_KEY", "client-key")
os.environ.setdefault("LLM_GATE_API_KEY", "gate-key")

import httpx
import pytest
from pydantic import ValidationError

from backend.app import main
from backend.app.config import Settings
from backend.app.context_observation import (
    ContextSnapshot,
    ObservationError,
    ObservationScope,
    budget_of,
    build_snapshot,
    is_stale,
    percent,
    snapshot_payload,
    stale_reasons,
)


def observed(**overrides):
    values = dict(
        snapshot_id="s1",
        conversation_id="c",
        generation_id="g1",
        model_id="model",
        model_epoch="a" * 32,
        summary_revision=3,
        context_limit=16384,
        input_tokens=8192,
        reserved_output_tokens=2048,
        safety_tokens=512,
        token_count_source="measured",
        included_message_count=4,
        omitted_uncompressed_count=0,
        phase="committed",
        job_id="job",
        sequence=7,
        updated_at="2026-11-21T00:00:00+00:00",
    )
    values.update(overrides)
    return build_snapshot(**values)


@pytest.mark.parametrize("context_limit,input_tokens,output,safety,remaining,occupancy", [
    (4096, 1024, 1024, 512, 1536, 62.5),
    (4096, 2048, 1024, 512, 512, 87.5),
    (16384, 8192, 2048, 512, 5632, 65.6),
])
def test_budget_segments_stay_inside_the_model_window(context_limit, input_tokens, output, safety,
                                                      remaining, occupancy):
    snapshot = observed(context_limit=context_limit, input_tokens=input_tokens,
                        reserved_output_tokens=output, safety_tokens=safety)

    assert snapshot.remaining_tokens == remaining
    assert snapshot.overflow_tokens == 0
    ratios = budget_of(snapshot).ratios()
    assert ratios.input_percent == round(input_tokens / context_limit * 100, 1)
    assert ratios.occupancy_percent == occupancy
    assert ratios.headroom_percent == round(remaining / context_limit * 100, 1)


def test_documented_16k_example_matches_the_bar_contract():
    ratios = budget_of(observed()).ratios()

    assert (ratios.input_percent, ratios.occupancy_percent, ratios.headroom_percent) == (50.0, 65.6, 34.4)


def test_4k_model_never_reports_numbers_from_the_16k_default():
    snapshot = observed(context_limit=4096, input_tokens=2048, reserved_output_tokens=1024, safety_tokens=512)
    budget = budget_of(snapshot)

    assert budget.context_limit == 4096
    assert budget.remaining_tokens == 512
    assert budget.ratios().occupancy_percent == 87.5
    assert budget.ratios().input_percent == 50.0


def test_overflow_is_reported_separately_and_never_makes_remaining_negative():
    snapshot = observed(context_limit=4096, input_tokens=3800, reserved_output_tokens=512, safety_tokens=512)
    budget = budget_of(snapshot)

    assert budget.remaining_tokens == 0
    assert budget.overflow_tokens == 728
    assert budget.fits is False
    assert budget.ratios().occupancy_percent == round(4824 / 4096 * 100, 1)
    assert budget.ratios().headroom_percent == 0.0
    payload = snapshot_payload(snapshot)
    assert payload["overflow_tokens"] == 728
    assert payload["remaining_tokens"] == 0


def test_unknown_token_count_is_null_not_zero_and_has_no_percent():
    snapshot = build_snapshot(
        snapshot_id="s2", conversation_id="c", model_id="model", context_limit=16384,
        input_tokens=None, reserved_output_tokens=2048, safety_tokens=512,
        token_count_source="unknown", updated_at="2026-11-21T00:00:00+00:00")

    assert snapshot.input_tokens is None
    assert snapshot.remaining_tokens is None
    assert snapshot.overflow_tokens is None
    assert budget_of(snapshot).fits is None
    ratios = budget_of(snapshot).ratios()
    assert (ratios.input_percent, ratios.occupancy_percent, ratios.headroom_percent) == (None, None, None)
    payload = snapshot_payload(snapshot)
    assert payload["input_tokens"] is None
    assert payload["remaining_tokens"] is None
    assert payload["ratios"] == {"input_percent": None, "occupancy_percent": None, "headroom_percent": None}


def test_measured_source_cannot_hide_an_unknown_count():
    with pytest.raises((ObservationError, ValidationError)):
        build_snapshot(snapshot_id="s3", model_id="model", context_limit=16384, input_tokens=None,
                       reserved_output_tokens=512, safety_tokens=512, token_count_source="measured",
                       updated_at="t")
    with pytest.raises((ObservationError, ValidationError)):
        build_snapshot(snapshot_id="s4", model_id="model", context_limit=16384, input_tokens=0,
                       reserved_output_tokens=512, safety_tokens=512, token_count_source="unknown",
                       updated_at="t")
    with pytest.raises((ObservationError, ValidationError)):
        build_snapshot(snapshot_id="s5", model_id="model", context_limit=16384, input_tokens=10,
                       reserved_output_tokens=512, safety_tokens=512, token_count_source="guessed",
                       updated_at="t")


def test_denominatorless_ratio_is_unknown_instead_of_100_percent():
    assert percent(5, 0) is None
    assert percent(5, None) is None
    assert percent(None, 10) is None
    snapshot = build_snapshot(snapshot_id="s6", model_id="model", context_limit=None, input_tokens=100,
                              reserved_output_tokens=16, safety_tokens=8, token_count_source="measured",
                              updated_at="t")
    ratios = budget_of(snapshot).ratios()
    assert (ratios.input_percent, ratios.occupancy_percent, ratios.headroom_percent) == (None, None, None)
    assert snapshot.remaining_tokens is None and snapshot.overflow_tokens is None


def test_strict_omitted_count_is_zero_or_unknown_but_never_positive():
    assert observed(omitted_uncompressed_count=0).omitted_uncompressed_count == 0
    assert observed(omitted_uncompressed_count=None).omitted_uncompressed_count is None
    with pytest.raises((ObservationError, ValidationError)):
        observed(omitted_uncompressed_count=1)


def test_estimated_and_measured_sources_are_never_conflated():
    measured = observed(token_count_source="measured")
    estimated = observed(token_count_source="estimated", input_tokens=900)

    assert snapshot_payload(measured)["token_count_source"] == "measured"
    assert snapshot_payload(estimated)["token_count_source"] == "estimated"
    assert estimated.remaining_tokens == 16384 - 900 - 2048 - 512
    assert snapshot_payload(measured)["ratios"]["occupancy_percent"] != \
        snapshot_payload(estimated)["ratios"]["occupancy_percent"]


def test_part_estimates_are_never_summed_into_the_total_input():
    snapshot = observed(input_parts={"system": 120, "recent_history": 300, "current_question": 40})
    payload = snapshot_payload(snapshot)

    assert payload["input_tokens"] == 8192
    assert payload["input_parts"] == {"system": 120, "recent_history": 300, "current_question": 40}
    assert payload["input_parts_source"] == "estimated"
    assert 120 + 300 + 40 != payload["input_tokens"]
    assert "input_parts_total" not in payload
    assert snapshot_payload(observed())["input_parts_source"] is None
    with pytest.raises((ObservationError, ValidationError)):
        observed(input_parts={"hidden_reasoning": 1})
    with pytest.raises((ObservationError, ValidationError)):
        observed(input_parts={})
    with pytest.raises((ObservationError, ValidationError)):
        observed(input_parts={"system": -1})


def test_derived_values_cannot_contradict_the_budget_inputs():
    with pytest.raises((ObservationError, ValidationError)):
        observed(remaining_tokens=1)
    with pytest.raises((ObservationError, ValidationError)):
        observed(overflow_tokens=99)
    with pytest.raises((ObservationError, ValidationError)):
        build_snapshot(snapshot_id="s7", model_id="model", context_limit=16384, input_tokens=None,
                       reserved_output_tokens=512, safety_tokens=512, token_count_source="unknown",
                       remaining_tokens=100, overflow_tokens=0, updated_at="t")
    with pytest.raises((ObservationError, ValidationError)):
        observed(model_epoch="not-an-epoch")
    with pytest.raises((ObservationError, ValidationError)):
        observed(phase="thinking")
    for bad in (True, -1, 1.5, "10"):
        with pytest.raises((ObservationError, ValidationError)):
            build_snapshot(snapshot_id="s8", model_id="model", context_limit=16384, input_tokens=bad,
                           reserved_output_tokens=512, safety_tokens=512, token_count_source="measured",
                           updated_at="t")


def test_missing_phase_and_job_are_unknown_not_fabricated():
    snapshot = observed(phase=None, job_id=None, generation_id=None, sequence=None, summary_revision=None)

    assert snapshot.phase is None and snapshot.job_id is None and snapshot.sequence is None
    payload = snapshot_payload(snapshot)
    assert payload["phase"] is None
    assert payload["summary_revision"] is None
    assert observed().phase == "committed"


@pytest.mark.parametrize("phase", ["queued", "running", "validating", "committed", "failed", "cancelled"])
def test_every_compaction_phase_is_representable(phase):
    assert observed(phase=phase).phase == phase


def test_stale_reasons_name_every_changed_observation_input():
    snapshot = observed()
    current = ObservationScope(conversation_id="c", model_id="model", model_epoch="a" * 32,
                               summary_revision=3, reserved_output_tokens=2048)

    assert stale_reasons(snapshot, current) == ()
    assert not is_stale(snapshot, current)
    assert stale_reasons(snapshot, ObservationScope("other", "model", "a" * 32, 3, 2048)) == ("conversation",)
    assert stale_reasons(snapshot, ObservationScope("c", "model-2", "a" * 32, 3, 2048)) == ("model",)
    assert stale_reasons(snapshot, ObservationScope("c", "model", "b" * 32, 3, 2048)) == ("epoch",)
    assert stale_reasons(snapshot, ObservationScope("c", "model", "a" * 32, 4, 2048)) == ("summary_revision",)
    assert stale_reasons(snapshot, ObservationScope("c", "model", "a" * 32, 3, 1024)) == ("output_reservation",)
    assert stale_reasons(snapshot, ObservationScope("other", "model", None, 9, 512)) == (
        "conversation", "epoch", "summary_revision", "output_reservation")
    # An unobserved epoch/revision can never be treated as current.
    unverified = build_snapshot(snapshot_id="s9", model_id="model", context_limit=16384, input_tokens=10,
                                reserved_output_tokens=16, safety_tokens=8, token_count_source="measured",
                                updated_at="t")
    assert stale_reasons(unverified, current) == (
        "conversation", "epoch", "summary_revision", "output_reservation")
    assert stale_reasons(unverified, ObservationScope(None, "model", None, None, 16)) == (
        "conversation", "epoch", "summary_revision")
    assert is_stale(unverified, current)
    with pytest.raises(ValidationError):
        observed(sequence=True)


def test_wire_contract_pins_nullable_fields_and_enums():
    schema = ContextSnapshot.model_json_schema()

    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == {
        "snapshot_id", "model_id", "reserved_output_tokens", "safety_tokens",
        "token_count_source", "updated_at",
    }
    for field in ("conversation_id", "generation_id", "model_epoch", "summary_revision", "context_limit",
                  "input_tokens", "remaining_tokens", "overflow_tokens", "included_message_count",
                  "phase", "job_id", "sequence"):
        assert "null" in [option.get("type") for option in schema["properties"][field]["anyOf"]], field
    assert schema["properties"]["token_count_source"]["enum"] == ["measured", "estimated", "unknown"]
    assert schema["properties"]["phase"]["anyOf"][0]["enum"] == [
        "queued", "running", "validating", "committed", "failed", "cancelled"]
    assert schema["properties"]["omitted_uncompressed_count"]["anyOf"][0]["const"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("context_limit,input_tokens,output,safety", [
    (4096, 2048, 1024, 512),
    (4096, 2560, 1024, 512),
    (4096, 2561, 1024, 512),
    (16384, 8192, 2048, 512),
])
async def test_observation_budget_agrees_with_the_strict_gate_check(context_limit, input_tokens, output, safety):
    settings = Settings(_env_file=None, model_control_enabled=True, llm_context_tokens=context_limit,
                        llm_context_safety_tokens=safety)
    payload = {"messages": [{"role": "user", "content": "hello"}], "max_tokens": output}
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json={"input_tokens": input_tokens}))
    snapshot = observed(context_limit=context_limit, input_tokens=input_tokens,
                        reserved_output_tokens=output, safety_tokens=safety)
    async with httpx.AsyncClient(transport=transport) as client:
        if budget_of(snapshot).fits is False:
            with pytest.raises(main.HTTPException) as error:
                await main.check_payload_budget(settings, payload, client,
                                                main.GateModel("model", "a" * 32, context_limit))
            assert error.value.status_code == 422
            assert error.value.detail["code"] == "context_budget_exceeded"
        else:
            counted = await main.check_payload_budget(settings, payload, client,
                                                      main.GateModel("model", "a" * 32, context_limit))
            assert counted == input_tokens
            assert budget_of(snapshot).fits is True