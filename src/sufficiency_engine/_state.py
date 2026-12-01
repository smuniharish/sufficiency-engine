"""Versioned internal assessment state shared by standalone and graph execution."""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, TypeAdapter, model_validator

from ._discovery import RequirementProposal
from .models import (
    Answer,
    AnswerStatus,
    AssessmentResult,
    AssessmentStatus,
    Assumption,
    ClarificationQuestion,
    Decision,
    Diagnostic,
    Requirement,
    RequirementLineage,
)
from .persistence import SessionScope
from .provenance import AuditIntent, AuditManifest


class AssessmentState(BaseModel):
    """Serializable state; host checkpoints or persistence own its storage."""

    model_config = ConfigDict(extra="forbid", validate_assignment=True)

    schema_version: Literal[3]
    scope: SessionScope
    task: str
    source_references: tuple[UUID, ...]
    assessment_id: UUID
    run_id: UUID
    started_at: AwareDatetime
    phase: Literal["discover", "waiting", "finished"]
    iterations: int = Field(default=0, ge=0)
    requirements: list[Requirement] = Field(default_factory=list)
    proposals: list[RequirementProposal] = Field(default_factory=list)
    questions: list[ClarificationQuestion] = Field(default_factory=list)
    answers: list[Answer] = Field(default_factory=list)
    unresolved_contradictions: set[UUID] = Field(default_factory=set)
    assumptions: list[Assumption] = Field(default_factory=list)
    decisions: list[Decision] = Field(default_factory=list)
    lineage: list[RequirementLineage] = Field(default_factory=list)
    warnings: list[Diagnostic] = Field(default_factory=list)
    errors: list[Diagnostic] = Field(default_factory=list)
    audit_integrity_key: str = Field(pattern=r"^[0-9a-f]{64}$")
    integrity_key_id: str | None = Field(pattern=r"^[0-9a-f]{32}$")
    audit_manifest: AuditManifest | None = None
    pending_audit: AuditIntent | None = None
    pending_question_ids: list[UUID] = Field(default_factory=list)
    pending_assumption_ids: list[UUID] = Field(default_factory=list)
    evidence_ids: list[UUID] = Field(default_factory=list)
    decision_ids: list[UUID] = Field(default_factory=list)
    requirement_decision_ids: dict[UUID, UUID] = Field(default_factory=dict)
    link_ids: list[UUID] = Field(default_factory=list)
    audited_interaction_ids: set[UUID] = Field(default_factory=set)
    rejected_response_steps: list[int] = Field(default_factory=list)
    audit_sequence: int = Field(default=0, ge=0)
    terminal_status: AssessmentStatus | None = None
    interaction_dispatched: bool = False
    deleting: bool = False
    notification: Literal["not_started", "dispatched", "done"] = "not_started"
    result: AssessmentResult | None = None

    @model_validator(mode="before")
    @classmethod
    def restore_contradictions(cls, value: object) -> object:
        """Recover unresolved answer conflicts in snapshots without the marker."""
        if not isinstance(value, dict) or "unresolved_contradictions" in value:
            return value
        latest: dict[UUID, AnswerStatus] = {}
        answers = TypeAdapter(list[Answer]).validate_python(value.get("answers", []))
        for answer in answers:
            if answer.status in {AnswerStatus.VALID, AnswerStatus.CONTRADICTORY}:
                latest[answer.requirement_id] = answer.status
        return {
            **value,
            "unresolved_contradictions": {
                requirement_id
                for requirement_id, status in latest.items()
                if status is AnswerStatus.CONTRADICTORY
            },
        }
