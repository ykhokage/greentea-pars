#!/usr/bin/env python3
"""PARS selector and replay of the Green Tea article's five-repeat protocol."""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import statistics as st
from collections import Counter
from dataclasses import dataclass
from itertools import product, permutations
from pathlib import Path

if __package__:
    from .pars_matrix import APPS, GCS, GRID, PROFILES, RATES, REPS, load_applications, load_references
else:
    from pars_matrix import APPS, GCS, GRID, PROFILES, RATES, REPS, load_applications, load_references

ROOT = Path(__file__).resolve().parent
TRAIN = ROOT / "data/reference"
APPLICATIONS = ROOT / "data/applications"
OUT = ROOT / "results/replay"
FEATURES = tuple(range(5))  # Allocation/request, live heap, scan heap, CPU, peak memory.
CANDIDATE_PARAMS = tuple(product((0., .0625, .125, .25, .5), (0., .5, 1.)))
METHODS = ("static", "cost", "pars", "ideal")


def cost(point):
    cpu, ram = point
    return .5 * (cpu / 1.0 + ram / 128)


@dataclass(frozen=True)
class Evidence:
    counts: Counter
    profile: tuple | None

    @property
    def feasible(self):
        return self.counts["pass"] == len(REPS)


def prepare(matrix, gc, rate, exclude=None):
    """Build reference cells only from synthetic profiles at this GC and rate."""
    references = []
    for name in PROFILES:
        if name == exclude:
            continue
        cells = {}
        for point, runs in matrix[name, gc, rate].items():
            vectors = [r.features for r in runs if r.features is not None]
            profile = tuple(map(st.median, zip(*vectors))) if vectors else None
            cells[point] = Evidence(Counter(r.outcome for r in runs), profile)
        references.append(cells)
    return references


def best_observed(cells):
    feasible = (p for p, runs in cells.items() if all(r.outcome == "pass" for r in runs))
    return min(feasible, key=lambda p: (cost(p), p), default=None)


def static_order(refs):
    votes = Counter()
    for ref in refs:
        feasible = [p for p, cell in ref.items() if cell.feasible]
        if feasible:
            votes[min(feasible, key=lambda p: (cost(p), p))] += 1
    return sorted(GRID, key=lambda p: (-votes[p], cost(p), p))


def rank_point(refs, log_weights, remaining, beta):
    maximum = max(log_weights)
    weights = [math.exp(value - maximum) for value in log_weights]
    total = sum(weights)

    def ranking(p):
        feasibility = sum(w * (1 + ref[p].feasible) / 3 for w, ref in zip(weights, refs)) / total
        return cost(p) + beta * (1 - feasibility), cost(p), p

    return min(remaining, key=ranking)


def apply_profile(log_weights, ref_cells, vector, width, features):
    profiles = [cell.profile for cell in ref_cells if cell.profile is not None]
    if not profiles:
        return False
    scales = {}
    for j in features:
        values = [math.log(p[j]) for p in profiles]
        scales[j] = max(math.log(2), max(values) - min(values))
    for i, cell in enumerate(ref_cells):
        if cell.profile is None:
            continue
        distance = st.mean((math.log(vector[j] / cell.profile[j]) / scales[j]) ** 2 for j in features)
        log_weights[i] -= min(20., distance / (2 * width ** 2))
    return True


def search(refs, observe, beta=.5, width=0., *, order=None, repeats=REPS,
           feedback=True, features=FEATURES, candidates=GRID, skip_invalid=False):
    """Use one measurement per callback observe((cpu, ram_mib), rep) -> Observation.

    The same controller drives historical replay and fresh load measurements.
    A fixed order bypasses the PARS ranking for comparison strategies.
    """
    if not refs or any(not math.isfinite(v) or v < 0 for v in (beta, width)):
        raise ValueError("positive reference count and finite nonnegative policy parameters required")
    if tuple(sorted(repeats)) != REPS:
        raise ValueError("expected a permutation of repeat IDs 1 to 5")
    if not set(candidates) <= set(GRID):
        raise ValueError("invalid candidate grid")
    if order is not None and (len(order) != len(set(order)) or not set(order) <= set(candidates)):
        raise ValueError("invalid candidate order")
    pending = set(candidates if order is None else order)
    log_weights = [0.] * len(refs)
    used_profile = False
    trace = []
    while pending:
        point = (rank_point(refs, log_weights, pending, beta) if order is None
                 else next(p for p in order if p in pending))
        pending.remove(point)
        cells = [r[point] for r in refs]
        for rep in repeats:
            run = observe(point, rep)
            if skip_invalid and run.rep == rep and run.outcome == "invalid":
                trace.append(dict(step=len(trace)+1, cpu=point[0], ram_mib=point[1],
                                  rep=rep, outcome="invalid", profile_used=False))
                break
            if run.rep != rep or run.outcome not in {"pass", "slo_fail", "oom"}:
                raise ValueError(f"unusable observation for {point}, repeat {rep}: {run}")
            used_now = False
            if feedback:
                for i, cell in enumerate(cells):
                    log_weights[i] += math.log((cell.counts[run.outcome] + 1) / (len(REPS) + 3))
                if not used_profile and width and features and run.features is not None:
                    used_now = apply_profile(log_weights, cells, run.features, width, features)
                    used_profile = used_profile or used_now
            trace.append(dict(step=len(trace)+1, cpu=point[0], ram_mib=point[1],
                              rep=rep, outcome=run.outcome, profile_used=used_now))
            if run.outcome != "pass":
                break
        else:
            return point, trace
    return None, trace


