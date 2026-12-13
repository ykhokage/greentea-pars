#!/usr/bin/env python3
"""Reproducible audit, dispersion estimates and fixed-policy replay for the revision."""
from __future__ import annotations

import argparse
import csv
import json
import math
import shutil
import statistics as st
from collections import Counter, defaultdict
from pathlib import Path
from zipfile import ZipFile

from analyze_boundary import classify, num
from pars_adaptive import best_observed, calibration, cost, prepare, replay_one, static_order
from pars_matrix import GCS, GRID, REPS, SLO, Observation, load_applications, load_references, observe_row
from revision_trials import HERE, WINDOW_CELLS, load_raw, save_csv, sha

REFERENCE = HERE / "data/reference"
APPLICATIONS = HERE / "data/applications"
PARAMS = (.5, 0.)
BO = dict(length_scale=.50, noise_variance=.05, prior_mean=.50, feasibility_threshold=.50,
          acquisition="P(latent feasibility >= 0.5) * (max_grid_cost - candidate_cost)",
          input="separately normalized log CPU and log RAM", point_observation="5/5 = 1; valid first failure = 0")
METHODS = ("static", "cost", "pars", "bayes", "ideal")


def json_out(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def csv_in(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


def raw_rows(folder):
    with (folder / "runs.jsonl").open(encoding="utf-8-sig") as stream:
        return [json.loads(line)["row"] for line in stream if line.strip()]


def key(row):
    return tuple(row[k] for k in ("profile", "gc", "rate", "cpu", "ram_mib", "rep"))


def provenance(output, apps, refs, data, archive_path):
    with ZipFile(archive_path) as source:
        expected = json.loads(source.read("01_replay_PARS/integrity.json"))
    sources, missing = [], []
    for section, root in (("references", refs), ("applications", apps)):
        for label, digest in expected[section]["sha256"].items():
            path = root / label
            if sha(path) != digest:
                raise ValueError(f"SHA-256 mismatch: {path}")
            sources.append((section, path.parent, 450 if section == "references" else 90, digest))
    sources.extend((section, data / label, expected_n, None) for section, label, expected_n in (
        ("pilot", "pilot2", 80), ("boundary", "boundary3200_openloop_r5_clean", 80),
        ("boundary", "independent_boundary3200_clean_r5", 40),
        *(("build_control", f"v02_profiles_fixed_controls/r{r}", 20) for r in (1600, 3200, 4800)),
        *(("build_baseline", f"v02_full/synthetic_r{r}", 450) for r in (1600, 3200, 4800)),
    ))
    files = []
    for kind, path, expected_n, external_hash in sources:
        rows = raw_rows(path)
        indexes = [key(row) for row in rows]
        cells = defaultdict(set)
        for *cell, rep in indexes:
            cells[tuple(cell)].add(rep)
        if len(rows) != expected_n or len(set(indexes)) != expected_n or any(v != set(REPS) for v in cells.values()):
            raise ValueError(f"Count/repetition mismatch: {path}")
        hashes = {}
        for name in ("runs.jsonl", "runs.csv", "environment.json"):
            if (path / name).is_file():
                hashes[name] = sha(path / name)
            else:
                missing.append(str(path / name))
        env = json.loads((path / "environment.json").read_text(encoding="utf-8-sig"))
        files.append(dict(kind=kind, path=str(path), rows=len(rows), sha256=hashes,
                          archive_verified=bool(external_hash), embedded_server_logs=sum("server_log" in r for r in rows),
                          image_id=env.get("image_id"), settings=env["arguments"]))
    result = dict(archive=archive_path.name, archive_sha256=sha(archive_path), sources=files, missing_files=missing,
                  criteria="Exact expected repetitions and no duplicate profile/GC/rate/CPU/RAM/repetition keys")
    json_out(output / "data_manifest.json", result)
    return result


def quantile(values, q):
    ordered = sorted(values)
    if not ordered:
        return None
    index = (len(ordered) - 1) * q
    lo, hi = math.floor(index), math.ceil(index)
    return ordered[lo] + (ordered[hi]-ordered[lo]) * (index-lo)


def stats(values):
    q1, med, q3 = (quantile(values, q) for q in (.25, .50, .75))
    return dict(n=len(values), q1=q1, median=med, q3=q3, iqr=q3-q1 if values else None)


def diagnostic_status(row, legacy=False):
    if row.get("oom_killed") or row["status"] == "oom":
        return "oom"
    if row["status"] != "ok" or row.get("docker_ps_after", "").strip():
        return "invalid"
    if legacy:
        if row.get("offered", 0) <= 0 or row["offered"] != sum(row[k] for k in ("successful", "failed", "dropped")):
            return "invalid"
        return "historical_raw_metrics"
    return classify(row, SLO)


def normalized(row, status):
    if status in {"oom", "invalid", "generator_uncertain"}:
        return None, status
    if row.get("runtime_window_clock") != "linux_clock_monotonic" or not row.get("runtime_window_covered"):
        return None, "no_verified_shared_monotonic_window"
    interval = row.get("snapshot_interval_s")
    if not num(interval) or interval < row["load_window_s"] or not num(row.get("gc_cpu_s")):
        return None, "invalid_interval_or_missing_gc"
    return row["gc_cpu_s"] / interval, ""


def dispersion(dataset, rows, scope, group_keys, legacy=False):
    groups, normal = defaultdict(list), []
    for r in rows:
        status = diagnostic_status(r, legacy)
        value, reason = normalized(r, status)
        details = dict(zip(("profile", "gc", "rate", "cpu", "ram_mib", "rep"), key(r)))
        groups[tuple(r[k] for k in group_keys)].append((r, status, value))
        normal.append(dict(dataset=dataset, **details, status=status, gc_cpu_s=r.get("gc_cpu_s"),
                           snapshot_interval_s=r.get("snapshot_interval_s"), normalized_gc_cpu=value, excluded_reason=reason))
    result = []
    for group, items in sorted(groups.items()):
        identifiers = dict.fromkeys(("profile", "gc", "rate", "cpu", "ram_mib"))
        identifiers.update(zip(group_keys, group))
        rejected = {"oom", "invalid", "generator_uncertain"}
        counts = Counter(status for _, status, _ in items)
        valid = [(r, norm) for r, status, norm in items if status not in rejected]
        for metric, units in (("gc_cpu_s", "CPU s"), ("p99_ms", "ms"), ("normalized_gc_cpu", "CPU s/s")):
            values = [v for r, norm in valid if num(v := norm if metric == "normalized_gc_cpu" else r.get(metric))]
            result.append(dict(dataset=dataset, scope=scope, **identifiers, metric=metric, units=units,
                               total=len(items), oom=counts["oom"], technical_invalid=counts["invalid"]+counts["generator_uncertain"],
                               missing_among_valid=len(valid)-len(values), **stats(values)))
    return result, normal


def historical_stats(output, data):
    pilot = raw_rows(data / "pilot2")
    raw_boundary = raw_rows(data / "boundary3200_openloop_r5_clean") + raw_rows(data / "independent_boundary3200_clean_r5")
    boundary = [r for r in raw_boundary if (r["cpu"], r["ram_mib"]) == (.25, 128)]
    group = ("profile", "gc", "rate", "cpu", "ram_mib")
    pooled, pn = dispersion("pilot2", pilot, "pooled_resource_cells", group[:3], legacy=True)
    per_cell, _ = dispersion("pilot2", pilot, "resource_cell", group, legacy=True)
    estimates, bn = dispersion("boundary3200", boundary, "table_resource_cell", group)
    _, all_bn = dispersion("boundary3200", raw_boundary, "all_resource_cells", group)
    save_csv(output / "pilot_iqr.csv", pooled + per_cell)
    save_csv(output / "boundary_iqr.csv", estimates)
    save_csv(output / "gc_normalized.csv", pn + all_bn)
    save_csv(output / "metric_exclusions.csv", [r for r in pn + bn if r["excluded_reason"]])


def point_vector(point):
    return math.log(point[0] / .25) / math.log(4), math.log(point[1] / 48) / math.log(128 / 48)


def kernel(a, b):
    return math.exp(-sum((u-v)**2 for u, v in zip(a, b)) / (2 * BO["length_scale"]**2))


def forward(lower, values):
    result = []
    for row, value in zip(lower, values):
        result.append((value - sum(a*b for a, b in zip(row, result))) / row[len(result)])
    return result


def posterior(observed, pending):
    points = [point_vector(point) for point in observed]
    lower = []
    for i, vector in enumerate(points):
        row = []
        for j in range(i):
            row.append((kernel(vector, points[j]) - sum(a*b for a, b in zip(row, lower[j]))) / lower[j][j])
        row.append(math.sqrt(1 + BO["noise_variance"] - sum(v*v for v in row)))
        lower.append(row)
    mean = BO["prior_mean"]
    u = forward(lower, [v-mean for v in observed.values()])
    for point in pending:
        v = forward(lower, [kernel(point_vector(point), x) for x in points])
        probability = st.NormalDist(mean + sum(a*b for a, b in zip(u, v)),
                                    math.sqrt(max(1e-12, 1-sum(x*x for x in v))))
        yield point, 1-probability.cdf(BO["feasibility_threshold"])


def confirm_sequence(observe, choose, checked=None):
    remaining = set(GRID)
    trace = []
    while remaining:
        point = choose(remaining)
        remaining.remove(point)
        for rep in REPS:
            run = observe(point, rep)
            trace.append(dict(step=len(trace)+1, cpu=point[0], ram_mib=point[1], rep=rep, outcome=run.outcome))
            if run.outcome != "pass":
                if checked is not None and run.outcome in {"slo_fail", "oom"}:
                    checked[point] = 0.
                break
        else:
            return point, trace
    return None, trace


def bayes(observe):
    observed = {}
    maximum = max(map(cost, GRID))

    def choose(remaining):
        return min(posterior(observed, remaining),
                   key=lambda r: (-(maximum-cost(r[0]))*r[1], cost(r[0]), r[0]))[0]

    return confirm_sequence(observe, choose, observed)


def compare(matrix, refs_matrix, output, label, leave_out=False):
    rows, traces = [], []
    for (app, gc, rate), cells in sorted(matrix.items()):
        refs = prepare(refs_matrix, gc, rate, exclude=app if leave_out else None)

        def observe(point, rep):
            return cells[point][rep-1]

        static = static_order(refs)
        results = dict(static=confirm_sequence(observe, lambda left: next(p for p in static if p in left)),
                       cost=confirm_sequence(observe, lambda left: min(left, key=lambda p: (cost(p), p))),
                       pars=replay_one(cells, refs, PARAMS, skip_invalid=True), bayes=bayes(observe))
        oracle = best_observed(cells)
        results["ideal"] = (oracle, [])
        for method, (point, trace) in results.items():
            regret = cost(point)-cost(oracle) if point is not None else None
            rows.append(dict(app=app, gc=gc, rate=rate, method=method, tests=len(trace) if method!="ideal" else None,
                             cpu=point[0] if point else None, ram_mib=point[1] if point else None,
                             selected_cost=cost(point) if point else None, optimal=regret==0, regret=regret,
                             oracle_cpu=oracle[0] if oracle else None, oracle_ram_mib=oracle[1] if oracle else None,
                             invalid_observations=sum(r.outcome=="invalid" for rs in cells.values() for r in rs)))
            traces.extend(dict(app=app,gc=gc,rate=rate,method=method,**{k:t[k] for k in ("step","cpu","ram_mib","rep","outcome")}) for t in trace)
    # The analytical minimum is reported in oracle_* and never scheduled as a recommendation.
    save_csv(output / f"{label}_scenarios.csv", [{**r, "cpu":None, "ram_mib":None} if r["method"]=="ideal" else r for r in rows])
    save_csv(output / f"{label}_trace.csv", traces)
    aggregates = []
    for group in ("all", *GCS):
        for method in METHODS:
            scoped = [r for r in rows if r["method"]==method and (group=="all" or r["gc"]==group)]
            found = [r for r in scoped if r["cpu"] is not None]
            trials = sum(r["tests"] for r in scoped) if method!="ideal" else None
            reference = (1350 if group=="all" else 675) if method in {"static", "pars"} else 0
            subset = 225 * len({(r["gc"],r["rate"]) for r in scoped}) if reference else 0
            aggregates.append(dict(group=group, method=method, scenarios=len(scoped), feasible=len(found),
                                   optimal=sum(r["optimal"] for r in found), tests=trials, reference_trials=reference,
                                   reference_rows_for_evaluated_settings=subset,
                                   tests_with_references=trials+reference if trials is not None else None,
                                   mean_cost=st.mean(r["selected_cost"] for r in found) if found else None,
                                   mean_regret=st.mean(r["regret"] for r in found) if found else None))
    save_csv(output / f"{label}_summary.csv", aggregates)
    return rows, aggregates


def build_audit(output, references, apps, data):
    original, control, metadata = {}, {}, []
    for rate in (1600, 3200, 4800):
        updated = data / f"v02_profiles_fixed_controls/r{rate}"
        previous = data / f"v02_full/synthetic_r{rate}"
        new = {key(r): r for r in raw_rows(updated)}
        old = {key(r): r for r in raw_rows(previous) if key(r) in new}
        if set(new) != set(old) or len(new) != 20:
            raise ValueError(f"Incomplete paired build controls at {rate} requests/s")
        original.update(old)
        control.update(new)
        for label, path in (("original", previous), ("fixed", updated)):
            e = json.loads((path / "environment.json").read_text(encoding="utf-8-sig"))
            metadata.append(dict(build=label, rate=rate, image_id=e.get("image_id"),
                                 provenance=path.as_posix(), environment_sha256=sha(path / "environment.json")))
    save_csv(output / "build_metadata.csv", metadata)
    paired, cells = [], defaultdict(list)
    metrics = {"alloc_bytes_per_success": lambda r: r["alloc_bytes"]/r["successful"] if r.get("successful") and num(r.get("alloc_bytes")) else None,
               "live_bytes": lambda r: r.get("live_bytes"),
               "scan_live_ratio": lambda r: r["scan_bytes"]/r["live_bytes"] if r.get("live_bytes") and num(r.get("scan_bytes")) else None}
    updated_references = {k: dict(v) for k, v in references.items()}
    for pair in sorted(control):
        profile, gc, rate, cpu, ram, rep = pair
        a, b = original[pair], control[pair]
        old, new = observe_row(a), observe_row(b)
        point = cpu, ram
        cells[pair[:-1]].append((rep, old, new))
        row = dict(profile=profile, gc=gc, rate=rate, cpu=cpu, ram_mib=ram, rep=rep,
                   original_outcome=old.outcome, control_outcome=new.outcome,
                   original_p99_ms=a.get("p99_ms"), control_p99_ms=b.get("p99_ms"),
                   original_goodput_rps=a.get("goodput_rps"), control_goodput_rps=b.get("goodput_rps"),
                   original_error_fraction=a.get("error_fraction"), control_error_fraction=b.get("error_fraction"))
        for name, measure in metrics.items():
            x, y = measure(a), measure(b)
            row[name+"_original"] = x
            row[name+"_control"] = y
            row[name+"_delta"] = y-x if num(x) and num(y) else None
            row[name+"_relative_pct"] = 100*(y-x)/x if num(x) and num(y) and x else None
        paired.append(row)
    grouped = []
    for placement, pairs in sorted(cells.items()):
        profile, gc, rate, cpu, ram = placement
        lookup = dict(profile=profile, gc=gc, rate=rate, cpu=cpu, ram_mib=ram)
        grouped.extend(dict(**lookup, metric=metric, scale=scale, **stats([
            v for row in paired if all(row[k]==value for k,value in lookup.items()) and num(v := row[metric+"_"+scale])]))
            for metric in metrics for scale in ("delta", "relative_pct"))
        old_counts = Counter(a.outcome for _, a, _ in pairs)
        new_counts = Counter(b.outcome for _, _, b in pairs)
        grouped.append(dict(**lookup, metric="SLO_5_of_5", scale="classification_agrees", n=len(pairs),
                            q1=None, median=int((old_counts["pass"]==5)==(new_counts["pass"]==5)), q3=None, iqr=None))
        updated_references[profile, gc, rate][cpu, ram] = tuple(b for _, _, b in sorted(pairs))
    save_csv(output / "build_comparison.csv", paired)
    save_csv(output / "build_comparison_summary.csv", grouped)
    sensitivity, search_trace = [], []
    for label, matrix in (("historical_hybrid",references), ("substitute_60_paired_control_runs",updated_references)):
        selected, folds = calibration(matrix)
        sensitivity.extend(dict(build_input=label, selected=(r["beta"],r["width"])==selected, **r) for r in folds)
        for (app,gc,rate), scenario in sorted(apps.items()):
            refs = prepare(matrix,gc,rate)
            for variant, parameters in (("fixed_main_PARS", PARAMS), ("recalibrated_sensitivity",selected)):
                point, log = replay_one(scenario, refs, parameters)
                search_trace.append(dict(build_input=label, variant=variant, app=app, gc=gc, rate=rate,
                                         beta=parameters[0], h=parameters[1], tests=len(log),
                                         cpu=point[0] if point else None, ram_mib=point[1] if point else None,
                                         cost=cost(point) if point else None))
    save_csv(output / "build_sensitivity.csv", sensitivity)
    save_csv(output / "build_sensitivity_recommendations.csv", search_trace)


def live_records(root):
    if not (root/"complete.json").is_file():
        raise ValueError(f"Incomplete stage: {root}")
    plan = json.loads((root/"design.json").read_text(encoding="utf-8"))
    if not plan["planned"]:
        return []
    records = {int(r["index"]): r for r in csv_in(root/"trials.csv")}
    if len(records) != len(plan["planned"]):
        raise ValueError(f"Incomplete schedule coverage: {root}")
    entries = []
    for idx, trial in enumerate(plan["planned"], 1):
        r = records[idx]
        folder = root/r["directory"]
        raw = load_raw(folder)
        if raw and sha(folder/"runs.jsonl") != r["raw_sha256"]:
            raise ValueError(f"Live data changed: {folder}")
        if raw:
            raw["row"]["rep"] = trial["rep"]
        entries.append((trial,r,raw))
    return entries


def aggregate_raw(output, name, entries):
    path = output/name
    with path.open("w", encoding="utf-8") as sink:
        for trial, result, raw in entries:
            sink.write(json.dumps(dict(trial=trial, attempt=result["attempt"], outcome=result["outcome"],
                                       directory=result["directory"], raw=raw), ensure_ascii=False)+"\n")
    return sha(path)


def cell_status(values):
    if any(v in {"oom", "slo_fail"} for v in values):
        return "rejected"
    return "accepted" if len(values)==5 and all(v=="pass" for v in values) else "inconclusive"


def failure_reasons(trial, outcome, raw):
    if outcome != "slo_fail":
        return [] if outcome=="pass" else [outcome]
    row=raw["row"]
    return [reason for reason, active in (("p99",num(row.get("p99_ms")) and row["p99_ms"]>SLO.p99), ("error_rate",row["error_fraction"]>SLO.errors),
            ("goodput",row["goodput_rps"]<SLO.goodput_ratio*trial["rate"])) if active]


def windows_analysis(output, root, refs):
    entries = live_records(root)
    cases = defaultdict(list)
    normalized_rows = []
    for t, r, raw in entries:
        cases[t["profile"],t["rate"],t["gc"],t["cpu"],t["ram"],t["seconds"]].append((t,r["outcome"],raw))
        value, reason = normalized(raw["row"] if raw else {}, r["outcome"])
        normalized_rows.append(dict(**t, outcome=r["outcome"], directory=r["directory"],
                                    gc_cpu_s=r["gc_cpu_s"], snapshot_interval_s=r["snapshot_interval_s"],
                                    normalized_gc_cpu=value, excluded_reason=reason))
    summary, transitions = [], []
    for profile, rate, cpu, ram in WINDOW_CELLS:
        for gc in GCS:
            past = [r.outcome for r in refs[profile,gc,rate][cpu,ram]]
            labels = {"historical_short":cell_status(past)}
            first = dict(profile=profile, rate=rate, gc=gc, cpu=cpu, ram=ram)
            for seconds, label in ((5,"current_short"),(60,"current_long")):
                rows = cases[profile,rate,gc,cpu,ram,seconds]
                values = [o for _,o,_ in rows]
                counts = Counter(values)
                labels[label] = cell_status(values)
                complete = [entry["row"] for _,o,entry in rows if o in {"pass", "slo_fail"}]
                causes = Counter(c for t,o,entry in rows for c in failure_reasons(t,o,entry))
                latency = {"p99_"+k:v for k,v in stats([r["p99_ms"] for r in complete]).items()}
                gc_cpu = {"gc_"+k:v for k,v in stats([r["gc_cpu_s"]/r["snapshot_interval_s"] for r in complete]).items()}
                summary.append(dict(**first, seconds=seconds, passes=counts["pass"], oom=counts["oom"],
                                    slo_fail=counts["slo_fail"], invalid=counts["invalid"], status=labels[label],
                                    reasons=" ".join(f"{k}:{v}" for k,v in sorted(causes.items())), **latency, **gc_cpu))
            transitions.append(dict(**first, historical_passes=past.count("pass"), **labels))
    save_csv(output / "window_cells.csv", summary)
    save_csv(output / "window_gc_normalized.csv", normalized_rows)
    save_csv(output / "window_transitions.csv", transitions)
    counts = []
    for a,b in (("historical_short","current_short"),("current_short","current_long"),("historical_short","current_long")):
        outcomes = Counter((r[a],r[b]) for r in transitions)
        counts.extend(dict(before=a,after=b,prior=x,current=y,cells=outcomes[x,y])
                      for x in ("accepted","rejected","inconclusive") for y in ("accepted","rejected","inconclusive"))
    save_csv(output / "window_transition_counts.csv", counts)


def holdout_matrix(entries):
    matrix = defaultdict(lambda: defaultdict(dict))
    for trial, row, raw in entries:
        scenario = trial["app"], trial["gc"], trial["rate"]
        cell = trial["cpu"], trial["ram"]
        rep = trial["rep"]
        run = Observation(rep, "invalid") if row["outcome"]=="invalid" else observe_row(raw["row"])
        if run.outcome != row["outcome"] or rep in matrix[scenario][cell]:
            raise ValueError(f"Status or repetition mismatch for {scenario} {cell} {rep}")
        matrix[scenario][cell][rep] = run
    if len(matrix)!=4 or any(set(cells)!=set(GRID) for cells in matrix.values()):
        raise ValueError("Missing session scenario or resource cell")
    return {scenario:{cell:tuple(runs[rep] for rep in REPS) for cell,runs in cells.items()}
            for scenario,cells in matrix.items()}


def confirm_analysis(output, entries, scenarios):
    selected = defaultdict(set)
    for r in scenarios:
        if r["cpu"] is not None and r["method"] != "ideal":
            selected[r["gc"],r["rate"],r["cpu"],r["ram_mib"]].add(r["method"])
    groups = defaultdict(list)
    for t, r, raw in entries:
        groups[t["gc"],t["rate"],t["cpu"],t["ram"]].append((r["outcome"],raw))
    if set(groups)!=set(selected):
        raise ValueError("Confirmation does not match the unique recommendations")
    rows = []
    for (gc,rate,cpu,ram), points in sorted(groups.items()):
        values = [out for out,_ in points]
        p99 = [raw["row"]["p99_ms"] for out,raw in points if out in {"pass","slo_fail"}]
        rows.append(dict(gc=gc,rate=rate,cpu=cpu,ram_mib=ram,methods=" ".join(sorted(selected[gc,rate,cpu,ram])),
                         passes=values.count("pass"),oom=values.count("oom"),slo_fail=values.count("slo_fail"),
                         invalid=values.count("invalid"), status=cell_status(values),
                         median_p99_ms=st.median(p99) if p99 else None))
    save_csv(output / "holdout_confirmation.csv", rows)


def main(args):
    out = args.output
    out.mkdir(parents=True, exist_ok=True)
    history = args.historical_root
    references = args.references or (history / "v02_profiles_hybrid" if history else REFERENCE)
    applications = args.apps or (history / "v02_full" if history else APPLICATIONS)
    if history:
        manifest = provenance(out, applications, references, history, args.historical_archive)
        historical_stats(out, history)
        print(f"Verified historical sources: {len(manifest['sources'])}", flush=True)
    refs = load_references(references)
    json_out(out / "policy_parameters.json", dict(beta=PARAMS[0],h=PARAMS[1],bo=BO,repeat_order=REPS,
               grid=GRID, main_pars_sha256=sha(HERE/"pars_adaptive.py"), baseline_source_sha256=sha(Path(__file__))))
    compare(refs,refs,out,"synthetic",leave_out=True)
    apps = load_applications(applications)
    compare(apps,refs,out,"applications")
    if history:
        build_audit(out, refs, apps, history)
    raw_hashes = {}
    stage_images = {json.loads((root/"design.json").read_text(encoding="utf-8"))["image_id"]
                    for root in (args.windows,args.holdout,args.confirmation) if root}
    if len(stage_images)>1:
        raise ValueError("Live stages used different image IDs")
    if args.windows:
        windows_analysis(out,args.windows,refs)
        shutil.copyfile(args.windows/"design.json", out/"window_design.json")
        shutil.copyfile(args.windows/"trials.csv", out/"window_trials.csv")
        raw_hashes["window"] = aggregate_raw(out,"window_runs.jsonl",live_records(args.windows))
    if args.holdout:
        entries = live_records(args.holdout)
        shutil.copyfile(args.holdout/"design.json", out/"holdout_design.json")
        scenarios, _ = compare(holdout_matrix(entries),refs,out,"holdout")
        raw_hashes["holdout"] = aggregate_raw(out,"holdout_runs.jsonl",entries)
        if args.confirmation:
            confirmation = live_records(args.confirmation)
            confirm_analysis(out,confirmation,scenarios)
            raw_hashes["confirmation"] = aggregate_raw(out,"confirmation_runs.jsonl",confirmation)
    json_out(out / "live_integrity.json", raw_hashes)
    print(f"Comparison written to {out}", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--references", type=Path)
    parser.add_argument("--apps", type=Path)
    parser.add_argument("--historical-root", type=Path, help="Unpacked original results directory")
    parser.add_argument("--historical-archive", type=Path, help="Original archive used to verify historical hashes")
    parser.add_argument("--windows", type=Path)
    parser.add_argument("--holdout", type=Path)
    parser.add_argument("--confirmation", type=Path)
    args = parser.parse_args()
    if args.confirmation and not args.holdout:
        parser.error("--confirmation requires --holdout")
    if bool(args.historical_root) != bool(args.historical_archive):
        parser.error("--historical-root and --historical-archive are used together")
    main(args)
