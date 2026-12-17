"""Reproducible shadow experiments for Factory Lab. No release or tenant writes."""

import argparse
import hashlib
import io
import json
import tempfile
import zipfile
from pathlib import Path

import joblib
import numpy as np
import pandas as pd
from scipy.io import loadmat
from sklearn.linear_model import LogisticRegression
from threadpoolctl import threadpool_limits

from .adapters import standardize
from .mct import STIEHL_UM, VB_MM, nasa_table, stiehl_table
from .mct_benchmark import CHANNELS, load_engine
from .mct_transfer import (
    compare,
    cut,
    nasa_predict,
    nasa_replay,
    raw_nasa,
    relative,
    rotation_check,
    unique_source,
    verify_stiehl,
)
from .mct_trial import assess, dataset, fit, gate, probability
from .pilot import write_json
from .strict_evaluation import TrainTransform

GAINS = (0.9, 1.0, 1.1)
RECIPE = ["material", "depth", "feed"]


def read_external(folder):
    # Piecuch & Żabiński, 10.6084/m9.figshare.28589216. Published v1 files.
    files = [folder / "FeatureAndMetadata_Milling.csv", folder / "metadata.xlsx"]
    for f, checksum in zip(
        files, ["cbcad3f9631e0be6c4f71ff27749108c", "ef0845b6b2dbdefbadfa22506118202b"]
    ):
        if hashlib.md5(f.read_bytes(), usedforsecurity=False).hexdigest() != checksum:
            raise ValueError("Figshare source mismatch")
    df = pd.read_csv(files[0], sep=";", header=1)
    meta = pd.read_excel(files[1])
    for key, col in [
        ("FileName", "ExperimentIndex"),
        ("TollIndex", "ToolIndex"),
        ("CycleToFailure", "CycleToFailure"),
        ("SampleIndex", "SampleIndex"),
    ]:
        if not np.array_equal(df[key], meta[col]):
            raise ValueError("Misaligned metadata")
    if df.FileName.duplicated().any():
        raise ValueError("Overlapping cycles")
    return (
        df.drop_duplicates(["TollIndex", "NumberOfCycle"], keep=False)
        .sort_values(["TollIndex", "NumberOfCycle"])
        .reset_index(drop=True)
    )


def external_trial(df):
    # Preserve complete connected groups of tools and workpieces, including single-record failures.
    tools = df.TollIndex.to_numpy()
    val = np.isin(tools, [7, 101, 103])
    test = np.isin(tools, [102, 105])
    train = ~(val | test)
    masks = {"train": train, "validation": val, "test": test}
    for key in ("TollIndex", "SampleIndex"):
        groups = [set(df[key][m]) for m in masks.values()]
        if len(set.union(*groups)) != sum(map(len, groups)):
            raise ValueError("Group overlap")
    y = (df.CycleToFailure.to_numpy() <= 5).astype(int)
    columns = [c for c in df if " - Spindle " in c and c.endswith(" - std")]
    if len(columns) != 6:
        raise ValueError("Need three accelerometer and three spindle current channels")
    signals = df[columns].to_numpy(float)
    if not np.isfinite(signals).all():
        raise ValueError("Missing sensor")
    count = df.NumberOfCycle.to_numpy()
    x = np.column_stack([count, df.MillingToolType, np.log1p(signals), relative(signals, tools)])
    model = fit(x[train], y[train])
    pred = np.array([probability(model, v) for v in x])
    result = {
        "rows": len(y),
        "target": "CycleToFailure <= 5",
        "doi": "10.6084/m9.figshare.28589216",
        "tools": {k: sorted(map(int, set(tools[m]))) for k, m in masks.items()},
    }
    for key, p in [("cycle", count), ("sensor", pred)]:
        t = cut(y[val], p[val], 0.05)
        result[key] = {s: assess(y[m], p[m], t) for s, m in masks.items() if s != "train"}
    result["hold"] = gate(result["cycle"], result["sensor"], True)
    return result, {
        "model": model,
        "sensors": columns,
        "threshold": result["sensor"]["test"]["threshold"],
    }


def normal_limits(n, known):
    # Never infer a normal label from 'first N' or a future measurement.
    g = n.loc[known & (n.label == 0)].groupby(RECIPE).time.max()
    # Also require exposure to exceed the midpoint of a measured crossing for the same recipe.
    limits = {tuple(k): float(v) for k, v in g.items()}
    for _, rows in n[known].groupby("life"):
        worn = rows[rows.label == 1]
        if worn.empty:
            continue
        first = worn.iloc[0]
        normal = rows[(rows.label == 0) & (rows.time < first.time)]
        key = tuple(first[RECIPE])
        if len(normal) and key in limits:
            limits[key] = max(limits[key], float((first.time + normal.time.max()) / 2))
    return limits


def protected(n, base, threshold, model, limits):
    from .mct_transfer import rescue_margin

    old = rescue_margin(base, threshold, None, None)
    extra = nasa_replay(n, model, base, threshold)
    safe = np.array(
        [t > limits.get(k, np.inf) for k, t in zip(n[RECIPE].itertuples(index=False, name=None), n.time)]
    )
    return np.where(safe, extra, old)


