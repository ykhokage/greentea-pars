#!/usr/bin/env python3
"""Frozen designs and resumable raw measurements for the Green Tea revision."""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import random
import subprocess
import sys
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from pathlib import Path

from pars_live import HERE, IMAGE, preflight
from pars_matrix import GCS, GRID, REPS, SLO, observe_row

WINDOW_CELLS = (
    ("scalar", 1600, .25, 128), ("dense", 1600, .25, 48),
    ("linked", 3200, .25, 128), ("balanced", 4800, .50, 96),
    ("scalar", 4800, .25, 48), ("dense", 4800, 1., 128),
)
RATES = (3200, 4800)
SEEDS = {"window": 83780, "holdout": 83781, "calibration": 83782, "confirmation": 83783}


@dataclass(frozen=True)
class Trial:
    app: str
    profile: str
    rate: int
    gc: str
    cpu: float
    ram: int
    warmup: int
    seconds: int
    rep: int


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def design(stage, recommendations=None):
    rng = random.Random(SEEDS[stage])
    schedule = []
    for rep in ((1,) if stage == "calibration" else REPS):
        if stage == "window":
            block = [Trial("synthetic", profile, rate, gc, cpu, ram, warm, seconds, rep)
                     for profile, rate, cpu, ram in WINDOW_CELLS for gc in GCS
                     for warm, seconds in ((2, 5), (15, 60))]
        else:
            if stage == "calibration":
                targets = [(rate, gc, 1., 128) for rate in RATES for gc in GCS]
            elif stage == "holdout":
                targets = [(rate, gc, cpu, ram) for rate in RATES for gc in GCS for cpu, ram in GRID]
            else:
                targets = sorted({(int(r["rate"]), r["gc"], float(r["cpu"]), int(r["ram_mib"]))
                                  for r in recommendations if r["cpu"]})
            warm, seconds = (15, 60) if stage == "confirmation" else (2, 5)
            block = [Trial("sessions", "sessions", rate, gc, cpu, ram, warm, seconds, rep)
                     for rate, gc, cpu, ram in targets]
        rng.shuffle(block)
        schedule.extend(block)
    return schedule


def load_plan(stage, image_id, schedule):
    names = ("revision_trials.py", "run.py", "Dockerfile", "go.mod", "pars_adaptive.py")
    files = [HERE / name for name in names] + sorted((HERE / "cmd").rglob("*.go"))
    return dict(stage=stage, image_id=image_id, seed=SEEDS[stage], slo=vars(SLO), server_cpuset="0-2",
                load_cpuset="3-5", gomaxprocs=3, gogc=100, objects=512, retain=512,
                soft_limit_ratio=.8, admission_limit=0, observer_interval_ms=500,
                source_sha256={p.relative_to(HERE).as_posix(): sha(p) for p in files},
                planned=[asdict(t) for t in schedule])


def load_raw(folder):
    path = folder / "runs.jsonl"
    if not path.is_file():
        return None
    with path.open(encoding="utf-8-sig") as stream:
        entry, = [json.loads(line) for line in stream if line.strip()]
    return entry


def classify(out, plan, index, attempt, t):
    folder = out / f"trial-{index:03d}-{attempt}"
    outcome, reason = "invalid", "attempt interrupted before raw result"
    raw = load_raw(folder)
    row = raw["row"] if raw else {}
    if raw:
        found = tuple(row[name] for name in ("app", "profile", "rate", "gc", "cpu", "ram_mib"))
        if found != (t.app, t.profile, t.rate, t.gc, t.cpu, t.ram):
            raise ValueError(f"Trial identity mismatch in {folder}")
        env = json.loads((folder / "environment.json").read_text(encoding="utf-8"))
        if env["image_id"] != plan["image_id"] or row.get("docker_ps_after", "").strip():
            raise ValueError(f"Environment mismatch or competing containers in {folder}")
        try:
            outcome = observe_row({**row, "rep": t.rep}).outcome
            if outcome != "oom" and not (row.get("runtime_window_clock") == "linux_clock_monotonic"
                                         and row.get("runtime_window_covered")
                                         and row["snapshot_interval_s"] >= t.seconds):
                raise ValueError("uncovered measurement window on shared monotonic clock")
            reason = ""
        except ValueError as exc:
            outcome, reason = "invalid", str(exc)
    return dict(index=index, attempt=attempt, directory=folder.name, **asdict(t), outcome=outcome, reason=reason,
                p99_ms=row.get("p99_ms"), error_fraction=row.get("error_fraction"), goodput_rps=row.get("goodput_rps"),
                generator_cpu_pct=row.get("load_cpu_utilization_pct"), gc_cpu_s=row.get("gc_cpu_s"),
                snapshot_interval_s=row.get("snapshot_interval_s"), peak_bytes=row.get("peak_bytes"),
                raw_sha256=sha(folder / "runs.jsonl") if raw else None)


