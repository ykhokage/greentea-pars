"""Package research results for publication, keeping measurements and provenance."""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import re
from collections import defaultdict
from pathlib import Path, PurePosixPath
from zipfile import ZIP_DEFLATED, ZipFile


STUDY = {
    "pilot2", "boundary3200_openloop_r5_clean", "independent_boundary3200_clean_r5", "pars_adaptive_replay",
    "v02_full", "v02_profiles_fixed", "v02_profiles_fixed_controls", "v02_profiles_hybrid", "PARS_revision_20261213",
}
STUDY_ARCHIVE = "study-and-review.zip"
REVISION = "results/PARS_revision_20261213"
HISTORICAL_INTEGRITY = "01_replay_PARS/integrity.json"
EXTENSIONS = {".csv", ".json", ".jsonl", ".md", ".txt", ".stderr"}
SKIP = {"ДЛЯ_СТАТЬИ.md", "REPORT_ПРОМЕЖУТОЧНЫЙ.md"}
DOCKER_FIELDS = {
    "Architecture", "OSType", "OperatingSystem", "OSVersion", "KernelVersion", "CgroupVersion",
    "CgroupDriver", "Driver", "NCPU", "MemTotal", "ServerVersion", "MemoryLimit", "SwapLimit",
    "CpuCfsPeriod", "CpuCfsQuota", "CPUShares", "CPUSet",
}
CONTAINER_LISTS = {"docker_ps_at_start", "docker_ps_after"}
HOME = re.compile(r"(?i)(?:[a-z]:[\\/]+users[\\/]+|/home/|/mnt/[a-z]/users/)[^\\/\r\n\"']+")
SECRET = re.compile(r"(?i)(?:[a-z][a-z0-9+.-]*://[^/\s\"@]+:[^/\s\"@]+@|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|AKIA[A-Z0-9]{16})")
PERSONAL = re.compile(r"(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b")


def sha(payload):
    return hashlib.sha256(payload).hexdigest()


def json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def scrub(text):
    return PERSONAL.sub("[redacted]", HOME.sub("[home]", text))


def clean_value(value):
    if isinstance(value, dict):
        result = {}
        for key, data in value.items():
            if key.lower() == "docker_info" and isinstance(data, dict):
                result[key] = {k: v for k, v in data.items() if k in DOCKER_FIELDS}
            elif key.lower() in CONTAINER_LISTS and isinstance(data, str) and data.strip():
                result[key] = "[containers present]"
            else:
                result[key] = clean_value(data)
        return result
    if isinstance(value, list):
        return [clean_value(item) for item in value]
    return scrub(value) if isinstance(value, str) else value


def clean_file(path, source):
    text = source.decode("utf-8-sig")
    if path.suffix == ".json":
        value = json.loads(text)
        cleaned = clean_value(value)
        return source if cleaned == value else json_bytes(cleaned)
    if path.suffix == ".jsonl":
        lines, changed = [], False
        for line in text.splitlines():
            if line.strip():
                value = json.loads(line)
                cleaned = clean_value(value)
                if cleaned != value:
                    line = json.dumps(cleaned, ensure_ascii=False, separators=(",", ":"))
                    changed = True
            lines.append(line)
        return ("\n".join(lines) + "\n").encode("utf-8") if changed else source
    if path.suffix == ".csv":
        reader = list(csv.reader(io.StringIO(text, newline="")))
        if not reader:
            return source
        indices = {n for n, key in enumerate(reader[0]) if key.lower() in CONTAINER_LISTS}
        cleaned = [reader[0], *[["[containers present]" if n in indices and field.strip() else scrub(field)
                                 for n, field in enumerate(row)] for row in reader[1:]]]
        return source if cleaned == reader else csv_bytes(cleaned)
    cleaned = scrub(text)
    return source if cleaned == text else cleaned.encode("utf-8")


def csv_bytes(rows):
    out = io.StringIO(newline="")
    csv.writer(out, lineterminator="\n").writerows(rows)
    return out.getvalue().encode("utf-8-sig")


def result_archive(path):
    if path.parts[0] in STUDY:
        return STUDY_ARCHIVE
    return {
        "PARS_v05_20261213": "runtime-v05.zip",
        "PARS_diagnostics_20261213": "diagnostics-v06.zip",
        "PARS_reserve_check_20261213": "reserve-v07.zip",
        "PARS_v07_comparison_20261213": "reserve-v07.zip",
    }.get(path.parts[0], "pilots-and-controls.zip")


def read_results(root, prefix, archives, source_hashes, forced_archive=None):
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.suffix not in EXTENSIONS or path.name in SKIP:
            continue
        relative = path.relative_to(root)
        archive = forced_archive or result_archive(relative)
        name = f"{prefix}/{relative.as_posix()}"
        source = path.read_bytes()
        source_hashes[archive][name] = sha(source)
        archives[archive][name] = clean_file(path, source)


