"""Tenant-local Stiehl comparison. This module never writes a production decision."""

import hashlib
import json
import math
import uuid

import numpy as np

from .learning import parse_time

PROCESS = "mct_stiehl"
RMS = ("torque_spindle_rms", "force_x_rms", "force_y_rms", "force_z_rms")
UNITS = ("s", "min")
VERSION = 1


def digest(text):
    return hashlib.sha256(text.encode("utf8")).hexdigest()


def advance(model, state, values, t):
    """One prefix-only prediction. No access to labels, total life or future cuts."""
    if not math.isfinite(t) or t <= state.get("time", 0):
        raise ValueError("Non-increasing contact time")
    v = np.asarray(values, dtype=float)
    if v.shape != (4,) or not np.isfinite(v).all() or (v < 0).any() or (v > 1e9).any():
        raise ValueError("Invalid cutting RMS")
    x = np.log(v + 1e-8).tolist()
    anchor = state.get("anchor", [])
    recent = (state.get("recent", []) + [x])[-35:]
    features = np.zeros(8)
    if len(anchor) < 20:
        anchor = anchor + [x]
    else:
        relative = np.array(recent) - np.median(anchor, axis=0)
        current = np.median(relative[-15:], axis=0)
        features[:4] = current
        features[4:] = current - np.median(relative[:-20], axis=0)
    fit = model["model"]
    z = float(np.r_[t / model["initial"], features] @ fit["coef"] + fit["intercept"])
    clock = t / model["limit"] - 1
    margin = max(clock, min(t / model["earliest"] - 1, z - model["guard"]))
    if not all(map(math.isfinite, (z, clock, margin))):
        raise ValueError("Invalid comparison")
    start = state.get("since") if margin > 0 else None
    if margin > 0 and start is None:
        start = t
    confirmed = clock > 0 or (start is not None and t - start >= model["delay"])
    return dict(time=t, since=start, recent=recent, anchor=anchor), dict(
        scheduled=clock > 0,
        prior=margin > 0,
        confirmed=confirmed,
        clock_score=clock,
        prior_score=margin,
        score=clock if margin > 0 and not confirmed else margin,
    )


def register(engine, model):
    """Only called by the local operator, never from the API."""
    # Each enable starts a distinct prospective evaluation, including after rollback.
    raw = json.dumps(dict(model, session=uuid.uuid4().hex), sort_keys=True, allow_nan=False)
    key = digest(raw)
    with engine.db() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS mct_comparisons(
        id TEXT PRIMARY KEY, scope TEXT, family TEXT, demo INTEGER, active INTEGER, body TEXT)""")
        where = (model["scope"], model["family"], model["demo"])
        db.execute("UPDATE mct_comparisons SET active=0 WHERE scope=? AND family=? AND demo=?", where)
        db.execute("INSERT INTO mct_comparisons VALUES(?,?,?,?,1,?)", (key, *where, raw))
    return key


def compare(db, engine, payload, result, scope, raw, previous, state):
    # An unavailable comparison must never hide an existing alarm.
    info = payload.get("mct_comparison")
    if info is None:
        return
    key = None

    def stop(reason):
        result["mct_shadow"] = {"status": reason}
        if key:
            result["mct_shadow"]["id"] = key

    try:
        if not isinstance(info, dict) or not isinstance(info.get("tool_family"), str):
            return stop("invalid_input")
        family = info["tool_family"]
        demo = payload.get("demo", False)
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='mct_comparisons'"
        ).fetchone():
            return stop("not_configured")
        found = db.execute(
            "SELECT id,body FROM mct_comparisons WHERE scope=? AND family=? AND demo=? AND active=1",
            (scope, family, demo),
        ).fetchone()
        if not found:
            return stop("not_configured")
        key, body = found
        if digest(body) != key:
            return stop("invalid_config")
        model = json.loads(body)
        if (
            model["version"] != VERSION
            or model["scope"] != scope
            or model["family"] != family
            or model["demo"] != demo
            or model["release"] != engine.release_sha256
            or model["base"] != result.get("model_sha256")
        ):
            return stop("invalid_config")
        if (
            info.get("unit") != model["unit"]
            or info.get("force_unit") != "N"
            or info.get("torque_unit") != "N*m"
        ):
            return stop("unit_mismatch")
        if (
            payload["tool_run_id"] in model["tools"]
            or payload["lot_id"] in model["lots"]
            or payload["cycle_id"] in model["cycles"]
        ):
            return stop("overlap")
        prev = previous.get("comparison", {})
        if payload["tool_step"] != 1 and prev.get("id") != key:
            return stop("new_tool_required")
        observed = parse_time(payload.get("observed_at"))
        if observed <= parse_time(prev.get("observed", model["end"])):
            return stop("time_order")
        if type(info.get("contact_time")) not in (int, float) or info["contact_time"] <= prev.get(
            "time", 0
        ):
            return stop("time_order")
        if any(isinstance(raw[k], bool) for k in RMS):
            return stop("invalid_input")
        next_state, out = advance(model, prev, [raw[k] for k in RMS], info["contact_time"])
        state["comparison"] = dict(next_state, id=key, observed=observed.isoformat())
        result["mct_shadow"] = dict(out, status="shadow", id=key)
    except (ValueError, TypeError, KeyError, ArithmeticError, IndexError):
        stop("invalid_input")
