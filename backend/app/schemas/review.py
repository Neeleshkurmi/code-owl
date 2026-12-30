import math
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

Severity = Literal["low", "medium", "high"]


class AgentFinding(BaseModel):
    """What the model returns. Descriptions become part of the prompt."""

    file: str = Field(description="File path, exactly as shown after '---'")
    line: int = Field(description="Number printed at the start of the changed line")
    evidence: str = Field(description="The code on that line, copied exactly")
    severity: Severity
    message: str = Field(description="What goes wrong, and when")
    suggestion: str | None = Field(default=None, description="A concrete fix")
    confidence: float = Field(description="0 to 1: how sure you are that this is real")

    @field_validator("severity", mode="before")
    @classmethod
    def _lower(cls, value):
        return value.lower() if isinstance(value, str) else value

    @field_validator("confidence")
    @classmethod
    def _in_range(cls, value: float) -> float:
        # Kept out of the schema because some endpoints reject numeric limits.
        # Small models sometimes answer in percent.
        if 1 < value <= 100:
            value /= 100
        if not math.isfinite(value) or not 0 <= value <= 1:
            raise ValueError("confidence must be between 0 and 1")
        return value


class AgentOutput(BaseModel):
    findings: list[AgentFinding]

    @model_validator(mode="before")
    @classmethod
    def _bare_list(cls, value):
        # Some hosts do not enforce the schema, and the model leaves out the wrapper.
        return {"findings": value} if isinstance(value, list) else value


class Finding(AgentFinding):
    category: str


class ReviewResult(BaseModel):
    findings: list[Finding]
    summary: str
