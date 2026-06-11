# organ-fleet-fuel

Pure decision organ: classify a single **real** account's *fuel state* for the
operator dashboard — box composition, pace position (the regulator), read
freshness (the headline failure mode), run-out / capacity-return projections,
and an operator recommendation — from measured atoms the spine hands in.

Extracted from discovery-engine `app/services/fleet_fuel.py` (`compute_fuel_row`
plus the `is_real_account` / `is_synthetic_email` / `infer_box_type` pure
primitives). The DB fetch, `unscoped()` query, wall-clock read, and dashboard
render stay in the spine; the organ only **decides** the row.

## Operator model (faithful to item #13574)

The regulator is the pace gate's OVER/UNDER read: compare `x` (% of the weekly
cycle elapsed) against `b` (target bucket utilization %).

- `x > b` → behind pace → gate **allows** claims (`recommendation="feed"`)
- `x <= b` → racing the cap → gate **holds** claims (`recommendation="rest"`)

There is **no operator-reserve** term. The CRITICAL signal is **read
freshness**: a stale quota reading silently breaks the over/under comparison, so
an untrustworthy row's pace verdict is worthless by construction — the organ
surfaces `trustworthy` and recommends `refresh_quota` *ahead of* any pace
action. Burn and `live_boxes` are measured from `ApiCall` output, never
heartbeat (truth-over-heartbeat).

## Usage

```bash
ORGAN_INPUT=samples/real_under_pace_feed.json python3 organ.py
echo '{"state": {...}, "context": {...}}' | python3 organ.py
```

`decide(state, context)` is pure, stdlib-only, deterministic, and fail-safe: a
malformed/empty `state` returns a complete-but-conservative row
(`is_real=false`, `recommendation="unknown"`). It never invents a pace verdict
from absent data.

## Connection standard (ports)

`ports.json` declares the typed `inputs` / `outputs` per the orchestrator
connection standard. `check_ports.py` asserts the manifest parses, every type is
in the vocabulary (`types.json`), and `decide()` reads/writes exactly the
declared names. See `CONTRACT.md`.

> `types.json` is **vendored** — the canonical
> `Data-Flow-Advisory/orchestrator@feat/drift-gate/types.json` (and
> `CONNECTORS.md`) returned 404 at build time. Reconcile when reachable.

## Conformance

CI (`.github/workflows/conformance.yml`) shadow-runs the organ on every
`samples/*.json`, runs `check_ports.py`, and runs the pytest suite.
