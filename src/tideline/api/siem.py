"""Handing an alert to somebody else's SIEM (feature M8).

A compliance team does not live in this product. Their alerts arrive in Splunk, Sentinel, QRadar
or an ELK stack, and a vendor who offers only a bespoke JSON shape is asking every customer to
write a parser. So three formats are emitted, each the one the receiving platform actually
expects:

* **ECS JSON** (Elastic Common Schema) - for Elastic and for anything that ingests JSON lines.
* **CEF** (ArcSight Common Event Format) - the lingua franca of SIEM ingestion, also read by
  Splunk and QRadar.
* **LEEF** (Log Event Extended Format) - QRadar's own.

The whole difficulty in this module is escaping, and it is not incidental: a vessel name
containing ``|`` or ``=`` will silently corrupt a CEF line and shift every field after it, which
in a SIEM means an alert that arrives with the wrong severity or the wrong hull. Vessel names in
sanctions lists genuinely contain pipes, equals signs, backslashes and newlines, so each format's
escaping is implemented to its specification and tested with those characters.

Two deliberate restraints. **Severity is mapped, not invented**: TIDELINE's four severities and
five risk bands map onto each format's scale through a stated table, so a customer's existing
alerting rules keep working. And **no payload is enriched on the way out** - a SIEM line says
what the alert said and carries the TIDELINE ids needed to look it up, rather than a summary that
cannot be traced back.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Final

from tideline.common.errors import TidelineError
from tideline.common.timeutil import iso

#: Who we say we are. CEF and LEEF both need a vendor and a product.
VENDOR: Final[str] = "TIDELINE"
PRODUCT: Final[str] = "Maritime Risk"
VERSION: Final[str] = "1.0"

#: CEF's severity scale is 0-10; LEEF uses 1-10; ECS uses an open integer. The mapping is stated
#: here so a customer's existing rules ("page me above 7") keep meaning what they meant.
SEVERITY_SCALE: Final[Mapping[str, int]] = {
    "INFO": 2,
    "LOW": 4,
    "MEDIUM": 6,
    "HIGH": 8,
    "CRITICAL": 10,
}

#: Risk bands, for a screening or scoring event rather than a detection.
BAND_SCALE: Final[Mapping[str, int]] = {
    "minimal": 1,
    "low": 3,
    "elevated": 6,
    "high": 8,
    "severe": 10,
}


class SiemError(TidelineError):
    """An event could not be rendered for a SIEM."""

    code = "siem_error"


class SiemFormat(StrEnum):
    """The formats this module emits."""

    ECS = "ecs"
    CEF = "cef"
    LEEF = "leef"


def _cef_escape_header(value: str) -> str:
    r"""Escape a value for a CEF *header* field.

    In the header, ``|`` and ``\\`` must be escaped - an unescaped pipe in a vessel name shifts
    every field after it, and the alert arrives in the SIEM with the wrong severity.
    """
    return value.replace("\\", "\\\\").replace("|", "\\|").replace("\n", " ").replace("\r", " ")


def _cef_escape_value(value: str) -> str:
    r"""Escape a value for a CEF *extension* field.

    Different rules from the header, which is the part implementations get wrong: here ``=`` and
    ``\\`` are escaped and newlines become ``\\n`` rather than being dropped.
    """
    return (
        value.replace("\\", "\\\\")
        .replace("=", "\\=")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
        .replace("\r", "\\n")
    )


def _leef_escape(value: str) -> str:
    """Escape a value for LEEF, whose delimiter is a tab."""
    return (
        value.replace("\\", "\\\\")
        .replace("\t", " ")
        .replace("=", "\\=")
        .replace("\n", "\\n")
        .replace("\r", "\\n")
    )


@dataclass(frozen=True, slots=True)
class SiemEvent:
    """One thing worth telling a SIEM about, in the terms every format needs."""

    #: A stable id a customer can use to find this in TIDELINE.
    event_id: str
    #: Short machine name: ``detection.dark_gap``, ``screening.match``.
    signature: str
    name: str
    severity: str
    occurred_at_ms: int
    tenant_id: str
    vessel_key: str
    #: Everything else, rendered as custom fields. Values are stringified; nothing is dropped
    #: silently, because a field a customer configured an alert on must not vanish.
    attributes: Mapping[str, Any] = field(default_factory=dict)
    source: str = "tideline"
    outcome: str = ""

    def __post_init__(self) -> None:
        """Check the event can be rendered.

        Raises:
            SiemError: if it has no id or no signature. An alert a customer cannot look up is
                worse than no alert: it produces a ticket nobody can close.
        """
        if not self.event_id.strip() or not self.signature.strip():
            raise SiemError("a SIEM event needs an id and a signature", event_id=self.event_id)

    @property
    def numeric_severity(self) -> int:
        """The severity on the 0-10 scale every format understands.

        The case of the label decides which table is used, because the two overlap: a detection
        severity is written ``LOW`` and a risk band is written ``low``, and they do not mean the
        same number. Matching case-insensitively would make ``low`` resolve through the detection
        table and quietly report a band as one step more urgent than the policy says it is, so an
        exact match in either table wins before any case folding is tried.
        """
        key = self.severity.strip()
        if key in SEVERITY_SCALE:
            return SEVERITY_SCALE[key]
        if key in BAND_SCALE:
            return BAND_SCALE[key]
        if key.upper() in SEVERITY_SCALE:
            return SEVERITY_SCALE[key.upper()]
        if key.casefold() in BAND_SCALE:
            return BAND_SCALE[key.casefold()]
        raise SiemError(
            "this severity has no mapping to a SIEM scale",
            severity=self.severity,
            known=sorted({*SEVERITY_SCALE, *BAND_SCALE}),
        )

    @property
    def timestamp(self) -> datetime:
        """When it happened, in UTC."""
        return datetime.fromtimestamp(self.occurred_at_ms / 1000, tz=UTC)

    def to_ecs(self) -> dict[str, Any]:
        """Return the event as Elastic Common Schema JSON.

        Field names follow ECS rather than TIDELINE's own, because the point of ECS is that a
        customer's existing dashboards work without a mapping layer. TIDELINE's identifiers live
        under ``tideline.*``, which is where ECS puts vendor fields.
        """
        return {
            "@timestamp": iso(self.occurred_at_ms),
            "event": {
                "kind": "alert",
                "category": ["threat"],
                "id": self.event_id,
                "code": self.signature,
                "action": self.signature,
                "severity": self.numeric_severity,
                "provider": VENDOR,
                "dataset": "tideline.maritime",
                "module": "tideline",
                "outcome": self.outcome or "unknown",
            },
            "message": self.name,
            "observer": {"vendor": VENDOR, "product": PRODUCT, "version": VERSION},
            "organization": {"id": self.tenant_id},
            "tideline": {
                "vessel_key": self.vessel_key,
                "severity_label": self.severity,
                "source": self.source,
                **dict(self.attributes.items()),
            },
        }

    def to_cef(self) -> str:
        """Return the event as a CEF line."""
        header = "|".join(
            [
                "CEF:0",
                _cef_escape_header(VENDOR),
                _cef_escape_header(PRODUCT),
                _cef_escape_header(VERSION),
                _cef_escape_header(self.signature),
                _cef_escape_header(self.name),
                str(self.numeric_severity),
            ]
        )
        extension: dict[str, str] = {
            "rt": str(self.occurred_at_ms),
            "externalId": self.event_id,
            "dvc": self.source,
            "cs1Label": "vesselKey",
            "cs1": self.vessel_key,
            "cs2Label": "tenant",
            "cs2": self.tenant_id,
            "cs3Label": "severityLabel",
            "cs3": self.severity,
        }
        if self.outcome:
            extension["outcome"] = self.outcome
        for index, (key, value) in enumerate(sorted(self.attributes.items()), start=4):
            if index > 6:  # CEF defines cs1..cs6; beyond that, use a flat key
                extension[key] = str(value)
                continue
            extension[f"cs{index}Label"] = key
            extension[f"cs{index}"] = str(value)
        body = " ".join(
            f"{key}={_cef_escape_value(str(value))}" for key, value in extension.items()
        )
        return f"{header}|{body}"

    def to_leef(self) -> str:
        """Return the event as a LEEF 2.0 line, tab-delimited as QRadar expects."""
        header = "|".join(
            [
                "LEEF:2.0",
                VENDOR,
                PRODUCT,
                VERSION,
                self.signature,
            ]
        )
        attributes: dict[str, str] = {
            "devTime": iso(self.occurred_at_ms),
            "devTimeFormat": "yyyy-MM-dd'T'HH:mm:ss.SSS'Z'",
            "sev": str(self.numeric_severity),
            "eventId": self.event_id,
            "vesselKey": self.vessel_key,
            "tenant": self.tenant_id,
            "msg": self.name,
            "severityLabel": self.severity,
        }
        if self.outcome:
            attributes["outcome"] = self.outcome
        attributes.update({key: str(value) for key, value in sorted(self.attributes.items())})
        body = "\t".join(f"{key}={_leef_escape(value)}" for key, value in attributes.items())
        return f"{header}|{body}"

    def render(self, siem_format: SiemFormat) -> str | dict[str, Any]:
        """Return the event in one format."""
        if siem_format is SiemFormat.ECS:
            return self.to_ecs()
        if siem_format is SiemFormat.CEF:
            return self.to_cef()
        return self.to_leef()


def from_alert_row(row: Mapping[str, Any], *, tenant_id: str) -> SiemEvent:
    """Build a SIEM event from a published alert row.

    Raises:
        SiemError: if the row is missing the fields that make an alert findable.
    """
    alert_id = str(row.get("alert_id") or "").strip()
    code = str(row.get("code") or "").strip()
    if not alert_id or not code:
        raise SiemError("an alert row needs an alert_id and a code", row=dict(row))
    return SiemEvent(
        event_id=alert_id,
        signature=f"detection.{code.casefold()}",
        name=str(row.get("summary") or f"{code} detected"),
        severity=str(row.get("severity") or "MEDIUM"),
        occurred_at_ms=int(row.get("window_start_ms") or row.get("event_ts_ms") or 0),
        tenant_id=tenant_id,
        vessel_key=str(row.get("vessel_key") or ""),
        attributes={
            "alertVersion": row.get("alert_version", 1),
            "ruleVersion": row.get("rule_version", ""),
        },
    )


def from_screening_row(row: Mapping[str, Any], *, tenant_id: str) -> SiemEvent:
    """Build a SIEM event from a screening answer.

    The decision is carried as the event outcome and the band as the severity, so a customer's
    rule can fire on a match without parsing a message.
    """
    decision = str(row.get("decision") or "").strip()
    if not decision:
        raise SiemError("a screening row needs a decision", row=dict(row))
    subject = row.get("subject", {})
    severity = {
        "MATCH": "HIGH",
        "POSSIBLE_MATCH": "MEDIUM",
        "INSUFFICIENT_DATA": "LOW",
        "CLEAR": "INFO",
    }.get(decision, "MEDIUM")
    return SiemEvent(
        event_id=str(row.get("result_id") or ""),
        signature=f"screening.{decision.casefold()}",
        name=str(row.get("explanation") or decision),
        severity=severity,
        occurred_at_ms=int(row.get("as_of_ms") or 0),
        tenant_id=tenant_id,
        vessel_key=str(subject.get("vessel_key") if isinstance(subject, Mapping) else ""),
        outcome=decision.casefold(),
        attributes={
            "hits": len(row.get("hits", ()) or ()),
            "policy": row.get("policy", ""),
            "clientRef": subject.get("client_ref", "") if isinstance(subject, Mapping) else "",
        },
    )


def render_batch(
    events: Iterable[SiemEvent], *, siem_format: SiemFormat
) -> list[str | dict[str, Any]]:
    """Render many events in one format, in the order given."""
    return [event.render(siem_format) for event in events]


def as_ndjson(events: Sequence[SiemEvent]) -> str:
    """Return ECS events as newline-delimited JSON, which is what a log shipper reads."""
    import json

    return "\n".join(
        json.dumps(event.to_ecs(), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        for event in events
    )


def as_syslog(
    event: SiemEvent, *, siem_format: SiemFormat = SiemFormat.CEF, host: str = "tideline"
) -> str:
    """Return one event wrapped in RFC 5424 syslog framing.

    The framing most SIEM collectors expect on a syslog listener. Facility 16 (local0) and a
    severity derived from the event, so a collector that routes on syslog severity routes this
    correctly before anything parses the payload.
    """
    rendered = event.render(siem_format)
    if not isinstance(rendered, str):
        raise SiemError(
            "ECS JSON is not sent over syslog framing; use ndjson", format=str(siem_format)
        )
    # 16 = local0; syslog severity 1 (alert) .. 6 (info), mapped from the 0-10 scale.
    syslog_severity = 4 if event.numeric_severity >= 8 else 5 if event.numeric_severity >= 6 else 6
    priority = 16 * 8 + syslog_severity
    stamp = event.timestamp.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    return f"<{priority}>1 {stamp} {host} {VENDOR} - {event.event_id} - {rendered}"