def replay_one(cells, refs, params, **options):
    return search(refs, lambda point, rep: cells[point][rep-1], *params, **options)


def calibration(matrix):
    folds = []
    for (profile, gc, rate), cells in matrix.items():
        folds.append((cells, best_observed(cells), prepare(matrix, gc, rate, exclude=profile)))
    rows = []
    for beta, width in CANDIDATE_PARAMS:
        losses, regrets = [], []
        runs = optimal = 0
        for cells, oracle, refs in folds:
            p, trace = replay_one(cells, refs, (beta, width))
            runs += len(trace)
            regret = cost(p) - cost(oracle) if p is not None else None
            if regret is not None:
                regrets.append(regret)
                optimal += regret == 0
            losses.append((1 if regret is None else regret) + .01 * len(trace))
        rows.append(dict(beta=beta, width=width, objective=st.mean(losses),
                         mean_regret=st.mean(regrets) if regrets else None, tests=runs, optimal=optimal))
    best = min(rows, key=lambda r: (r["objective"], r["mean_regret"] if r["mean_regret"] is not None else math.inf,
                                     r["tests"], r["beta"], r["width"]))
    return (best["beta"], best["width"]), rows


def export_csv(path, rows):
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)


def summarize(rows, group, method):
    scoped = [r for r in rows if r["strategy"] == method and (group == "all" or r["gc"] == group)]
    found = [r for r in scoped if r["selected_cpu"] is not None]
    return dict(group=group, strategy=method, scenarios=len(scoped), feasible=len(found),
                optimal=sum(r["optimal"] for r in found), tests=sum(r["tests"] for r in scoped),
                mean_regret=st.mean(r["regret"] for r in found) if found else None,
                mean_cost=st.mean(r["selected_cost"] for r in found) if found else None,
                sum_cpu=sum(r["selected_cpu"] for r in found),
                sum_ram_mib=sum(r["selected_ram_mib"] for r in found))


def input_details(root, file_names, matrix):
    shapes = Counter(run.outcome for cells in matrix.values()
                     for runs in cells.values() for run in runs)
    return {
        "root": str(root.resolve()),
        "observations": sum(shapes.values()),
        "outcomes": dict(shapes),
        "feasible_cells": sum(all(run.outcome == "pass" for run in runs)
                              for cells in matrix.values() for runs in cells.values()),
        "sha256": {name: hashlib.sha256((root / name).read_bytes()).hexdigest() for name in file_names},
    }


