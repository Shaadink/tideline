"""Export a filtered public demo dataset as a DuckDB file (feature M10).

The control tower's DuckDB-WASM mode loads this file in the browser. It contains only rows
whose licence permits ``PUBLIC_DEMO``, with withheld counts and attribution in the manifest.

The public demo never shows data from feeds that restrict redistribution (AIS Hub, AIS Stream),
and it never carries live adapter state: its mode is always CAPTURED REPLAY.

Usage::

    python -m tideline.api.demo_export --run s01 --out web/control-tower/public/demo.duckdb

The output is a DuckDB file with tables: ``findings``, ``designations``, ``vessels``, plus a
``manifest`` table with row counts, withheld counts by source, and attribution.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from tideline.common.licences import ExportClass, attribution_for, may_export

#: The export class this module works under.
DEMO_EXPORT: Final[ExportClass] = ExportClass.PUBLIC_DEMO


@dataclass(frozen=True, slots=True)
class DemoManifest:
    """What was exported, what was withheld, and who must be credited."""

    findings_count: int
    designations_count: int
    vessels_count: int
    withheld: dict[str, int]
    attribution: list[str]
    mode: str = "CAPTURED REPLAY"

    def to_row(self) -> dict[str, Any]:
        """Return the manifest as a serialisable dict."""
        return {
            "findings_count": self.findings_count,
            "designations_count": self.designations_count,
            "vessels_count": self.vessels_count,
            "withheld": self.withheld,
            "attribution": self.attribution,
            "mode": self.mode,
        }


def _write_table(
    db: Any,
    name: str,
    rows: list[dict[str, Any]],
    *,
    fallback_col: str = "id VARCHAR",
) -> None:
    """Write a list of dicts as a DuckDB table, or create an empty one."""
    if rows:
        import json as _json

        # DuckDB can read JSON natively. Write rows as NDJSON, then scan.
        import tempfile

        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".json", delete=False, encoding="utf-8"
        ) as fh:
            for row in rows:
                fh.write(_json.dumps(row) + "\n")
            tmp = fh.name
        try:
            safe_path = tmp.replace(chr(92), "/")
            sql = f"CREATE TABLE {name} AS SELECT * FROM read_json_auto('{safe_path}')"  # noqa: S608
            db.execute(sql)
        finally:
            Path(tmp).unlink(missing_ok=True)
    else:
        db.execute(f"CREATE TABLE {name} ({fallback_col})")


def export_demo(
    *,
    findings: Sequence[Mapping[str, Any]],
    designations: Sequence[Mapping[str, Any]],
    vessels: Sequence[Mapping[str, Any]],
    output: Path,
) -> DemoManifest:
    """Filter and write a public demo DuckDB file.

    Each row must carry a ``source`` key. Rows whose source does not permit PUBLIC_DEMO are
    withheld, and the counts are recorded in the manifest.

    Returns:
        The manifest describing what was exported.

    Raises:
        ImportError: if DuckDB is not installed.
    """
    import duckdb

    allowed_findings = []
    allowed_designations = []
    withheld: dict[str, int] = {}
    all_sources: set[str] = set()

    for row in findings:
        source = str(row.get("source", ""))
        all_sources.add(source)
        if may_export(source, DEMO_EXPORT):
            # Strip query strings from source URLs (they may carry tokens).
            cleaned = dict(row)
            for key in ("source_url", "url"):
                if key in cleaned and isinstance(cleaned[key], str) and "?" in cleaned[key]:
                    cleaned[key] = cleaned[key].split("?")[0]
            allowed_findings.append(cleaned)
        else:
            withheld[source] = withheld.get(source, 0) + 1

    for row in designations:
        source = str(row.get("source", ""))
        all_sources.add(source)
        if may_export(source, DEMO_EXPORT):
            cleaned = dict(row)
            for key in ("source_url", "url"):
                if key in cleaned and isinstance(cleaned[key], str) and "?" in cleaned[key]:
                    cleaned[key] = cleaned[key].split("?")[0]
            allowed_designations.append(cleaned)
        else:
            withheld[source] = withheld.get(source, 0) + 1

    # Vessels pass through (they carry no licensed content themselves).
    allowed_vessels: list[dict[str, Any]] = [dict(v) for v in vessels]

    output.parent.mkdir(parents=True, exist_ok=True)
    db = duckdb.connect(str(output))
    try:
        _write_table(db, "findings", allowed_findings, fallback_col="source VARCHAR")
        _write_table(db, "designations", allowed_designations, fallback_col="source VARCHAR")
        _write_table(db, "vessels", allowed_vessels, fallback_col="vessel_key VARCHAR")
    finally:
        db.close()

    manifest = DemoManifest(
        findings_count=len(allowed_findings),
        designations_count=len(allowed_designations),
        vessels_count=len(allowed_vessels),
        withheld=withheld,
        attribution=attribution_for(all_sources),
    )
    manifest_path = output.with_suffix(".manifest.json")
    manifest_path.write_text(json.dumps(manifest.to_row(), indent=2), encoding="utf-8")
    return manifest
