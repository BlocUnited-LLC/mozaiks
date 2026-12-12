"""Versioned evidence stored on an owner-approved refinement request."""

import hashlib
import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class RefinementEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["mozaiks.refinement_evidence.v1"] = "mozaiks.refinement_evidence.v1"
    source: Literal["research", "discovery"]
    source_id: str = Field(min_length=1, max_length=250)
    baseline_build_id: str = Field(min_length=1, max_length=250)
    observation: str = Field(min_length=1, max_length=2000)
    acceptance_check: str = Field(min_length=1, max_length=1000)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")

    @staticmethod
    def digest(fields: dict) -> str:
        canonical = json.dumps(fields, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    @model_validator(mode="after")
    def verify_digest(self):
        if self.sha256 != self.digest(self.model_dump(exclude={"sha256"})):
            raise ValueError("The refinement evidence does not match its approved digest.")
        return self


class RefinementEvidenceBinding(BaseModel):
    """One approved snapshot shared by routing and stored change requests."""

    build_record_id: str | None = None
    evidence_approval_id: str | None = Field(default=None, min_length=1, max_length=250, pattern=r"^\S+$")
    build_evidence: tuple[RefinementEvidence, ...] = Field(default=(), max_length=4)

    @model_validator(mode="after")
    def verify_evidence_binding(self):
        if bool(self.evidence_approval_id) != bool(self.build_evidence):
            raise ValueError("Refinement evidence requires its saved approval reference and packets together.")
        if any(item.baseline_build_id != self.build_record_id for item in self.build_evidence):
            raise ValueError("Refinement evidence belongs to a different baseline build.")
        return self
