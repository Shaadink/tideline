"""Seed data generator for the TIDELINE demo storyline.

SYNTHETIC: every hull, name, IMO and event below is invented.
No real vessel is described.

Generates a planted sequence:
  1. M/T SHADOW PALM goes dark in the Persian Gulf risk corridor
  2. Reappears next to M/T QUIET REEF — STS rendezvous
  3. SHADOW PALM's draught drops 1.8m (loaded → empty)
  4. Retroactive OFAC designation hits QUIET REEF's owner
"""

from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final

SEED_DIR: Final = Path(__file__).parent / "seed_data"

SHADOW_PALM_MMSI: Final = 538009901
SHADOW_PALM_IMO: Final = 9901234
QUIET_REEF_MMSI: Final = 353009902
QUIET_REEF_IMO: Final = 9902345


@dataclass(slots=True)
class Position:
    """One AIS position report."""

    mmsi: int
    timestamp_ms: int
    lat: float
    lon: float
    sog: float
    cog: float
    draught: float
    name: str
    imo: int
    flag: str
    ship_type: int = 80
    source: str = "demo_seed"
    label: str = "SYNTHETIC"


@dataclass(slots=True)
class Designation:
    """One sanctions designation."""

    subject_id: str
    name: str
    imo: int | None
    programme: str
    valid_from_ms: int
    system_from_ms: int
    source: str = "demo_seed"
    label: str = "SYNTHETIC"


@dataclass(slots=True)
class SeedBundle:
    """Everything the demo needs."""

    positions: list[Position] = field(default_factory=list)
    designations: list[Designation] = field(default_factory=list)
    metadata: dict[str, str] = field(default_factory=lambda: {
        "label": "SYNTHETIC",
        "description": "Planted demo storyline — no real vessel is described",
    })


def _ts(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


def _dead_reckon(
    lat: float,
    lon: float,
    course_deg: float,
    speed_knots: float,
    seconds: float,
) -> tuple[float, float]:
    nm = speed_knots * (seconds / 3600)
    km = nm * 1.852
    r = 6371.0
    bearing = math.radians(course_deg)
    lat_r = math.radians(lat)
    lon_r = math.radians(lon)
    new_lat_r = math.asin(
        math.sin(lat_r) * math.cos(km / r)
        + math.cos(lat_r) * math.sin(km / r) * math.cos(bearing)
    )
    new_lon_r = lon_r + math.atan2(
        math.sin(bearing) * math.sin(km / r) * math.cos(lat_r),
        math.cos(km / r) - math.sin(lat_r) * math.sin(new_lat_r),
    )
    return round(math.degrees(new_lat_r), 5), round(math.degrees(new_lon_r), 5)


def _track(
    mmsi: int,
    imo: int,
    name: str,
    flag: str,
    start: datetime,
    lat: float,
    lon: float,
    course: float,
    speed: float,
    draught: float,
    minutes: int,
    step_s: int = 60,
) -> list[Position]:
    positions: list[Position] = []
    t = start
    for _ in range(0, minutes * 60, step_s):
        positions.append(Position(
            mmsi=mmsi,
            timestamp_ms=_ts(t),
            lat=lat,
            lon=lon,
            sog=speed,
            cog=course,
            draught=draught,
            name=name,
            imo=imo,
            flag=flag,
        ))
        lat, lon = _dead_reckon(lat, lon, course, speed, step_s)
        t += timedelta(seconds=step_s)
    return positions


def generate() -> SeedBundle:
    """Generate the full demo seed dataset."""
    bundle = SeedBundle()
    t0 = datetime(2026, 12, 1, 8, 0, 0, tzinfo=UTC)

    # Act 1: SHADOW PALM underway in Persian Gulf, then goes dark
    shadow_track_1 = _track(
        SHADOW_PALM_MMSI, SHADOW_PALM_IMO, "SHADOW PALM", "MHL",
        start=t0, lat=26.5, lon=56.0, course=270, speed=12.0,
        draught=12.5, minutes=120,
    )
    bundle.positions.extend(shadow_track_1)

    # Dark gap: 2 hours silence (no positions emitted)
    dark_start = t0 + timedelta(hours=2)
    dark_end = dark_start + timedelta(hours=16)

    # Act 2: QUIET REEF approaches the rendezvous point
    sts_lat, sts_lon = 26.3, 54.8
    quiet_track = _track(
        QUIET_REEF_MMSI, QUIET_REEF_IMO, "QUIET REEF", "PAN",
        start=t0 + timedelta(hours=12), lat=26.1, lon=54.5, course=30, speed=10.0,
        draught=5.0, minutes=360,
    )
    bundle.positions.extend(quiet_track)

    # SHADOW PALM reappears at rendezvous point, slow (STS)
    shadow_sts = _track(
        SHADOW_PALM_MMSI, SHADOW_PALM_IMO, "SHADOW PALM", "MHL",
        start=dark_end, lat=sts_lat, lon=sts_lon, course=90, speed=1.5,
        draught=12.5, minutes=45,
    )
    bundle.positions.extend(shadow_sts)

    # Act 2b: draught drops after STS
    post_sts_time = dark_end + timedelta(minutes=45)
    shadow_post_sts = _track(
        SHADOW_PALM_MMSI, SHADOW_PALM_IMO, "SHADOW PALM", "MHL",
        start=post_sts_time, lat=sts_lat + 0.05, lon=sts_lon + 0.1,
        course=90, speed=11.0, draught=10.7, minutes=120,
    )
    bundle.positions.extend(shadow_post_sts)

    # Act 3: retroactive OFAC designation
    designation_valid = t0 - timedelta(days=30)
    designation_system = t0 + timedelta(days=1, hours=14)
    bundle.designations.append(Designation(
        subject_id="OFAC-DEMO-99901",
        name="QUIET REEF SHIPPING LTD (SYNTHETIC)",
        imo=QUIET_REEF_IMO,
        programme="IRAN-EO13846",
        valid_from_ms=_ts(designation_valid),
        system_from_ms=_ts(designation_system),
    ))

    return bundle


def write(output_dir: Path | None = None) -> Path:
    """Write seed data to JSON files."""
    out = output_dir or SEED_DIR
    out.mkdir(parents=True, exist_ok=True)

    bundle = generate()

    positions_file = out / "positions.json"
    positions_file.write_text(
        json.dumps(
            [asdict(p) for p in bundle.positions],
            indent=2,
        ),
        encoding="utf-8",
    )

    designations_file = out / "designations.json"
    designations_file.write_text(
        json.dumps(
            [asdict(d) for d in bundle.designations],
            indent=2,
        ),
        encoding="utf-8",
    )

    metadata_file = out / "metadata.json"
    metadata_file.write_text(
        json.dumps(
            {
                **bundle.metadata,
                "positions_count": len(bundle.positions),
                "designations_count": len(bundle.designations),
                "vessels": [
                    {"mmsi": SHADOW_PALM_MMSI, "name": "SHADOW PALM", "role": "dark tanker"},
                    {"mmsi": QUIET_REEF_MMSI, "name": "QUIET REEF", "role": "STS counterparty"},
                ],
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    return out


if __name__ == "__main__":
    path = write()
    print(f"Seed data written to {path}")
