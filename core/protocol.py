"""Strict, auditable model-to-tool protocol.

The model only chooses an action. The host owns validation and permissions.
"""
from enum import Enum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


Action = Literal["list_files", "read_file", "search_text", "preview_file", "write_file", "run_check", "finish"]


class AgentStep(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Action
    reason: str = Field(min_length=1, max_length=350)
    path: str | None = Field(default=None, max_length=240)
    query: str | None = Field(default=None, max_length=150)
    content: str | None = Field(default=None, max_length=120_000)
    command: str | None = Field(default=None, max_length=200)
    summary: str | None = Field(default=None, max_length=800)


class RunStatus(str, Enum):
    INSPECTED = "inspected"
    VERIFIED_LOCAL = "verified_local"
    UNVERIFIED_CHANGES = "unverified_changes"
    INCOMPLETE = "incomplete"
    FAILED = "failed"
    ROLLED_BACK = "rolled_back"


class AuditEvent(BaseModel):
    step: int
    tool: str
    ok: bool
    summary: str = Field(max_length=1000)


class RunMetrics(BaseModel):
    """Host-observed counts and provider-reported tokens, never estimated prices."""
    model_config = ConfigDict(extra="forbid")
    model_attempts: int = Field(default=0, ge=0, le=20)
    model_responses: int = Field(default=0, ge=0, le=20)
    tool_calls: int = Field(default=0, ge=0, le=20)
    model_ms: int = Field(default=0, ge=0)
    tool_ms: int = Field(default=0, ge=0)
    usage_samples: int = Field(default=0, ge=0, le=20)
    input_token_samples: int = Field(default=0, ge=0, le=20)
    output_token_samples: int = Field(default=0, ge=0, le=20)
    total_token_samples: int = Field(default=0, ge=0, le=20)
    input_tokens: int | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=0)
    total_tokens: int | None = Field(default=None, ge=0)

    def record_model(self, elapsed_ms: int, *, responded: bool, usage=None):
        self.model_ms += elapsed_ms
        if responded:
            self.model_responses += 1
        if isinstance(usage, dict):
            found = False
            for field in ("input_tokens", "output_tokens", "total_tokens"):
                value = usage.get(field)
                if type(value) is int and value >= 0:
                    setattr(self, field, (getattr(self, field) or 0) + value)
                    count_field = field.removesuffix("s") + "_samples"
                    setattr(self, count_field, getattr(self, count_field) + 1)
                    found = True
            self.usage_samples += int(found)


class AgentReport(BaseModel):
    goal: str
    status: RunStatus
    steps: int
    files_changed: list[str] = Field(default_factory=list)
    events: list[AuditEvent] = Field(default_factory=list)
    summary: str = ""
    warning: str = "Local checks are not a security certification or production deployment."
    model_calls: int = 0
    run_id: str | None = None
    metrics: RunMetrics = Field(default_factory=RunMetrics)
