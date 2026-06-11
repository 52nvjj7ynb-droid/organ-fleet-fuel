#!/usr/bin/env python3
"""
Fleet Fuel Organ — extracted decision logic from discovery-engine.

A pure decider that classifies a single **real** account's fuel state for the
operator dashboard — box composition, pace position (the regulator), read
freshness (the headline failure mode), run-out / capacity-return projections,
and an operator recommendation — from *measured* atoms the spine hands in.

This is the pure core of discovery-engine's ``app/services/fleet_fuel.py``
(``compute_fuel_row`` + the ``is_real_account`` / ``is_synthetic_email`` /
``infer_box_type`` primitives). The impure parts stay the spine's job:
  * fetching the atoms from the DB — the 4h burn (from ``ApiCall`` output,
    never heartbeat), the target bucket + its weekly utilization, the waste
    projection, the last-confirmed quota timestamp, and the **pace gate's own
    verdict** (``should_pause_for_pace`` — the live regulator, READ here, never
    re-derived) — the organ is *handed* these in ``state``,
  * running ``unscoped()`` and reading the wall clock — ``now`` is passed in
    ``state`` (or anchored deterministically to the quota report),
  * rendering the dashboard — the organ only *decides* the row.

Operator model (faithful to the source, item #13574): the regulator is the
pace gate's OVER/UNDER read — compare ``x`` (% of the weekly cycle elapsed)
against ``b`` (target bucket utilization %). ``x > b`` → behind pace → gate
ALLOWS claims; ``x <= b`` → racing the cap → gate HOLDS. There is NO
operator-reserve term. The CRITICAL signal is **read freshness**: a stale
quota reading silently breaks the over/under comparison, so an untrustworthy
row's pace verdict is worthless by construction regardless of what it says —
the organ surfaces ``trustworthy`` and recommends ``refresh_quota`` ahead of
any pace action.

Truth-over-heartbeat (consistent with ``fleet_truth.py``): burn and
``live_boxes`` are measured from ``ApiCall`` output, never from heartbeat. Only
**real** accounts get a fuel row — a synthetic ``legacy+<mac>@unlinked.local``
ghost or a machine-less account is dropped (``is_real=false``).

Contract (see CONTRACT.md):
  INPUT state: {
    "now": "2026-06-11T12:00:00Z" | null,   # reference clock (optional; when
                                            # absent, anchored to quota_reported_at)
    "account_email": "tom@example.com",      # identity; "" / ghost → is_real=false
    "machines": [                            # real physical donor boxes only
      {"name": "Tom-MBP.local", "burn_4h_tokens": 1500000}, ...
    ],
    "burn_4h": {"total_tokens": int, "cost_usd": float, "calls": int},
    "target_bucket": "sonnet"|"opus"|"all_models",
    "weekly_utilization_pct": 42.0 | null,
    "pace": {"x_pct": 30.0, "b_pct": 42.0, "gate_allowing": true} | null,
    "waste": {                               # output of compute_waste_projection
      "projected_unused_pct": 12.0, "reason": "on_track_to_cap",
      "hours_elapsed_in_week": 50.0, "current_utilization_pct": 42.0,
      "weekly_resets_at": "2026-06-15T20:00:00Z"
    } | null,
    "quota_reported_at": "2026-06-11T11:30:00Z" | null,
    "steady_target_4h": 5000000 | null       # compute_steady_burn_target_4h output
  }

  INPUT context (all optional): {
    "stale_after_secs": 3600,                # quota reading older than this == stale
    "mac_hints": [...], "vps_hints": [...]   # override box-type keyword sets
  }

  OUTPUT: {
    "output": { ... 24 fuel-row fields ... },   # see ports.json / CONTRACT.md
    "rationale": str,
    "self_metric": {confidence, decision_path, recommendation, is_real}
  }

The organ is pure: all inputs via JSON, no DB/network/clock calls,
deterministic, and fail-safe — malformed or empty ``state`` yields a complete
but conservative row (``is_real=false``, ``recommendation="unknown"``). It
never invents a confident pace verdict from absent data. Stdlib-only.
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta, timezone

# Defaults mirror discovery-engine's fleet_fuel.py + quota_freshness constants.
_DEFAULT_STALE_AFTER_SECS = 3600.0  # quota_freshness.STALE_AFTER_SECS shape
_DEFAULT_MAC_HINTS = ("mac", "mbp", "imac", "macbook", "mini", ".local", "darwin")
_DEFAULT_VPS_HINTS = (
    "ubuntu", "debian", "hetzner", "vps", "cx22", "linux", "srv",
    "server", "droplet", "cloud", "vultr", "fedora",
)

# Synthetic / ghost account marker (api_v1.workers_register mints
# ``legacy+<mac>@unlinked.local`` for an unbound worker).
_SYNTHETIC_EMAIL_PREFIX = "legacy+"
_SYNTHETIC_EMAIL_DOMAIN = "@unlinked.local"

BOX_MAC = "mac"
BOX_VPS = "vps"
BOX_UNKNOWN = "unknown"

PACE_OVER = "over"        # ahead of time-fair pace; gate holds claims
PACE_UNDER = "under"      # behind pace, has headroom; gate allows claims
PACE_UNKNOWN = "unknown"  # no fresh pace verdict to position against

FRESH = "fresh"
STALE = "stale"
NEVER = "never"


# --------------------------------------------------------------------------
# Pure primitives (lifted verbatim from fleet_fuel.py's pure layer).
# --------------------------------------------------------------------------

def is_synthetic_email(email) -> bool:
    """True iff ``email`` is a register-minted placeholder (ghost marker)."""
    e = (email or "").strip().lower() if isinstance(email, str) else ""
    if not e:
        return True
    return e.startswith(_SYNTHETIC_EMAIL_PREFIX) or _SYNTHETIC_EMAIL_DOMAIN in e


def is_real_account(email, real_physical_machine_count: int) -> bool:
    """Real iff a non-synthetic email AND >= 1 real physical machine."""
    if is_synthetic_email(email):
        return False
    return real_physical_machine_count > 0


def infer_box_type(name, mac_hints=_DEFAULT_MAC_HINTS, vps_hints=_DEFAULT_VPS_HINTS) -> str:
    """Best-effort Mac / VPS classification from a hostname. Mac hints win."""
    n = (name or "").strip().lower() if isinstance(name, str) else ""
    if not n:
        return BOX_UNKNOWN
    if any(h in n for h in mac_hints):
        return BOX_MAC
    if any(h in n for h in vps_hints):
        return BOX_VPS
    return BOX_UNKNOWN


# --------------------------------------------------------------------------
# Helpers.
# --------------------------------------------------------------------------

def _parse_iso(value):
    """Parse an ISO-8601 timestamp to a naive-UTC datetime, or None."""
    if not value or not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _num(value, default):
    """Coerce to float, falling back to ``default`` on None/garbage."""
    try:
        if value is None:
            return float(default)
        return float(value)
    except (TypeError, ValueError):
        return float(default)


def _seq(value, default):
    """Coerce a hint-list to a tuple, falling back to ``default``."""
    if isinstance(value, (list, tuple)):
        return tuple(str(x).lower() for x in value)
    return default


def _iso_z(dt):
    return dt.isoformat() + "Z" if dt is not None else None


def decide(state: dict, context: dict | None = None) -> dict:
    """Classify one real account's fuel state from handed-in atoms.

    Pure, deterministic, fail-safe — a malformed/empty ``state`` yields a
    complete but conservative row (``is_real=false``, ``recommendation``
    ``"unknown"``). Never invents a pace verdict from absent data."""
    context = context or {}

    try:
        stale_after = _num(context.get("stale_after_secs"), _DEFAULT_STALE_AFTER_SECS)
        mac_hints = _seq(context.get("mac_hints"), _DEFAULT_MAC_HINTS)
        vps_hints = _seq(context.get("vps_hints"), _DEFAULT_VPS_HINTS)

        if not isinstance(state, dict) or not state:
            return _conservative("No state supplied — cannot fuel-classify an "
                                 "account; dropping (no row).", "empty_state")

        account_email = state.get("account_email")
        machines = state.get("machines")
        machines = machines if isinstance(machines, list) else []
        burn_4h = state.get("burn_4h")
        burn_4h = burn_4h if isinstance(burn_4h, dict) else {}
        target_bucket = state.get("target_bucket") or "all_models"
        weekly_util = state.get("weekly_utilization_pct")
        if not isinstance(weekly_util, (int, float)):
            weekly_util = None
        pace = state.get("pace")
        pace = pace if isinstance(pace, dict) else None
        waste = state.get("waste")
        waste = waste if isinstance(waste, dict) else None
        steady_target_4h = state.get("steady_target_4h")
        if not isinstance(steady_target_4h, (int, float)) or isinstance(steady_target_4h, bool):
            steady_target_4h = None
        else:
            steady_target_4h = int(steady_target_4h)

        # Reference clock: spine passes state.now; else anchor to the quota
        # report so freshness/run-out math stays deterministic.
        reported_at = _parse_iso(state.get("quota_reported_at"))
        now = _parse_iso(state.get("now")) or reported_at

        # --- realness gate -------------------------------------------------
        machine_count = len(machines)
        real = is_real_account(account_email, machine_count)

        # --- box composition + live boxes (output-truth) -------------------
        box_types: list = []
        live_boxes = 0
        for m in machines:
            md = m if isinstance(m, dict) else {}
            name = md.get("name")
            bt = infer_box_type(name, mac_hints, vps_hints)
            if bt not in box_types:
                box_types.append(bt)
            if _num(md.get("burn_4h_tokens"), 0) > 0:
                live_boxes += 1
        if not box_types:
            box_types = [BOX_UNKNOWN]

        # --- read freshness (THE headline) ---------------------------------
        if reported_at is None:
            freshness_state = NEVER
            age_secs = None
        elif now is not None:
            age_secs = max(0.0, (now - reported_at).total_seconds())
            freshness_state = FRESH if age_secs <= stale_after else STALE
        else:
            # have a report but no clock to age it — treat as fresh-unknown,
            # conservatively NOT trustworthy.
            age_secs = None
            freshness_state = STALE
        trustworthy = freshness_state == FRESH

        # --- pace position (READ the gate, never re-derive) ----------------
        x_pct = pace.get("x_pct") if pace else None
        b_pct = pace.get("b_pct") if pace else None
        gate_allowing = pace.get("gate_allowing") if pace else None
        x_pct = float(x_pct) if isinstance(x_pct, (int, float)) and not isinstance(x_pct, bool) else None
        b_pct = float(b_pct) if isinstance(b_pct, (int, float)) and not isinstance(b_pct, bool) else None
        if not isinstance(gate_allowing, bool):
            gate_allowing = None

        if x_pct is None or b_pct is None or gate_allowing is None:
            pace_position = PACE_UNKNOWN
        elif not gate_allowing:
            pace_position = PACE_OVER   # racing the cap; gate holding
        else:
            pace_position = PACE_UNDER  # headroom; gate allowing

        pace_delta = round(b_pct - x_pct, 1) if (b_pct is not None and x_pct is not None) else None

        # --- run-out projection (pure, from waste atoms) -------------------
        runs_out_iso = None
        runs_out_before_reset = None
        weekly_resets_at = _parse_iso(waste.get("weekly_resets_at")) if waste else None
        if waste and now is not None:
            hrs = waste.get("hours_elapsed_in_week")
            cur = waste.get("current_utilization_pct")
            hrs = float(hrs) if isinstance(hrs, (int, float)) and not isinstance(hrs, bool) else None
            cur = float(cur) if isinstance(cur, (int, float)) and not isinstance(cur, bool) else None
            if hrs is not None and cur is not None and hrs > 0.5 and cur > 0:
                rate = cur / hrs  # %/hour
                hours_to_full = (100.0 - cur) / rate if rate > 0 else None
                if hours_to_full is not None:
                    runs_out_dt = now + timedelta(hours=max(0.0, hours_to_full))
                    runs_out_iso = _iso_z(runs_out_dt)
                    if weekly_resets_at is not None:
                        runs_out_before_reset = runs_out_dt < weekly_resets_at

        waste_projected_unused_pct = None
        waste_reason = None
        if waste:
            wpu = waste.get("projected_unused_pct")
            waste_projected_unused_pct = float(wpu) if isinstance(wpu, (int, float)) and not isinstance(wpu, bool) else None
            wr = waste.get("reason")
            waste_reason = wr if isinstance(wr, str) else None

        # --- capacity-returns-at (for a RESTING account) -------------------
        capacity_returns_at = None
        if gate_allowing is False:
            cand = None
            if b_pct is not None and x_pct is not None and b_pct > x_pct:
                cand = now + timedelta(hours=(b_pct - x_pct) / 100.0 * 168.0) if now is not None else None
            if weekly_resets_at is not None and (cand is None or weekly_resets_at < cand):
                cand = weekly_resets_at
            capacity_returns_at = cand

        # --- recommendation (freshness-first, faithful to the source) ------
        if not real:
            recommendation, decision_path, confidence = "drop_ghost", "not_real", 1.0
        elif not trustworthy:
            # The headline failure mode: a stale/never reading makes the pace
            # verdict untrustworthy regardless of value.
            recommendation, decision_path, confidence = "refresh_quota", freshness_state, 1.0
        elif gate_allowing is False:
            recommendation, decision_path, confidence = "rest", "gate_holding", 1.0
        elif pace_position == PACE_UNDER:
            recommendation, decision_path, confidence = "feed", "under_pace", 1.0
        else:
            recommendation, decision_path, confidence = "hold", "no_action", 0.9

        rationale = _rationale(
            real=real, email=account_email, freshness_state=freshness_state,
            pace_position=pace_position, x_pct=x_pct, b_pct=b_pct,
            recommendation=recommendation, box_types=box_types,
            machine_count=machine_count, live_boxes=live_boxes,
        )

        return {
            "output": {
                "is_real": real,
                "account_email": account_email,
                "box_types": box_types,
                "machine_count": machine_count,
                "live_boxes": live_boxes,
                "burn_4h_tokens": int(_num(burn_4h.get("total_tokens"), 0)),
                "burn_4h_usd": round(_num(burn_4h.get("cost_usd"), 0.0), 2),
                "burn_4h_calls": int(_num(burn_4h.get("calls"), 0)),
                "target_bucket": target_bucket,
                "weekly_utilization_pct": weekly_util,
                "pace_position": pace_position,
                "pace_week_elapsed_pct": (round(x_pct, 1) if x_pct is not None else None),
                "pace_bucket_pct": (round(b_pct, 1) if b_pct is not None else None),
                "pace_delta": pace_delta,
                "gate_allowing_claims": gate_allowing,
                "trustworthy": trustworthy,
                "freshness_state": freshness_state,
                "quota_reported_at_iso": _iso_z(reported_at),
                "waste_projected_unused_pct": waste_projected_unused_pct,
                "waste_reason": waste_reason,
                "steady_target_4h": steady_target_4h,
                "runs_out_iso": runs_out_iso,
                "runs_out_before_reset": runs_out_before_reset,
                "capacity_returns_at_iso": _iso_z(capacity_returns_at),
                "recommendation": recommendation,
            },
            "rationale": rationale,
            "self_metric": {
                "confidence": confidence,
                "decision_path": decision_path,
                "recommendation": recommendation,
                "is_real": real,
            },
        }
    except Exception as e:  # noqa: BLE001 — fail-safe to the conservative row
        return _conservative(f"Organ error ({e}) — failing safe to no row.",
                             "decision_error", confidence=0.0)


def _rationale(*, real, email, freshness_state, pace_position, x_pct, b_pct,
               recommendation, box_types, machine_count, live_boxes) -> str:
    who = email or "account"
    if not real:
        return (f"{who} is NOT a real fuel-able account (synthetic/ghost email "
                f"or no real physical machine, machine_count={machine_count}) — "
                "drop from the fuel view.")
    boxes = "+".join(box_types)
    comp = f"{machine_count} box(es) [{boxes}], {live_boxes} live (output-truth)"
    if recommendation == "refresh_quota":
        return (f"{who}: quota reading is {freshness_state.upper()} — its pace "
                "verdict is untrustworthy by construction. Refresh the quota "
                f"poll before trusting any over/under read. {comp}.")
    pace = (f"{b_pct:.0f}% burned vs {x_pct:.0f}% week elapsed"
            if (x_pct is not None and b_pct is not None) else "no pace verdict")
    if recommendation == "rest":
        return (f"{who} is OVER pace ({pace}) — the gate is HOLDING claims until "
                f"time catches up. Rest. {comp}.")
    if recommendation == "feed":
        return (f"{who} is UNDER pace ({pace}) — headroom, the gate is ALLOWING "
                f"claims. Feed it work. {comp}.")
    return (f"{who}: fresh reading, {pace} — no actionable pace signal, hold. "
            f"{comp}.")


def _conservative(rationale: str, decision_path: str, *, confidence: float = 0.3) -> dict:
    """Complete but conservative row: not real, no recommendation, drop."""
    return {
        "output": {
            "is_real": False,
            "account_email": None,
            "box_types": [BOX_UNKNOWN],
            "machine_count": 0,
            "live_boxes": 0,
            "burn_4h_tokens": 0,
            "burn_4h_usd": 0.0,
            "burn_4h_calls": 0,
            "target_bucket": "all_models",
            "weekly_utilization_pct": None,
            "pace_position": PACE_UNKNOWN,
            "pace_week_elapsed_pct": None,
            "pace_bucket_pct": None,
            "pace_delta": None,
            "gate_allowing_claims": None,
            "trustworthy": False,
            "freshness_state": NEVER,
            "quota_reported_at_iso": None,
            "waste_projected_unused_pct": None,
            "waste_reason": None,
            "steady_target_4h": None,
            "runs_out_iso": None,
            "runs_out_before_reset": None,
            "capacity_returns_at_iso": None,
            "recommendation": "unknown",
        },
        "rationale": rationale,
        "self_metric": {
            "confidence": confidence,
            "decision_path": decision_path,
            "recommendation": "unknown",
            "is_real": False,
        },
    }


def main() -> int:
    path = os.environ.get("ORGAN_INPUT")
    raw = open(path).read() if path else sys.stdin.read()
    try:
        payload = json.loads(raw)
        state = payload["state"]
    except Exception as e:  # noqa: BLE001
        print(json.dumps({"error": f"invalid input: {e}"}), file=sys.stderr)
        return 1
    print(json.dumps(decide(state, payload.get("context")), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
