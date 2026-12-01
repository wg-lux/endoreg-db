from __future__ import annotations

from typing import Self

from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from endoreg_db import endoreg_rust_backend as native


class SensitiveMetaVerificationCommand(BaseModel):
    """Endoreg-local command for a partial verification-state update."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    dob_verified: bool | None = None
    names_verified: bool | None = None

    @field_validator("dob_verified", "names_verified", mode="before")
    @classmethod
    def _normalize_legacy_boolean(cls, value: object) -> bool | None:
        return native.normalize_sensitive_meta_verification_flag(value)

    @model_validator(mode="after")
    def _require_at_least_one_update(self) -> Self:
        if not native.has_sensitive_meta_verification_update(
            (self.dob_verified, self.names_verified)
        ):
            raise ValueError(
                "At least one of dob_verified or names_verified must be provided"
            )
        return self


__all__ = ["SensitiveMetaVerificationCommand"]
