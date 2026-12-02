"""Exception hierarchy for TIDELINE.

Rules:

* business logic raises these, never bare :class:`Exception`;
* every error carries enough structure to become a quarantine record or an API problem detail
  without string parsing;
* no error swallows its cause.
"""

from __future__ import annotations

from typing import Any


class TidelineError(Exception):
    """Base class for every TIDELINE error."""

    code: str = "tideline_error"

    def __init__(self, message: str, **context: Any) -> None:
        super().__init__(message)
        self.message = message
        self.context: dict[str, Any] = dict(context)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable representation for logs and API responses."""
        return {"code": self.code, "message": self.message, "context": self.context}

    def __str__(self) -> str:
        if not self.context:
            return self.message
        rendered = " ".join(f"{key}={value!r}" for key, value in sorted(self.context.items()))
        return f"{self.message} ({rendered})"


class ConfigError(TidelineError):
    """Configuration is missing or inconsistent."""

    code = "config_error"


class ContractError(TidelineError):
    """A contract file is malformed, or two contract versions are incompatible."""

    code = "contract_error"


class ValidationError(TidelineError):
    """A delivery failed validation and must be quarantined.

    ``cause`` names the quarantine partition (``schema``, ``range``, ``identity``, ``policy``,
    ``parse``) so the caller never has to classify the failure a second time.
    """

    code = "validation_error"

    def __init__(self, message: str, *, cause: str, **context: Any) -> None:
        super().__init__(message, cause=cause, **context)
        self.cause = cause


class PolicyRejection(TidelineError):
    """A delivery was refused by policy (licence, rate cap, tenant rule), not by its shape."""

    code = "policy_rejection"

    def __init__(self, message: str, *, policy: str, **context: Any) -> None:
        super().__init__(message, policy=policy, **context)
        self.policy = policy


class LicenceError(TidelineError):
    """An operation would breach a data licence (architecture rule 10)."""

    code = "licence_error"


class AdapterError(TidelineError):
    """A source adapter could not fetch or parse upstream data."""

    code = "adapter_error"


class LedgerError(TidelineError):
    """A bitemporal ledger invariant would be broken by this write."""

    code = "ledger_error"


class ProofFailure(TidelineError):
    """A three-pillar proof did not hold. This must never be caught and ignored."""

    code = "proof_failure"


class TenancyError(TidelineError):
    """A tenant boundary would be crossed."""

    code = "tenancy_error"


class EvidenceError(TidelineError):
    """An evidence pack could not be built, signed or verified."""

    code = "evidence_error"
