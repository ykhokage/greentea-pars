#!/usr/bin/env python3
"""Use PARS to select CPU/RAM limits by running fresh Docker trials."""
import argparse
import csv
import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
IMAGE = "greentea-pilot:1.26.8"


def docker(*args):
    p = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=30)
    if p.returncode:
        raise RuntimeError(p.stderr.strip() or f"docker {args[0]} returned {p.returncode}")
    return p.stdout.strip()


def preflight(image):
    if docker("context", "inspect", "--format", "{{.Endpoints.docker.Host}}").split(":")[0] not in {"npipe", "unix"}:
        raise ValueError("The study runner requires a local Docker engine for /stats on localhost")
    os_name, version, cpus = docker("info", "--format", "{{.OSType}} {{.CgroupVersion}} {{.NCPU}}").split()
    if (os_name, version) != ("linux", "2") or int(cpus) < 6:
        raise ValueError("The study requires Linux, cgroups v2 and CPUs 0 through 5")
    if docker("ps", "-q"):
        raise ValueError("Active containers detected on the benchmark engine")
    return docker("image", "inspect", "--format", "{{.Id}}", image)


def run_live(app, gc, rate, reference_root, output, image):
    from pars_adaptive import prepare, search
    from pars_matrix import load_references, observe_row

    if output.exists():
        raise FileExistsError(f"Choose a fresh output directory: {output}")
    references = prepare(load_references(reference_root), gc, rate)
    image_id = preflight(image)
    output.mkdir(parents=True, exist_ok=False)
    results = []

    def observe(candidate, rep):
        cpu, ram = candidate
        step = len(results) + 1
        folder = output / f"trial-{step:03d}_cpu-{cpu:g}_ram-{ram}_repeat-{rep}"
        command = [
            sys.executable, str(HERE / "run.py"), "--app", app, "--gc", gc,
            "--rate", str(rate), "--seconds", "5", "--warmup", "2", "--workers", "0",
            "--gomaxprocs", "3", "--cpus", str(cpu), "--ram", str(ram), "--repeats", "1",
            "--server-cpuset", "0-2", "--load-cpuset", "3-5", "--skip-build",
            "--image", image_id, "--require-empty-docker", "--diagnostics", "--out", str(folder.resolve()),
        ]
        subprocess.run(command, cwd=HERE, check=True)
        with (folder / "runs.jsonl").open(encoding="utf-8-sig") as stream:
            row, = [json.loads(line)["row"] for line in stream if line.strip()]
        if (row["app"], row["profile"], row["gc"], row["rate"], row["cpu"], row["ram_mib"], row["rep"]) != (
            app, app, gc, rate, cpu, ram, 1
        ):
            raise ValueError(f"Measurement metadata mismatch in {folder.name}")
        if row.get("docker_ps_after", "").strip():
            raise ValueError(f"Other containers were active after measurement in {folder.name}")
        # A separate one-trial runner numbers its local repeat 1. Keep the raw
        # file intact and map the observation to the selected point's repeat.
        observation = observe_row({**row, "rep": rep})
        if observation.outcome != "oom" and not (row.get("runtime_window_clock") == "linux_clock_monotonic"
                                                  and row.get("runtime_window_covered")):
            raise ValueError(f"Unverified measurement window in {folder.name}")
        record = dict(step=step, cpu=cpu, ram_mib=ram, repeat=rep, outcome=observation.outcome,
                      p99_ms=row.get("p99_ms"), goodput_rps=row.get("goodput_rps"),
                      error_fraction=row.get("error_fraction"), directory=folder.name)
        with (output / "trials.csv").open("a", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=record)
            if not results:
                writer.writeheader()
            writer.writerow(record)
        results.append(record)
        return observation

    summary = dict(mode="live", app=app, gc=gc, rate=rate, image_id=image_id, beta=0.5, width=0.0)
    try:
        selected, _ = search(references, observe, beta=0.5, width=0.0)
        summary.update(status="accepted" if selected else "grid_exhausted",
                       selected_cpu=selected[0] if selected else None,
                       selected_ram_mib=selected[1] if selected else None,
                       selected_cost=(selected[0] + selected[1] / 128) / 2 if selected else None)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError, KeyboardInterrupt) as exc:
        summary.update(status="interrupted", error=str(exc) or type(exc).__name__)
        raise
    finally:
        summary.update(valid_trials=len(results), passing_trials=sum(r["outcome"] == "pass" for r in results))
        (output / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app", choices=("catalog", "kv", "orders", "sessions"), required=True)
    parser.add_argument("--gc", choices=("green", "old"), required=True)
    parser.add_argument("--rate", type=int, choices=(1600, 3200, 4800), required=True)
    parser.add_argument("--references", type=Path, default=HERE / "data/reference")
    parser.add_argument("--image", default=IMAGE, help="Local Docker image tag or ID")
    parser.add_argument("--out", type=Path, required=True, help="Fresh directory for raw observations and summary")
    args = parser.parse_args()
    try:
        summary = run_live(args.app, args.gc, args.rate, args.references, args.out, args.image)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"Live search could not finish: {exc}\n")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