def evaluate(train_root, app_root, output, sensitivity=False):
    matrix = load_references(train_root)
    params, folds = calibration(matrix)
    refs_by_group = {(g, rate): prepare(matrix, g, rate) for g, rate in product(GCS, RATES)}
    apps = load_applications(app_root)
    rows, traces, variants = [], [], []
    for (app, gc, rate), cells in sorted(apps.items()):
        refs = refs_by_group[gc, rate]
        key = dict(app=app, gc=gc, rate=rate)
        fixed = {"static": static_order(refs), "cost": sorted(GRID, key=lambda p: (cost(p), p))}
        # Run the three deployable strategies before consulting the full application grid.
        results = {m: replay_one(cells, refs, params, order=fixed.get(m), feedback=(m == "pars"))
                   for m in ("static", "cost", "pars")}
        oracle = best_observed(cells)
        results["ideal"] = replay_one(cells, refs, params, order=[oracle] if oracle else [], feedback=False)
        for method, (point, trace) in results.items():
            regret = cost(point)-cost(oracle) if point is not None else None
            rows.append(dict(**key, strategy=method, tests=len(trace),
                             selected_cpu=point[0] if point else None, selected_ram_mib=point[1] if point else None,
                             selected_cost=cost(point) if point else None, optimal=regret == 0,
                             oracle_cpu=oracle[0] if oracle else None, oracle_ram_mib=oracle[1] if oracle else None,
                             regret=regret))
            traces.extend(dict(**key, strategy=method, **t) for t in trace)

        for name, fs, feedback in (("profile_on", FEATURES, True), ("without_scan", (0,1,3,4), True),
                                   ("without_memory", (3,4), True), ("without_profile", (), True),
                                   ("without_feedback", (), False)):
            p, trace = replay_one(cells, refs, (params[0], .5), features=fs, feedback=feedback)
            variants.append(dict(**key, variant=name, tests=len(trace), optimal=p is not None and cost(p)==cost(oracle),
                                 profile_used=any(t["profile_used"] for t in trace),
                                 regret=cost(p)-cost(oracle) if p is not None else None))
    output.mkdir(parents=True, exist_ok=True)
    export_csv(output / "scenarios.csv", rows)
    export_csv(output / "trace.csv", traces)
    export_csv(output / "calibration.csv", folds)
    export_csv(output / "ablations.csv", variants)
    integrity = {
        "protocol": "retrospective replay",
        "beta": params[0],
        "profile_width": params[1],
        "repeat_order": REPS,
        "references": input_details(train_root, [f"synthetic_r{r}/runs.jsonl" for r in RATES], matrix),
        "applications": input_details(app_root, [f"{a}_r{r}/runs.jsonl" for a, r in product(APPS, RATES)], apps),
    }
    (output / "integrity.json").write_text(json.dumps(integrity, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    summary = [summarize(rows, group, method) for group, method in product(("all", "green", "old"), METHODS)]
    export_csv(output / "summary.csv", summary)
    if sensitivity:
        check = []
        for perm in permutations(REPS):
            for method in ("pars", "cost"):
                runs = optimal = 0
                for (app, gc, rate), cells in apps.items():
                    order = sorted(GRID, key=lambda p: (cost(p), p)) if method=="cost" else None
                    p, trace = replay_one(cells, refs_by_group[gc, rate], params, repeats=perm, order=order)
                    runs += len(trace)
                    optimal += p is not None and cost(p)==cost(best_observed(cells))
                check.append(dict(order="".join(map(str, perm)), strategy=method, tests=runs, optimal=optimal))
        export_csv(output / "sensitivity.csv", check)

    names = dict(static="Статический метод", cost="Поиск по стоимости", pars="PARS", ideal="Идеальный ориентир")
    report = ["# Результаты последовательного поиска PARS", "",
              f"Калибровка по 30 синтетическим сценариям выбрала β = {params[0]:g}, h = {params[1]:g}. "
              "Каждый синтетический профиль по очереди исключался целиком. "
              "810 сохранённых измерений трёх прикладных сервисов использованы для ретроспективного сравнения. "
              "Одна проверка соответствует одному запрошенному повтору.", ""]
    for group, heading in (("all", "Все 18 сценариев"), ("green", "Девять сценариев Green Tea")):
        report.extend(["## " + heading, "", "| Стратегия | Испытания | Допустимые | Оптимумы | Средний regret | Средняя стоимость | Σ CPU | Σ RAM, МиБ |",
                       "|---|---:|---:|---:|---:|---:|---:|---:|"])
        for r in summary:
            if r["group"] == group:
                def fmt(value):
                    return "—" if value is None else f"{value:.4f}".replace(".", ",")
                report.append(f"| {names[r['strategy']]} | {r['tests']} | {r['feasible']}/{r['scenarios']} | "
                              f"{r['optimal']}/{r['scenarios']} | {fmt(r['mean_regret'])} | {fmt(r['mean_cost'])} | "
                              f"{r['sum_cpu']:g} | {r['sum_ram_mib']} |")
        report.append("")
    report.append("Полный перебор задаёт минимум условной стоимости на сетке. Равные по стоимости допустимые точки считаются одинаково оптимальными. "
                  "Идеальный ориентир знает минимум заранее и оплачивает пять подтверждений. Порядок повторов основного расчёта — от 1 до 5.")
    report.extend(["", "Выбранные конфигурации записаны в scenarios.csv, каждый запрошенный повтор — в trace.csv, "
                   "перебор настроек на эталонах — в calibration.csv, сравнение профильных вариантов — в ablations.csv. "
                   "Контрольные суммы исходных JSONL и число измерений записаны в integrity.json."])
    (output / "REPORT.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(json.dumps({"beta": params[0], "width": params[1], "results": summary[:8]}, indent=2))
    return summary


def add_replay_options(parser):
    parser.add_argument("--train", type=Path, default=TRAIN)
    parser.add_argument("--validation", type=Path, default=APPLICATIONS)
    parser.add_argument("--out", type=Path, default=OUT)
    parser.add_argument("--sensitivity", action="store_true", help="evaluate all 120 repeat orders")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    cli = parser.add_subparsers(dest="command", required=True)
    add_replay_options(cli.add_parser("replay"))
    args = parser.parse_args()
    evaluate(args.train, args.validation, args.out, args.sensitivity)