def launch(out, image_id, index, attempt, trial):
    destination = out / f"trial-{index:03d}-{attempt}"
    command = [sys.executable, str(HERE / "run.py"), "--out", str(destination.resolve()), "--image", image_id,
               "--skip-build", "--require-empty-docker", "--diagnostics", "--app", trial.app,
               "--profiles", trial.profile, "--gc", trial.gc, "--rate", str(trial.rate), "--cpus", str(trial.cpu),
               "--ram", str(trial.ram), "--warmup", str(trial.warmup), "--seconds", str(trial.seconds),
               "--gomaxprocs", "3", "--gogc", "100", "--workers", "0", "--repeats", "1",
               "--server-cpuset", "0-2", "--load-cpuset", "3-5"]
    print(f"[{out.name}] {index:03d}/{attempt}: {trial}", flush=True)
    subprocess.run(command, cwd=HERE, check=True, timeout=300)


def save_csv(path, rows):
    if not rows:
        return
    pending = path.with_suffix(".tmp")
    with pending.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)
    pending.replace(path)


def select_final(records):
    return list({r["index"]: r for r in records}.values())


def summarize(out, records):
    groups = defaultdict(list)
    keys = ("app", "profile", "rate", "gc", "cpu", "ram", "seconds", "warmup")
    for row in select_final(records):
        groups[tuple(row[k] for k in keys)].append(row)
    return [dict(zip(keys, key), repeats=len(rows), passes=counts["pass"], oom=counts["oom"],
                 slo_fail=counts["slo_fail"], invalid=counts["invalid"],
                 accepted=len(rows)==len(REPS) and counts["pass"]==len(REPS))
            for key, rows in sorted(groups.items()) for counts in [Counter(r["outcome"] for r in rows)]]


def run(stage, out, image=IMAGE, recommendations=None):
    schedule = design(stage, recommendations)
    image_id = preflight(image)
    out.mkdir(parents=True, exist_ok=True)
    definition = load_plan(stage, image_id, schedule)
    plan_path = out / "design.json"
    if plan_path.is_file():
        if json.loads(plan_path.read_text(encoding="utf-8")) != definition:
            raise ValueError(f"Cannot resume with altered sources, image or plan in {out}")
    else:
        plan_path.write_text(json.dumps(definition, indent=2) + "\n", encoding="utf-8")
    records = []
    for index, trial in enumerate(schedule, 1):
        for attempt in (1, 2):
            if not (out / f"trial-{index:03d}-{attempt}").exists():
                if (out / "STOP_AFTER_CURRENT_TRIAL").is_file():
                    raise SystemExit(66)
                launch(out, image_id, index, attempt, trial)
            record = classify(out, definition, index, attempt, trial)
            records.append(record)
            save_csv(out / "trials.csv", records)
            if record["outcome"] != "invalid":
                break
    cells = summarize(out, records)
    save_csv(out / "cells.csv", cells)
    complete = dict(planned=len(schedule), attempts=len(records), outcomes=Counter(r["outcome"] for r in select_final(records)))
    (out / "complete.json").write_text(json.dumps(complete, indent=2)+"\n", encoding="utf-8")
    print(json.dumps(complete), flush=True)
    return records


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=SEEDS)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--image", default=IMAGE)
    parser.add_argument("--recommendations", type=Path)
    args = parser.parse_args()
    if (args.stage == "confirmation") != bool(args.recommendations):
        parser.error("--recommendations is required only for confirmation")
    recommendations = None
    if args.recommendations:
        with args.recommendations.open(encoding="utf-8-sig", newline="") as stream:
            recommendations = list(csv.DictReader(stream))
    records = run(args.stage, args.out, args.image, recommendations)
    if args.stage == "calibration" and any(r["outcome"] not in {"pass", "slo_fail", "oom"}
                                           for r in select_final(records)):
        raise SystemExit("Calibration produced an invalid measurement")
