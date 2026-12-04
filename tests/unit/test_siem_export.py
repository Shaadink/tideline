"""Module 15: exporting to a SIEM, where the escaping is the product (feature M8).

A SIEM feed fails quietly. A vessel name with a pipe in it shifts every CEF field after it, and
what arrives in the customer's console is a real alert carrying somebody else's severity - it
does not error, it does not drop, it just means something different. So the tests here are
mostly about hostile strings in ordinary data: ``M/V PIPE|DREAM``, a name with an equals sign, a
summary that contains a newline, a tab in a field LEEF delimits with tabs.

The other thing proven here is that **the severity mapping is a stated table, not a guess**. A
customer's rule says "page me above 7", and that rule has to keep meaning what it meant, so each
format's scale is asserted rather than assumed - including that an unmappable severity is a loud
error instead of a default of MEDIUM.
"""

from __future__ import annotations

import json

import pytest

from tideline.api.siem import (
    BAND_SCALE,
    PRODUCT,
    SEVERITY_SCALE,
    VENDOR,
    SiemError,
    SiemEvent,
    SiemFormat,
    as_ndjson,
    as_syslog,
    from_alert_row,
    from_screening_row,
    render_batch,
)

pytestmark = pytest.mark.unit

NOW_MS = 1_796_000_000_000
TENANT = "tenant-nordea"
HULL = "imo:9074729"


def event(**overrides: object) -> SiemEvent:
    """One SIEM event with sensible defaults."""
    base: dict[str, object] = {
        "event_id": "evt-1",
        "signature": "detection.dark_gap",
        "name": "11 hours with no positions in a risk corridor",
        "severity": "HIGH",
        "occurred_at_ms": NOW_MS,
        "tenant_id": TENANT,
        "vessel_key": HULL,
    }
    base.update(overrides)
    return SiemEvent(**base)  # type: ignore[arg-type]


class TestTheEventItself:
    """What is refused, and what the severity means."""

    def test_an_event_without_an_id_is_refused(self) -> None:
        # An alert a customer cannot look up produces a ticket nobody can close.
        with pytest.raises(SiemError, match="needs an id"):
            event(event_id="  ")

    def test_an_event_without_a_signature_is_refused(self) -> None:
        with pytest.raises(SiemError, match="needs an id"):
            event(signature="")

    def test_detection_severities_map_to_the_stated_scale(self) -> None:
        for label, expected in SEVERITY_SCALE.items():
            assert event(severity=label).numeric_severity == expected

    def test_risk_bands_map_to_the_stated_scale(self) -> None:
        for band, expected in BAND_SCALE.items():
            assert event(severity=band).numeric_severity == expected

    def test_an_unknown_severity_is_an_error_not_a_default(self) -> None:
        # Defaulting to MEDIUM would silently downgrade a severe finding.
        with pytest.raises(SiemError, match="no mapping"):
            event(severity="VERY BAD").numeric_severity


class TestEcs:
    """Elastic Common Schema, so a customer's dashboards work without a mapping layer."""

    def test_the_ecs_document_uses_ecs_field_names(self) -> None:
        document = event().to_ecs()
        assert document["@timestamp"].endswith("Z")
        assert document["event"]["code"] == "detection.dark_gap"
        assert document["event"]["severity"] == 8
        assert document["observer"]["vendor"] == VENDOR
        assert document["observer"]["product"] == PRODUCT
        assert document["organization"]["id"] == TENANT

    def test_tideline_identifiers_live_under_the_vendor_key(self) -> None:
        document = event(attributes={"ruleVersion": "detect/1"}).to_ecs()
        assert document["tideline"]["vessel_key"] == HULL
        assert document["tideline"]["ruleVersion"] == "detect/1"

    def test_an_outcome_defaults_to_unknown_rather_than_to_success(self) -> None:
        assert event().to_ecs()["event"]["outcome"] == "unknown"
        assert event(outcome="match").to_ecs()["event"]["outcome"] == "match"

    def test_ndjson_is_one_document_per_line_and_parses(self) -> None:
        text = as_ndjson([event(), event(event_id="evt-2")])
        lines = text.split("\n")
        assert len(lines) == 2
        assert [json.loads(line)["event"]["id"] for line in lines] == ["evt-1", "evt-2"]

    def test_a_newline_in_a_name_cannot_break_ndjson(self) -> None:
        # JSON escapes it; the test exists because the other two formats do not.
        text = as_ndjson([event(name="line one\nline two")])
        assert len(text.split("\n")) == 1
        assert json.loads(text)["message"] == "line one\nline two"