def nasa_folds(n, frame):
    y = n.label.to_numpy()
    blocks = np.array([(int(k[1:]) - 1) // 4 for k in n.life])
    results = []
    for i in range(4):
        test = blocks == i
        val = blocks == (i - 1) % 4
        train = ~(val | test)
        x = TrainTransform().fit(frame.loc[train]).transform(frame)
        clf = LogisticRegression(max_iter=2000, random_state=42).fit(x[train], y[train])
        base = clf.predict_proba(x)[:, 1]
        t = cut(y[val], base[val], 0.05)
        _, _, model, prior = nasa_predict(n, train, val, base, t)
        limits = normal_limits(n, train | val)
        score = protected(n.drop(columns=["label", "vb"]), base, t, model, limits)
        results.append(
            {
                "test": str(i + 1),
                "before": assess(y[test], base[test], t),
                "prior": assess(y[test], prior[test], 0.0),
                "after": assess(y[test], score[test], 0.0),
            }
        )
    return results


def envelopes(file):
    # Short min/max summaries only. No raw arrays in the public export.
    with zipfile.ZipFile(file) as z:
        rows = loadmat(io.BytesIO(z.read("mill.mat")))["mill"].ravel()
    out = {}
    for r in rows:
        k = (int(r["case"].item()), int(r["run"].item()))
        if not np.isfinite(r["VB"].item()):
            continue
        wave = r["smcDC"].ravel().astype(float)
        if not np.isfinite(wave).all() or np.abs(wave).max() > 1e6:
            continue
        out[k] = [[round(float(g.min()), 3), round(float(g.max()), 3)] for g in np.array_split(wave, 48)]
    return out


def nasa_trial(engine, archive):
    tab, raw = nasa_table()
    d = dataset(engine, "mct_nasa", tab, raw)
    n = raw_nasa(archive)
    frame = tab.df[list(CHANNELS)].dropna().reset_index(drop=True)
    meta = raw.dropna(subset=list(CHANNELS)).reset_index(drop=True)
    if not d["match"] or not all(
        np.array_equal(a, b)
        for a, b in (
            (d["life"], n.life),
            (d["y"], n.label),
            (meta.cut_minutes, n.time),
            (meta.vb_mm, n.vb),
            (meta.feed, n.feed),
            (meta.depth_of_cut, n.depth),
            (meta.work_material.map({"주철": 1, "스테인리스강": 2}), n.material),
        )
    ):
        raise ValueError("NASA mismatch")
    tr, val, test = [d["split"][k] for k in ("train", "validation", "test")]
    base, t = d["base"], d["threshold"]
    _, _, model, prior = nasa_predict(n, tr, val, base, t)
    # Learn recipe limits on training tools only for validation. Finalize using validation for testing.
    limits = normal_limits(n, tr | val)
    blind = n.drop(columns=["label", "vb"])
    p = protected(blind, base, t, model, limits)
    p[val] = protected(blind, base, t, model, normal_limits(n, tr))[val]
    results = compare(d, p, 0.0, "recipe_guard")
    results["prior"] = assess(d["y"][test], prior[test], 0.0)
    results["rotations"] = nasa_folds(n, frame)
    rotation_check(results, results["rotations"])
    artifact = joblib.load(engine.release / engine.router.routes()["mct_nasa"]["model"])
    profiles = []
    waves = envelopes(archive)
    for i, r in n.iterrows():
        k = (int(r.life[1:]), r.run)
        part = next(stage for stage, m in d["split"].items() if m[i])
        profiles.append(
            {
                "tool": r.life,
                "stage": part,
                "run": int(r.run),
                "material": int(r.material),
                "depth": r.depth,
                "feed": r.feed,
                "time": r.time,
                "vb": r.vb,
                "wave": waves[k],
                "decisions": [],
            }
        )
    results["stress"] = []
    for gain in GAINS:
        # Uniform DC gain rescales RMS and percentile range, all other inputs fixed.
        f = frame.copy()
        f["smcDC"] *= gain
        ref = artifact["model"].predict_proba(standardize(f, artifact["preprocessing"]))[:, 1]
        adjusted = blind.copy()
        for col in ("smcDC", "smcDC_span"):
            adjusted[col] = np.log(np.maximum(np.exp(blind[col]) - 1e-8, 0) * gain + 1e-8)
        candidate = protected(adjusted, ref, t, model, limits)
        candidate[val] = protected(adjusted, ref, t, model, normal_limits(n, tr))[val]
        if gain == 1 and (not np.allclose(ref, base) or not np.array_equal(candidate > 0, p > 0)):
            raise ValueError("Replay mismatch")
        for row, b, a in zip(profiles, ref > t, candidate > 0):
            row["decisions"].append([int(b), int(a)])
        results["stress"].append(
            {
                "gain": gain,
                "before": assess(d["y"][test], ref[test], t),
                "after": assess(d["y"][test], candidate[test], 0.0),
            }
        )
    return (
        results,
        {
            "model": model,
            "limits": [[*k, v] for k, v in limits.items()],
            "base": d["base_sha"],
            "threshold": t,
        },
        profiles,
    )


def hybrid(x, elapsed, y, train, val):
    """Supervised torque and force evidence may add early checks, never delay a clock alarm."""
    if (train & val).any() or not np.isfinite(elapsed).all() or (elapsed <= 0).any():
        raise ValueError("Invalid clock split")
    if any(set(y[m]) != {0, 1} for m in [train, val]):
        raise ValueError("Past wear crossing required")
    initial = float(elapsed[train & (y == 0)].max())
    second = float(elapsed[val & (y == 0)].max())
    limit = max(initial, second)
    earliest = min(initial, second)
    data = np.column_stack([elapsed / initial, x])
    model = fit(data[train], y[train])
    evidence = data @ model["coef"] + model["intercept"]
    guard = cut(y[train | val], evidence[train | val], 0)
    # Evaluate the second tool before its labels enter the final settings.
    check = np.maximum(elapsed / initial - 1, evidence - cut(y[train], evidence[train], 0))
    # No early warning before the earliest historical final-normal point.
    score = np.maximum(elapsed / limit - 1, np.minimum(elapsed / earliest - 1, evidence - guard))
    return (
        score,
        {"initial": initial, "earliest": earliest, "limit": limit, "model": model, "guard": guard},
        check,
    )


def stiehl_trial(directory):
    _, raw = stiehl_table(directory / "stiehl_runs.csv")
    verify_stiehl(raw, directory / "filelist.csv")
    torque = raw.torque_spindle_rms.to_numpy()
    life = raw.tool_id.to_numpy()
    elapsed = raw.contact_min.to_numpy()
    y = raw.tool_ng.to_numpy(int)
    x = relative(
        raw[["torque_spindle_rms", "force_x_rms", "force_y_rms", "force_z_rms"]].to_numpy(), life
    )
    folds = []
    models = {}
    profiles = []
    for machine in sorted(raw.machine_id.unique()):
        ids = sorted(set(life[raw.machine_id == machine]))
        if len(ids) != 3:
            raise ValueError("Need three tool lives")
        for i, k in enumerate(ids):
            tr, val, test = (life == ids[j] for j in (i - 2, i - 1, i))
            score, params, check = hybrid(x, elapsed, y, tr, val)
            clock = elapsed / params["limit"]
            before = {
                "validation": assess(y[val], elapsed[val], params["initial"]),
                "test": assess(y[test], clock[test], 1),
            }
            after = {
                "validation": assess(y[val], check[val], 0),
                "test": assess(y[test], score[test], 0),
            }
            folds.append(
                {
                    "test": str(k),
                    "main": i == 2,
                    "before": before,
                    "after": after,
                    "hold": gate(before, after, True),
                }
            )
            if i == 2:
                models[str(machine)] = params
                profiles.append(
                    {
                        "machine": str(machine),
                        "tool": str(k),
                        "limit": params["limit"],
                        "rows": [
                            [
                                int(raw.run[j]),
                                float(elapsed[j]),
                                round(float(torque[j]), 4),
                                int(raw.wear_um[j]),
                                int(clock[j] > 1),
                                int(score[j] > 0),
                            ]
                            for j in np.flatnonzero(test)
                        ],
                    }
                )
    return folds, models, profiles


def study(directory, out, export=None):
    with tempfile.TemporaryDirectory() as tmp, threadpool_limits(limits=3):
        engine = load_engine(Path("state").resolve(), Path(tmp))
        file = unique_source(directory / "transfer/input", "NASA_Milling_Wear_mill.zip")
        df = read_external(directory / "extension")
        external, aux = external_trial(df)
        nasa, nmodel, history = nasa_trial(engine, file)
        folds, machines, traces = stiehl_trial(directory)
        report = {
            "release": engine.release_sha256,
            "installed": False,
            "nasa": nasa,
            "stiehl": folds,
            "external": external,
        }
        if json.loads(Path("state/pilot-active.json").read_text())["sha256"] != engine.release_sha256:
            raise ValueError("Release changed")
        write_json(out / "study.json", report)
        write_json(
            out / "study-models.json",
            {"offline_only": True, "nasa": nmodel, "stiehl": machines, "external": aux},
        )
        if export:
            from .mct_false_alarm import attach_shadow

            attach_shadow(directory, traces)
            public = {
                "version": 1,
                "gains": GAINS,
                "nasa": history,
                "machines": traces,
                "limits": [VB_MM, STIEHL_UM],
            }
            export.write_text(
                json.dumps(public, separators=(",", ":"), allow_nan=False), encoding="utf8"
            )
        print(
            "NASA",
            nasa["hold"],
            [(r["gain"], r["after"]["fn"], r["after"]["fp"]) for r in nasa["stress"]],
        )
        for f in folds:
            print(
                f["test"],
                [(f[k]["test"]["fn"], f[k]["test"]["fp"]) for k in ("before", "after")],
                f["hold"],
            )
        print("Figshare", external["hold"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    parser.add_argument("--out", type=Path, default=Path("reports/mct-trial"))
    parser.add_argument("--export", type=Path)
    args = parser.parse_args()
    study(args.directory, args.out, args.export)
