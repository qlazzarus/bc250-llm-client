"""Read-only context observation contract.

The observation records what was actually counted for one input snapshot:

    C = the model's verified context limit
    I = the final input token count
    O = the reserved output tokens
    S = the safety margin

Only C and I can be unknown. A missing observation is reported as ``None``
(``unknown``) and never converted into 0 tokens or 0/100 percent.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


TokenCountSource = Literal["measured", "estimated", "unknown"]
CompactionPhase = Literal["queued", "running", "validating", "committed", "failed", "cancelled"]
TOKEN_COUNT_SOURCES: tuple[str, ...] = ("measured", "estimated", "unknown")
COMPACTION_PHASES: tuple[str, ...] = ("queued", "running", "validating", "committed", "failed", "cancelled")
# Part-level numbers are always estimates and are never added up into I.
INPUT_PARTS: tuple[str, ...] = ("system", "summary", "recent_history", "current_question", "wiki", "schema", "template")


class ObservationError(ValueError):
    """The observation would report numbers that were never observed."""


def percent(value: int | None, total: int | None) -> float | None:
    """Return a rounded ratio, or None when the denominator is unusable."""
    if type(value) is not int or type(total) is not int or total <= 0:
        return None
    return round(value / total * 100, 1)


@dataclass(frozen=True)
class Ratios:
    input_percent: float | None
    occupancy_percent: float | None
    headroom_percent: float | None


@dataclass(frozen=True)
class Budget:
    context_limit: int | None
    input_tokens: int | None
    reserved_output_tokens: int
    safety_tokens: int
    remaining_tokens: int | None
    overflow_tokens: int | None

    @property
    def fits(self) -> bool | None:
        if self.overflow_tokens is None:
            return None
        return self.overflow_tokens == 0

    def ratios(self) -> Ratios:
        if self.context_limit is None or self.input_tokens is None:
            return Ratios(None, None, None)
        return Ratios(
            input_percent=percent(self.input_tokens, self.context_limit),
            # Occupancy keeps the output reservation and safety margin. Values
            # above 100% are reported as-is; the bar clamps its width and shows
            # overflow_tokens separately.
            occupancy_percent=percent(self.input_tokens + self.reserved_output_tokens + self.safety_tokens,
                                      self.context_limit),
            headroom_percent=percent(self.remaining_tokens, self.context_limit),
        )


def evaluate_budget(*, context_limit: int | None, input_tokens: int | None,
                    reserved_output_tokens: int, safety_tokens: int) -> Budget:
    """Derive remaining/overflow exactly as the strict preflight budget does."""
    if context_limit is None or input_tokens is None:
        remaining = overflow = None
    else:
        committed = input_tokens + reserved_output_tokens + safety_tokens
        remaining = max(0, context_limit - committed)
        overflow = max(0, committed - context_limit)
    return Budget(context_limit, input_tokens, reserved_output_tokens, safety_tokens, remaining, overflow)


class ContextSnapshot(BaseModel):
    """One immutable observation of a single input snapshot.

    remaining_tokens/overflow_tokens may be supplied for transport, but they
    must equal the values derived from C/I/O/S.
    """

    model_config = ConfigDict(extra="forbid", strict=True)

    snapshot_id: str = Field(min_length=1, max_length=128)
    conversation_id: str | None = Field(default=None, min_length=1, max_length=128)
    generation_id: str | None = Field(default=None, min_length=1, max_length=128)
    model_id: str = Field(min_length=1, max_length=4096)
    model_epoch: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    summary_revision: int | None = Field(default=None, ge=0)
    context_limit: int | None = Field(default=None, gt=0)
    input_tokens: int | None = Field(default=None, ge=0)
    reserved_output_tokens: int = Field(ge=0)
    safety_tokens: int = Field(ge=0)
    remaining_tokens: int | None = Field(default=None, ge=0)
    overflow_tokens: int | None = Field(default=None, ge=0)
    token_count_source: TokenCountSource
    included_message_count: int | None = Field(default=None, ge=0)
    # A strict request never omits unsummarized history. None means the value
    # was not observed; a positive value would claim silent history loss.
    omitted_uncompressed_count: Literal[0] | None = None
    phase: CompactionPhase | None = None
    job_id: str | None = Field(default=None, min_length=1, max_length=128)
    sequence: int | None = Field(default=None, ge=0)
    updated_at: str = Field(min_length=1, max_length=64)
    input_parts: dict[str, int] | None = None

    @model_validator(mode="after")
    def validate_observation(self) -> "ContextSnapshot":
        if self.token_count_source == "unknown":
            if self.input_tokens is not None:
                raise ObservationError("unknown token count must not report input_tokens")
        elif type(self.input_tokens) is not int or self.input_tokens < 1:
            raise ObservationError("measured/estimated token count requires input_tokens")
        expected = evaluate_budget(context_limit=self.context_limit, input_tokens=self.input_tokens,
                                   reserved_output_tokens=self.reserved_output_tokens,
                                   safety_tokens=self.safety_tokens)
        if self.remaining_tokens is not None and self.remaining_tokens != expected.remaining_tokens:
            raise ObservationError("remaining_tokens does not match C-I-O-S")
        if self.overflow_tokens is not None and self.overflow_tokens != expected.overflow_tokens:
            raise ObservationError("overflow_tokens does not match C-I-O-S")
        if self.input_parts is not None:
            # A partial breakdown is allowed, but only for documented parts:
            # unknown parts would invite merging hidden or non-additive input.
            if not self.input_parts or not set(self.input_parts) <= set(INPUT_PARTS):
                raise ObservationError("input_parts must use the documented parts")
            if any(type(value) is not int or value < 0 for value in self.input_parts.values()):
                raise ObservationError("input_parts values must be non-negative integers")
        return self


def build_snapshot(**values: Any) -> ContextSnapshot:
    """Validate an observation and fill in the derived budget values."""
    snapshot = ContextSnapshot(**values)
    derived = evaluate_budget(context_limit=snapshot.context_limit, input_tokens=snapshot.input_tokens,
                              reserved_output_tokens=snapshot.reserved_output_tokens,
                              safety_tokens=snapshot.safety_tokens)
    return snapshot.model_copy(update={"remaining_tokens": derived.remaining_tokens,
                                       "overflow_tokens": derived.overflow_tokens})


def budget_of(snapshot: ContextSnapshot) -> Budget:
    return evaluate_budget(context_limit=snapshot.context_limit, input_tokens=snapshot.input_tokens,
                           reserved_output_tokens=snapshot.reserved_output_tokens,
                           safety_tokens=snapshot.safety_tokens)


def snapshot_payload(snapshot: ContextSnapshot) -> dict[str, Any]:
    """Serialize an observation without inventing totals or percentages."""
    payload = snapshot.model_dump(mode="json")
    if snapshot.input_parts is not None:
        payload["input_parts"] = dict(snapshot.input_parts)
        payload["input_parts_source"] = "estimated"
    else:
        payload["input_parts_source"] = None
    ratios = budget_of(snapshot).ratios()
    payload["ratios"] = {"input_percent": ratios.input_percent,
                         "occupancy_percent": ratios.occupancy_percent,
                         "headroom_percent": ratios.headroom_percent}
    return payload


@dataclass(frozen=True)
class ObservationScope:
    """The live values an observation must still match to be current."""

    conversation_id: str | None
    model_id: str | None
    model_epoch: str | None
    summary_revision: int | None
    reserved_output_tokens: int | None


def stale_reasons(snapshot: ContextSnapshot, scope: ObservationScope) -> tuple[str, ...]:
    """Name every observation input that changed or cannot be verified."""
    reasons = []
    if scope.conversation_id is None or scope.conversation_id != snapshot.conversation_id:
        reasons.append("conversation")
    if scope.model_id is None or scope.model_id != snapshot.model_id:
        reasons.append("model")
    if scope.model_epoch is None or scope.model_epoch != snapshot.model_epoch:
        reasons.append("epoch")
    if scope.summary_revision is None or scope.summary_revision != snapshot.summary_revision:
        reasons.append("summary_revision")
    if scope.reserved_output_tokens is None or scope.reserved_output_tokens != snapshot.reserved_output_tokens:
        reasons.append("output_reservation")
    return tuple(reasons)


def is_stale(snapshot: ContextSnapshot, scope: ObservationScope) -> bool:
    return bool(stale_reasons(snapshot, scope))


@dataclass(frozen=True)
class ObservationTarget:
    """The expectations captured when a payload was counted.

    Only asserted values are compared. A ``None`` expectation means the caller
    did not capture it, so it can neither confirm nor deny the send.
    """

    request_id: str
    conversation_id: str | None = None
    generation_id: str | None = None
    model_epoch: str | None = None
    summary_revision: int | None = None
    reserved_output_tokens: int | None = None


def send_mismatch_reasons(target: ObservationTarget, *, model_epoch: str | None,
                          summary_revision: int | None,
                          reserved_output_tokens: int) -> tuple[str, ...]:
    """Name the count-time expectations the final send does not reproduce."""
    reasons = []
    if target.model_epoch is not None and target.model_epoch != model_epoch:
        reasons.append("epoch")
    if target.summary_revision is not None and target.summary_revision != summary_revision:
        reasons.append("summary_revision")
    if (target.reserved_output_tokens is not None
            and target.reserved_output_tokens != reserved_output_tokens):
        reasons.append("output_reservation")
    return tuple(reasons)


def live_summary_revision(database_path: str, conversation_id: str | None) -> int | None:
    """Read the current revision so a stale count is never confirmed as sent."""
    if conversation_id is None:
        return None
    from .db import connect

    with connect(database_path) as db:
        row = db.execute("SELECT summary_revision FROM conversations WHERE id=?",
                         (conversation_id,)).fetchone()
    return row["summary_revision"] if row else None