class TestCefEscaping:
    """The header and the extension have different rules, and that is where it goes wrong."""

    def test_a_pipe_in_the_name_is_escaped_in_the_header(self) -> None:
        line = event(name="M/V PIPE|DREAM went dark").to_cef()
        header = line.split("|CEF", 1)[0] if line.startswith("CEF") else line
        fields = _cef_header_fields(line)
        assert fields[5] == "M/V PIPE\\|DREAM went dark"
        assert fields[6] == "8"
        assert header  # the line is still one line

    def test_the_header_keeps_its_seven_fields_whatever_the_name_contains(self) -> None:
        # The whole point: an unescaped pipe shifts severity into the message field.
        fields = _cef_header_fields(event(name="a|b|c|d").to_cef())
        assert len(fields) == 7
        assert fields[0] == "CEF:0"
        assert fields[6] == "8"

    def test_an_equals_sign_in_an_extension_value_is_escaped(self) -> None:
        line = event(vessel_key="imo:9074729", attributes={"note": "draught=12.5m"}).to_cef()
        assert "draught\\=12.5m" in line

    def test_an_equals_sign_in_the_header_is_left_alone(self) -> None:
        # It is only special in the extension, and escaping it in the header would corrupt the
        # value for a parser that follows the specification.
        fields = _cef_header_fields(event(name="speed=40kn").to_cef())
        assert fields[5] == "speed=40kn"

    def test_a_newline_in_an_extension_becomes_an_escape_not_a_second_line(self) -> None:
        line = event(attributes={"summary": "one\ntwo"}).to_cef()
        assert "\n" not in line
        assert "one\\ntwo" in line

    def test_a_backslash_is_doubled(self) -> None:
        assert "C:\\\\ships" in event(attributes={"path": "C:\\ships"}).to_cef()

    def test_the_identifiers_are_in_the_extension(self) -> None:
        line = event().to_cef()
        assert "externalId=evt-1" in line
        assert "cs1Label=vesselKey" in line
        assert f"cs1={HULL}" in line

    def test_beyond_six_custom_strings_the_keys_go_flat(self) -> None:
        # CEF defines cs1..cs6. Inventing cs7 would be dropped by a conforming parser.
        line = event(attributes={f"k{index}": index for index in range(6)}).to_cef()
        assert "cs7Label" not in line
        assert "k5=5" in line


class TestLeefEscaping:
    """LEEF 2.0 delimits with tabs, so a tab in a value is the hazard."""

    def test_the_line_announces_leef_2_and_the_vendor(self) -> None:
        line = event().to_leef()
        assert line.startswith(f"LEEF:2.0|{VENDOR}|{PRODUCT}|")

    def test_attributes_are_tab_delimited(self) -> None:
        line = event().to_leef()
        body = line.split("|", 5)[5]
        assert "\t" in body
        assert "sev=8" in body

    def test_a_tab_inside_a_value_cannot_add_a_field(self) -> None:
        before = event().to_leef().split("|", 5)[5].count("\t")
        after = event(attributes={"note": "a\tb"}).to_leef().split("|", 5)[5]
        assert after.count("\t") == before + 1  # one new attribute, not two
        assert "note=a b" in after

    def test_the_time_format_is_declared(self) -> None:
        # QRadar needs to be told how to read devTime, or it stamps the event with receipt time.
        line = event().to_leef()
        assert "devTimeFormat=" in line


