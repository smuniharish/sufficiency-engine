"""Configuration and explicit resource bounds."""

from pydantic import BaseModel, ConfigDict, Field, StrictBool


class Limits(BaseModel):
    """Bounds applied to untrusted input and callback execution.

    Byte limits use UTF-8 encoded JSON or task text. Callback timeouts do not
    forcibly stop an already running synchronous callback.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    max_input_bytes: int = Field(default=65_536, ge=1, strict=True)
    max_prompt_bytes: int = Field(default=1_048_576, ge=1, strict=True)
    max_requirements: int = Field(default=256, ge=1, strict=True)
    max_dependency_edges: int = Field(default=2_048, ge=0, strict=True)
    max_questions: int = Field(default=64, ge=1, strict=True)
    max_answer_bytes: int = Field(default=16_384, ge=1, strict=True)
    max_clarification_bytes: int = Field(default=1_048_576, ge=1, strict=True)
    callback_timeout_seconds: float = Field(default=120.0, gt=0, allow_inf_nan=False, strict=True)


class EngineConfig(BaseModel):
    """Policy, retry, and resource settings for one engine instance."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    max_iterations: int = Field(default=5, ge=0, le=100, strict=True)
    max_model_retries: int = Field(default=2, ge=0, le=10, strict=True)
    require_optional: StrictBool = False
    allow_assumptions: StrictBool = False
    limits: Limits = Field(default_factory=Limits)
