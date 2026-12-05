# Recording Instructions

## Prerequisites

1. Docker Desktop running
2. `make up-core` and `make up-app` running
3. Seed data loaded: `uv run python demo/seed.py`
4. Browser at 1920x1080

## 3-Minute Demo Video

### Setup
```bash
make up-core
make up-app
uv run python demo/seed.py
# Open http://localhost:4174 (control tower)
# Open http://localhost:4173 (workbench)
```

### Recording
1. Use OBS Studio (free) or browser DevTools recorder
2. Set output: `demo/videos/tideline_demo_3min.webm` (VP9, 30fps)
3. Follow `demo/storyline.md` acts 1-5
4. Add captions afterward using a subtitle tool

### 60-Second Cut
Same recording, keep only:
- Fleet map with alert (10s)
- STS + draught finding (15s)
- Sanctions time machine hit (10s)
- Chaos console 0/0 receipt (10s)
- Tenant switch (10s)
- End card with repo link (5s)

## 5 LinkedIn Screenshots

Take each at the specified resolution:

| # | Screen | Resolution | File |
|---|---|---|---|
| 1 | Control Tower → Fleet Map with alerts | 1200x1500 | `screenshots/01_fleet_map.png` |
| 2 | Workbench → Vessel 360 with risk score | 1080x1350 | `screenshots/02_vessel_360.png` |
| 3 | Control Tower → Sanctions Time Machine | 1080x1350 | `screenshots/03_time_machine.png` |
| 4 | Control Tower → Chaos Console, receipt shown | 1080x1350 | `screenshots/04_chaos_receipt.png` |
| 5 | Workbench → Evidence pack manifest | 1080x1350 | `screenshots/05_evidence_pack.png` |

### How to take the right size
```
# Chrome DevTools → Toggle device toolbar → set custom size
# Or use the Playwright screenshot command:
npx playwright screenshot --viewport-size=1200,1500 http://localhost:4174 screenshots/01_fleet_map.png
```
