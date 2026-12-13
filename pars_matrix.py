"""Read and validate the raw five-repeat PARS grid used in the article."""
from __future__ import annotations

import json
import math
from collections import defaultdict
from dataclasses import dataclass
from itertools import product
from pathlib import Path
from types import SimpleNamespace

if __package__:
    from .analyze_boundary import classify, num
else:
    from analyze_boundary import classify, num


PROFILES = ("scalar", "sparse", "balanced", "linked", "dense")
APPS = ("catalog", "kv", "orders")
RATES = (1600, 3200, 4800)
GCS = ("old", "green")
GRID = tuple(product((0.25, 0.5, 1.0), (48, 96, 128)))
REPS = (1, 2, 3, 4, 5)
SLO = SimpleNamespace(p99=100, errors=.001, goodput_ratio=.98, generator_cpu_limit=70)
Features = tuple[float, float, float, float, float]


@dataclass(frozen=True)
class Observation:
    rep: int
    outcome: str
    features: Features | None = None


Matrix = dict[tuple[str, str, int], dict[tuple[float, int], tuple[Observation, ...]]]


def _features(row: dict) -> Features | None:
    keys = ("alloc_bytes", "successful", "live_bytes", "scan_bytes",
            "cpu_usage_usec", "snapshot_interval_s", "peak_bytes")
    if any(not num(row.get(k)) or row[k] <= 0 for k in keys):
        return None
    return (row["alloc_bytes"] / row["successful"], row["live_bytes"], row["scan_bytes"],
            row["cpu_usage_usec"] / 1e6 / row["snapshot_interval_s"], row["peak_bytes"])


def observe_row(row: dict) -> Observation:
    """Classify a single raw run.py result. Invalid measurements raise ValueError."""
    if type(row.get("rep")) is not int or row["rep"] not in REPS:
        raise ValueError("invalid repeat index")
    if row.get("oom_killed") is not None and type(row["oom_killed"]) is not bool:
        raise ValueError("invalid oom_killed flag")
    outcome = classify(row, SLO)
    if outcome == "oom":
        return Observation(row["rep"], outcome)
    if outcome not in ("pass", "slo_fail", "slo_fail_with_drops"):
        raise ValueError(f"unusable observation ({outcome})")
    if row.get("runtime_metrics_complete") is not True:
        raise ValueError("incomplete runtime metrics")
    for k in ("offered", "successful", "failed", "dropped", "successful_in_window"):
        if type(row.get(k)) is not int or row[k] < 0:
            raise ValueError(f"invalid request count: {k}")
    if row["successful_in_window"] > row["successful"]:
        raise ValueError("in-window successes exceed all successes")
    if not num(row.get("load_window_s")) or row["load_window_s"] <= 0:
        raise ValueError("invalid measurement window")
    if not math.isclose(row["goodput_rps"], row["successful_in_window"] / row["load_window_s"]):
        raise ValueError("inconsistent goodput")
    if not math.isclose(row["error_fraction"], (row["failed"] + row["dropped"]) / row["offered"]):
        raise ValueError("inconsistent error fraction")
    if row["load_cpu_utilization_pct"] < 0 or (row["successful"] and row["p99_ms"] < 0):
        raise ValueError("negative utilization or latency")
    return Observation(row["rep"], "pass" if outcome == "pass" else "slo_fail", _features(row))


def _batch(path: Path, app: str, profiles: tuple[str, ...], rate: int) -> Matrix:
    grouped = defaultdict(dict)
    with path.open(encoding="utf-8-sig") as source:
        for line_num, line in enumerate(source, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)["row"]
                profile, gc = row["profile"], row["gc"]
                if row["app"] != app or profile not in profiles or gc not in GCS or row["rate"] != rate:
                    raise ValueError("row does not belong to this scenario")
                cell = row["cpu"], row["ram_mib"]
                rep = row["rep"]
                if not num(cell[0]) or cell not in GRID or type(rep) is not int or rep not in REPS:
                    raise ValueError(f"unexpected grid point or repetition: {cell}, {rep}")
                repeats = grouped[profile, gc, cell]
                if rep in repeats:
                    raise ValueError(f"duplicate repeat: {profile}, {gc}, {cell}, {rep}")
                repeats[rep] = observe_row(row)
            except (TypeError, KeyError, ValueError) as error:
                raise ValueError(f"{path}:{line_num}: {error}") from error
    matrix = {}
    for profile, gc in product(profiles, GCS):
        scenario = matrix[profile, gc, rate] = {}
        for cell in GRID:
            repeats = grouped.get((profile, gc, cell), {})
            if len(repeats) != len(REPS):
                raise ValueError(f"{path}: {profile}, {gc}, {cell} missing repeats {sorted(set(REPS) - repeats.keys())}")
            scenario[cell] = tuple(repeats[i] for i in REPS)
    return matrix


def load_references(root: Path) -> Matrix:
    """Read the three synthetic reference batches."""
    matrix = {}
    for rate in RATES:
        matrix.update(_batch(Path(root) / f"synthetic_r{rate}" / "runs.jsonl", "synthetic", PROFILES, rate))
    return matrix


def load_applications(root: Path) -> Matrix:
    """Read the nine application batches."""
    matrix = {}
    for app, rate in product(APPS, RATES):
        matrix.update(_batch(Path(root) / f"{app}_r{rate}" / "runs.jsonl", app, (app,), rate))
    return matrix
