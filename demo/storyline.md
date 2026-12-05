# TIDELINE Demo Storyline

**Duration:** 3 minutes (main) + 60-second cut
**Data:** 100% SYNTHETIC — every hull, name and IMO is invented.

---

## Act 1 — The suspicious tanker (0:00–0:45)

**Screen:** Control Tower → Fleet Map

> "This is TIDELINE's control tower. We're watching live AIS for our portfolio.
> One vessel — the M/T SHADOW PALM — just went dark in the Persian Gulf risk
> corridor. TIDELINE detected it in 2 hours, the threshold for that zone."

**What to show:**
1. Fleet map with vessels plotted (MapLibre)
2. Click on SHADOW PALM → alert badge: `DARK_GAP` severity HIGH
3. Vessel 360° pane opens — identity history, flag, IMO, risk score

---

## Act 2 — STS rendezvous and draught change (0:45–1:30)

**Screen:** Workbench → Alert Inbox

> "16 hours later, SHADOW PALM reappears — right next to the M/T QUIET REEF,
> both at under 3 knots for over 30 minutes. TIDELINE flags the STS meeting.
> Then SHADOW PALM's draught drops 1.8 metres. She was loaded. Now she's not."

**What to show:**
1. Alert inbox filtered by SHADOW PALM — 3 findings: DARK_GAP, STS_MEETING, DRAUGHT_CHANGE
2. STS detail: H3 cell, duration 42 min, both vessels named
3. Draught before/after with offshore check
4. Composite risk score: 78/100 with factor breakdown

---

## Act 3 — Retroactive sanctions hit (1:30–2:00)

**Screen:** Workbench → Sanctions Time Machine

> "Now the kicker. Yesterday's OFAC update designated QUIET REEF's beneficial
> owner. TIDELINE's bitemporal ledger knows that when the STS happened, we
> didn't know. But now we do. The lookback query finds it instantly."

**What to show:**
1. Sanctions time machine panel — set valid_time to STS date, system_time to today
2. Query (d) result: QUIET REEF was designated at valid time, unknown at system time of STS
3. Screening result: MATCH (IMO-based, not fuzzy)

---

## Act 4 — Evidence and chaos proof (2:00–2:45)

**Screen:** Workbench → Evidence Pack, then Control Tower → Chaos Console

> "The compliance team builds a signed evidence pack — PDF, JSON, SHA-256
> manifest, Ed25519 signature. Byte-identical on rebuild. Then we prove the
> pipeline itself: Break My Pipeline runs chaos scenario s04 — a 6-hour
> blackout. Zero unaccounted events, zero duplicate effects, oracle parity."

**What to show:**
1. Evidence pack download → show manifest with hashes
2. Chaos console: select s04, click Run
3. Receipt: `0 unaccounted | 0 duplicate | oracle: PASS | [LOCAL] SYNTHETIC`

---

## Act 5 — Multi-tenant and FinOps (2:45–3:00)

**Screen:** Control Tower → Tenant Switcher, then FinOps

> "Switch tenant — Alpha Bank sees only its portfolio. North Sea Mutual sees
> only theirs. Same pipeline, same Gold table, isolated by governance. And
> every API call, every screening, every byte of storage is tracked per tenant."

**What to show:**
1. Tenant switcher: Alpha Bank → vessels change
2. Switch to North Sea Mutual → different vessels
3. FinOps panel: per-tenant cost breakdown

---

## Screenshots (5 for LinkedIn carousel)

1. **Fleet map** with alert badges (1200x1500) — the hook image
2. **Vessel 360°** with risk score breakdown (1080x1350)
3. **Sanctions time machine** showing lookback query (1080x1350)
4. **Chaos console** with 0/0 receipt (1080x1350)
5. **Evidence pack** manifest with signature verification (1080x1350)

## Recording instructions

1. Set browser to 1920x1080 (or scale 150% on a 4K display)
2. Use Playwright's `--headed --slow-mo=500` for smooth mouse movement
3. Record with OBS or the browser's built-in recorder
4. Export as WebM (VP9) at 30fps
5. Add captions from the script above using a subtitle editor