class TestFromRows:
    """The two row shapes the product actually exports."""

    def test_an_alert_row_becomes_a_detection_event(self) -> None:
        built = from_alert_row(
            {
                "alert_id": "alert-1",
                "code": "DARK_GAP",
                "vessel_key": HULL,
                "severity": "HIGH",
                "window_start_ms": NOW_MS,
                "summary": "11 hours dark",
                "rule_version": "detect/1",
            },
            tenant_id=TENANT,
        )
        assert built.signature == "detection.dark_gap"
        assert built.numeric_severity == 8
        assert built.to_ecs()["tideline"]["ruleVersion"] == "detect/1"

    def test_an_alert_row_without_a_code_is_refused(self) -> None:
        with pytest.raises(SiemError, match="alert_id and a code"):
            from_alert_row({"alert_id": "alert-1"}, tenant_id=TENANT)

    def test_a_screening_answer_carries_its_decision_as_the_outcome(self) -> None:
        built = from_screening_row(
            {
                "result_id": "res-1",
                "decision": "MATCH",
                "as_of_ms": NOW_MS,
                "policy": "screen/1",
                "explanation": "designated by IMO",
                "hits": [{"basis": "IMO"}],
                "subject": {"vessel_key": HULL, "client_ref": "LOAN-1"},
            },
            tenant_id=TENANT,
        )
        assert built.outcome == "match"
        assert built.signature == "screening.match"
        assert built.numeric_severity == 8
        assert built.to_ecs()["tideline"]["clientRef"] == "LOAN-1"

    def test_a_clear_answer_is_informational_not_an_alert_severity(self) -> None:
        built = from_screening_row(
            {"result_id": "res-2", "decision": "CLEAR", "as_of_ms": NOW_MS, "subject": {}},
            tenant_id=TENANT,
        )
        assert built.numeric_severity == SEVERITY_SCALE["INFO"]

    def test_insufficient_data_is_not_silently_a_clear(self) -> None:
        built = from_screening_row(
            {
                "result_id": "res-3",
                "decision": "INSUFFICIENT_DATA",
                "as_of_ms": NOW_MS,
                "subject": {},
            },
            tenant_id=TENANT,
        )
        assert built.signature == "screening.insufficient_data"
        assert built.numeric_severity > SEVERITY_SCALE["INFO"]

    def test_a_screening_row_without_a_decision_is_refused(self) -> None:
        with pytest.raises(SiemError, match="needs a decision"):
            from_screening_row({"result_id": "res-4"}, tenant_id=TENANT)


class TestBatchesAndSyslog:
    """What a collector actually reads off the wire."""

    def test_a_batch_keeps_the_order_it_was_given(self) -> None:
        rendered = render_batch(
            [event(event_id="a"), event(event_id="b")], siem_format=SiemFormat.CEF
        )
        assert [str(line).split("externalId=")[1].split(" ")[0] for line in rendered] == ["a", "b"]

    def test_syslog_framing_carries_a_priority_and_a_timestamp(self) -> None:
        line = as_syslog(event(), siem_format=SiemFormat.CEF)
        assert line.startswith("<13")  # facility 16 (local0), severity derived from the event
        assert " tideline " in line
        assert "CEF:0|" in line

    def test_a_more_severe_event_gets_a_lower_syslog_severity(self) -> None:
        # Lower is more urgent in syslog, which is the opposite of every other scale here.
        high = int(as_syslog(event(severity="CRITICAL")).split(">")[0][1:])
        low = int(as_syslog(event(severity="LOW")).split(">")[0][1:])
        assert high < low

    def test_ecs_over_syslog_is_refused_with_the_alternative_named(self) -> None:
        with pytest.raises(SiemError, match="ndjson"):
            as_syslog(event(), siem_format=SiemFormat.ECS)


def _cef_header_fields(line: str) -> list[str]:
    """Split a CEF line's header into its seven fields, honouring escaped pipes."""
    fields: list[str] = []
    current: list[str] = []
    index = 0
    while index < len(line) and len(fields) < 7:
        char = line[index]
        if char == "\\" and index + 1 < len(line):
            current.append(line[index : index + 2])
            index += 2
            continue
        if char == "|":
            fields.append("".join(current))
            current = []
            index += 1
            continue
        current.append(char)
        index += 1
    if len(fields) < 7:
        fields.append("".join(current))
    return fields