def update_trial_hashes(files):
    for name in sorted(files):
        if not name.endswith("/trials.csv"):
            continue
        rows = list(csv.reader(io.StringIO(files[name].decode("utf-8-sig"), newline="")))
        if not rows or not {"directory", "raw_sha256"} <= set(rows[0]):
            continue
        index, digest = (rows[0].index(k) for k in ("directory", "raw_sha256"))
        changed = False
        for row in rows[1:]:
            member = str(PurePosixPath(name).parent / row[index] / "runs.jsonl")
            if member in files:
                published = sha(files[member])
                changed |= (published != row[digest])
                row[digest] = published
        if changed:
            files[name] = csv_bytes(rows)


def study_indexes(files, original):
    with ZipFile(original) as archive:
        integrity = archive.read(HISTORICAL_INTEGRITY)
    historic = json.loads(integrity)
    files["provenance/original_study_integrity.json"] = json_bytes(clean_value(historic))
    for key, folder in (("references", "v02_profiles_hybrid"), ("applications", "v02_full")):
        historic[key]["root"] = f"results/{folder}"
        historic[key]["sha256"] = {n: sha(files[f"results/{folder}/{n}"]) for n in historic[key]["sha256"]}
    files[HISTORICAL_INTEGRITY] = json_bytes(historic)
    report = f"{REVISION}/analysis"
    files[f"{report}/window_trials.csv"] = files[f"{REVISION}/window/trials.csv"]
    key = f"{report}/live_integrity.json"
    previous = json.loads(files[key])
    files["provenance/original_live_integrity.json"] = json_bytes(previous)
    files[key] = json_bytes({k: sha(files[f"{report}/{k}_runs.jsonl"]) for k in previous})
    key = f"{report}/data_manifest.json"
    manifest = json.loads(files[key])
    files["provenance/original_data_manifest.json"] = json_bytes(manifest)
    for item in manifest["sources"]:
        folder = item["path"].replace("\\", "/")
        item["path"] = folder
        item["sha256"] = {n: sha(files[f"{folder}/{n}"]) for n in item["sha256"]}
    manifest["checksums"] = "Published copies; original hashes in provenance/original_data_manifest.json"
    manifest["missing_files"] = [str(PurePosixPath(n.replace("\\", "/"))) for n in manifest["missing_files"]]
    files[key] = json_bytes(manifest)


def write_archives(output, archives, source_hashes):
    checksums = []
    for name, files in sorted(archives.items()):
        files["provenance/source_checksums.csv"] = csv_bytes([
            ("path", "source_sha256", "published_sha256"),
            *((member, original, sha(files[member])) for member, original in sorted(source_hashes[name].items())),
        ])
        archive_path = output / name
        with ZipFile(archive_path, "x", compression=ZIP_DEFLATED) as z:
            for member, data in sorted(files.items()):
                text = data.decode("utf-8-sig")
                assert not SECRET.search(text) and not HOME.search(text) and not PERSONAL.search(text), member
                z.writestr(member, data)
        with ZipFile(archive_path) as z:
            assert z.testzip() is None and set(z.namelist()) == set(files)
        checksums.append(f"{sha(archive_path.read_bytes())}  {name}\n")
        print(f"{name}: {len(files)} files, {archive_path.stat().st_size} bytes")
    (output / "SHA256SUMS").write_text("".join(checksums), encoding="ascii", newline="\n")


def main(source, original, output):
    archives, source_hashes = defaultdict(dict), defaultdict(dict)
    read_results(source / "results", "results", archives, source_hashes)
    read_results(source / "PARS_v0.4_GC_tuning/results", "results/v04", archives, source_hashes, "gc-tuning-v04.zip")
    for files in archives.values():
        update_trial_hashes(files)
    study = archives[STUDY_ARCHIVE]
    study_indexes(study, original)
    output.mkdir(parents=True, exist_ok=False)
    write_archives(output, archives, source_hashes)
    summary = output / "tables"
    summary.mkdir()
    for name in ("pilot_iqr.csv", "boundary_iqr.csv", "gc_normalized.csv", "window_gc_normalized.csv",
                 "applications_summary.csv", "applications_scenarios.csv", "synthetic_summary.csv", "window_cells.csv",
                 "window_transition_counts.csv", "build_comparison.csv", "build_sensitivity.csv",
                 "holdout_summary.csv", "holdout_scenarios.csv", "holdout_confirmation.csv"):
        (summary / name).write_bytes(study[f"{REVISION}/analysis/{name}"])
    (output / "REPORT.md").write_bytes(study[f"{REVISION}/REPORT.md"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True, help="Original greentea_pilot directory")
    parser.add_argument("--original-index", type=Path, required=True, help="Archive with the original study integrity index")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    main(args.source, args.original_index, args.out)
