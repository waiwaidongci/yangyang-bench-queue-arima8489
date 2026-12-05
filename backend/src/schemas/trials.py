"""Canonical request/response schemas for the two-bench trial-swap workflow.

The HTTP routes accept permissive payloads (the domain normalizers accept the
same alias spellings as the handoff vocabulary); these models document the
canonical shape and are available to integrators.
"""

from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class TrialBoardCreate(BaseModel):
    model_config = ConfigDict(extra="allow", str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=120)
    benches: list[str] = Field(default_factory=lambda: ["copper", "tin"], min_length=2, max_length=2)
    incumbent_model_id: str = Field(default="persistence-v1", min_length=1, max_length=64)
    candidate_model_ids: list[str] = Field(default_factory=list, max_length=32)
    min_common_rounds: int = Field(default=4, ge=1, le=1000)
    strict_blind: bool = True
    dataset_id: UUID | None = None


class SealInput(BaseModel):
    model_config = ConfigDict(extra="allow")

    round_id: str | None = Field(default=None, max_length=64)
    window_index: int | None = Field(default=None, ge=0, le=10000)
    model_id: str = Field(min_length=1, max_length=64)
    predictions: dict[str, float] = Field(min_length=2, max_length=2)
    input_digest: str | None = Field(default=None, max_length=64)
    request_key: str | None = Field(default=None, max_length=96)


class ActualInput(BaseModel):
    model_config = ConfigDict(extra="allow")

    round_id: str | None = Field(default=None, max_length=64)
    window_index: int | None = Field(default=None, ge=0, le=10000)
    bench: str = Field(min_length=1, max_length=32)
    wait_minutes: float = Field(ge=0, le=180)
    request_key: str | None = Field(default=None, max_length=96)


class SwapInput(BaseModel):
    model_config = ConfigDict(extra="allow", str_strip_whitespace=True)

    candidate_model_id: str = Field(min_length=1, max_length=64)
    reason: str | None = Field(default=None, max_length=600)
    request_key: str | None = Field(default=None, max_length=96)


class BoardItem(BaseModel):
    id: UUID
    name: str
    benches: list[str]
    incumbent_model_id: str
    min_common_rounds: int
    strict_blind: bool
    rule_version: str
    created_at: datetime
    updated_at: datetime
    swap_seq: int
    swap_count: int | None = None
    round_count: int | None = None


class SwapDecisionView(BaseModel):
    swap_id: str
    seq: int
    candidate_model_id: str
    displaced_model_id: str
    pairing_key: str
    common_round_ids: list[str]
    common_round_count: int
    min_common_rounds: int
    rule_version: str
    created_at: datetime
    basis: dict[str, Any]
    evidence: list[dict[str, Any]] = Field(default_factory=list)
