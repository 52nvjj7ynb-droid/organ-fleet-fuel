# Contract — organ-fleet-fuel

Pure decider. One real account in, one fuel-row decision out. No DB, no network,
no wall-clock read inside `decide()` — the spine hands in every atom (including
`now` and the pace gate's own verdict).

## Input `state`

| key | type | required | meaning |
|-----|------|----------|---------|
| `now` | string | no | Reference clock (ISO-8601). When absent, anchored to `quota_reported_at`. |
| `account_email` | string | **yes** | Identity. `""` / synthetic `legacy+<mac>@unlinked.local` → `is_real=false`. |
| `machines` | array | no | Real physical donor boxes only — `[{"name", "burn_4h_tokens"}]`. The spine filters out cloud routines + archived rows first. |
| `burn_4h` | object | no | Account 4h burn from `ApiCall` output — `{total_tokens, cost_usd, calls}`. |
| `target_bucket` | string | no | Bucket the pace gate evaluates (`sonnet` / `opus` / `all_models`). Default `all_models`. |
| `weekly_utilization_pct` | number | no | % of the target bucket burned this cycle. |
| `pace` | object | no | The pace gate's verdict — `{x_pct, b_pct, gate_allowing}`. READ, never re-derived. |
| `waste` | object | no | `compute_waste_projection` output — `{projected_unused_pct, reason, hours_elapsed_in_week, current_utilization_pct, weekly_resets_at}`. |
| `quota_reported_at` | string | no | Last confirmed quota timestamp (ISO-8601). Drives freshness. |
| `steady_target_4h` | integer | no | `compute_steady_burn_target_4h` output (pass-through). |

Nested keys (`pace.x_pct`, `waste.weekly_resets_at`, `machines[i].name`,
`burn_4h.total_tokens`, …) are read off their parent objects, **not** off
`state` — so they are not top-level ports.

## Output `output`

25 fields — see `ports.json`. Highlights:

| key | type | meaning |
|-----|------|---------|
| `is_real` | boolean | Non-synthetic email AND ≥1 real machine. `false` → drop from the view. |
| `box_types` | array | `mac` / `vps` / `unknown` inferred from machine hostnames. |
| `live_boxes` | integer | Real machines with >0 4h burn (output-truth, not heartbeat). |
| `pace_position` | string | `over` (gate holding) / `under` (gate allowing) / `unknown`. |
| `pace_delta` | number | `b_pct - x_pct`. Positive = over = gate holds; negative = under = headroom. |
| `trustworthy` | boolean | `freshness_state == "fresh"`. The pace verdict is only worth reading when true. |
| `freshness_state` | string | `fresh` / `stale` / `never`. |
| `runs_out_iso` | string | Projected UTC moment utilization hits 100% at the current rate. |
| `runs_out_before_reset` | boolean | Whether run-out lands before the next weekly reset (early-lockout vs waste). |
| `capacity_returns_at_iso` | string | For a resting account, when the gate reopens (`x` catches `b`, capped at reset). |
| `recommendation` | string | `feed` / `rest` / `refresh_quota` / `drop_ghost` / `hold` / `unknown`. |

`rationale` (string) and `self_metric` (object) sit beside `output` in the
envelope. They are **not** ports — only `output.*` keys are.

## Decision order (freshness-first)

1. not real → `drop_ghost`
2. not trustworthy (stale/never quota) → `refresh_quota` — **before** any pace action
3. gate holding (`gate_allowing == false`) → `rest`
4. under pace → `feed`
5. otherwise → `hold`

## Fail-safe

Malformed/empty/`None` `state`, or any internal error, yields the full output
key-set with `is_real=false`, `recommendation="unknown"`, conservative nulls.
Every code path writes all 25 output keys (checked by `check_ports.py` + tests).
