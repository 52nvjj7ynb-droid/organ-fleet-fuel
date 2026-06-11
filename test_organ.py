"""Tests for the Fleet Fuel organ + its ports conformance check."""
from __future__ import annotations

import json
import os
import subprocess
import sys

import organ

HERE = os.path.dirname(os.path.abspath(__file__))

# Full declared output set (must match ports.json outputs exactly).
EXPECTED_OUTPUT_KEYS = {
    "is_real", "account_email", "box_types", "machine_count", "live_boxes",
    "burn_4h_tokens", "burn_4h_usd", "burn_4h_calls", "target_bucket",
    "weekly_utilization_pct", "pace_position", "pace_week_elapsed_pct",
    "pace_bucket_pct", "pace_delta", "gate_allowing_claims", "trustworthy",
    "freshness_state", "quota_reported_at_iso", "waste_projected_unused_pct",
    "waste_reason", "steady_target_4h", "runs_out_iso", "runs_out_before_reset",
    "capacity_returns_at_iso", "recommendation",
}


def _sample(name):
    with open(os.path.join(HERE, "samples", name)) as f:
        p = json.load(f)
    return p.get("state"), p.get("context")


# --- realness gate --------------------------------------------------------

def test_ghost_email_drops():
    state, ctx = _sample("ghost_unlinked_drop.json")
    out = organ.decide(state, ctx)["output"]
    assert out["is_real"] is False
    assert out["recommendation"] == "drop_ghost"


def test_no_machine_is_not_real():
    out = organ.decide({"account_email": "x@y.com", "machines": []}, {})["output"]
    assert out["is_real"] is False
    assert out["recommendation"] == "drop_ghost"


def test_real_needs_email_and_machine():
    out = organ.decide(
        {"account_email": "x@y.com", "machines": [{"name": "a.local"}]}, {}
    )["output"]
    assert out["is_real"] is True


# --- freshness is the headline -------------------------------------------

def test_stale_quota_recommends_refresh_over_pace():
    state, ctx = _sample("real_stale_quota_refresh.json")
    out = organ.decide(state, ctx)["output"]
    assert out["trustworthy"] is False
    assert out["freshness_state"] == "stale"
    # freshness beats the pace verdict even though the gate is holding.
    assert out["recommendation"] == "refresh_quota"


def test_never_reported_is_never():
    out = organ.decide(
        {"account_email": "x@y.com", "machines": [{"name": "a.local"}],
         "quota_reported_at": None}, {}
    )["output"]
    assert out["freshness_state"] == "never"
    assert out["trustworthy"] is False


# --- pace position (read the gate, never re-derive) -----------------------

def test_under_pace_feeds():
    state, ctx = _sample("real_under_pace_feed.json")
    out = organ.decide(state, ctx)["output"]
    assert out["pace_position"] == "under"
    assert out["gate_allowing_claims"] is True
    assert out["recommendation"] == "feed"
    assert out["pace_delta"] == -20.0  # b(30) - x(50)


def test_over_pace_rests():
    state, ctx = _sample("real_over_pace_resting.json")
    out = organ.decide(state, ctx)["output"]
    assert out["pace_position"] == "over"
    assert out["gate_allowing_claims"] is False
    assert out["recommendation"] == "rest"
    assert out["pace_delta"] == 28.0  # b(78) - x(50)


def test_missing_pace_is_unknown():
    out = organ.decide(
        {"account_email": "x@y.com", "machines": [{"name": "a.local"}],
         "quota_reported_at": "2026-06-11T11:59:00Z", "now": "2026-06-11T12:00:00Z"},
        {},
    )["output"]
    assert out["pace_position"] == "unknown"
    assert out["pace_delta"] is None


# --- box composition + live boxes (output-truth) --------------------------

def test_box_types_and_live_boxes():
    state, ctx = _sample("real_under_pace_feed.json")
    out = organ.decide(state, ctx)["output"]
    assert out["machine_count"] == 2
    assert set(out["box_types"]) == {"mac", "vps"}
    assert out["live_boxes"] == 1  # only the mac has >0 burn


# --- run-out + capacity-return projections --------------------------------

def test_capacity_returns_for_resting_account():
    state, ctx = _sample("real_over_pace_resting.json")
    out = organ.decide(state, ctx)["output"]
    # gate holding -> capacity_returns_at is computed (b>x or reset).
    assert out["capacity_returns_at_iso"] is not None


def test_runs_out_projected_when_utilization_positive():
    state, ctx = _sample("real_over_pace_resting.json")
    out = organ.decide(state, ctx)["output"]
    assert out["runs_out_iso"] is not None
    assert isinstance(out["runs_out_before_reset"], bool)


# --- fail-safe contract ---------------------------------------------------

def test_empty_state_is_conservative():
    out = organ.decide({}, {})["output"]
    assert out["is_real"] is False
    assert out["recommendation"] == "unknown"
    assert set(out.keys()) == EXPECTED_OUTPUT_KEYS


def test_none_state_is_conservative():
    out = organ.decide(None, None)["output"]
    assert out["is_real"] is False
    assert set(out.keys()) == EXPECTED_OUTPUT_KEYS


def test_every_path_writes_full_output_set():
    for name in os.listdir(os.path.join(HERE, "samples")):
        if not name.endswith(".json"):
            continue
        state, ctx = _sample(name)
        out = organ.decide(state, ctx)["output"]
        assert set(out.keys()) == EXPECTED_OUTPUT_KEYS, name


def test_envelope_has_rationale_and_self_metric():
    state, ctx = _sample("real_under_pace_feed.json")
    res = organ.decide(state, ctx)
    assert isinstance(res["rationale"], str) and res["rationale"]
    assert res["self_metric"]["recommendation"] == "feed"


# --- ports conformance gate (the connection standard) ---------------------

def test_check_ports_passes():
    proc = subprocess.run(
        [sys.executable, os.path.join(HERE, "check_ports.py")],
        capture_output=True, text=True,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout


def test_ports_outputs_match_expected():
    with open(os.path.join(HERE, "ports.json")) as f:
        ports = json.load(f)
    declared = {p["name"] for p in ports["outputs"]}
    assert declared == EXPECTED_OUTPUT_KEYS
