#!/usr/bin/env python3
"""Boundary exploration, not a trained resource selection method.
Separates measured SLO failure from instrumentation/generator uncertainty.
Uses raw JSONL; preserves previous summary.csv files.
"""
import argparse, csv, json, statistics, math, collections
from pathlib import Path


def num(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def classify(r, a):
    if r.get('status') == 'oom' or r.get('oom_killed') or (num(r.get('oom_kill_delta')) and r['oom_kill_delta'] > 0):
        return 'oom'
    if r.get('status') not in ('ok', 'partial') or (r.get('oom_kill_delta') is not None and r.get('oom_kill_delta') != 0):
        return 'invalid'
    if any(not num(r.get(k)) for k in ('load_cpu_utilization_pct', 'error_fraction', 'goodput_rps', 'rate', 'successful', 'offered', 'failed', 'dropped')):
        return 'invalid'
    if r['offered'] <= 0 or r['successful'] + r['failed'] + r['dropped'] != r['offered']:
        return 'invalid'
    if r['load_cpu_utilization_pct'] > a.generator_cpu_limit:
        return 'generator_uncertain'
    if r['successful'] > 0 and not num(r.get('p99_ms')):
        return 'invalid'
    passed = (r['successful'] > 0 and r['p99_ms'] <= a.p99 and
              r['error_fraction'] <= a.errors and r['goodput_rps'] >= a.goodput_ratio*r['rate'])
    if passed:
        return 'pass'
    # Dropped jobs are end-to-end failures but cannot be attributed uniquely to server.
    if r['dropped'] > 0:
        return 'slo_fail_with_drops'
    return 'slo_fail'


def med(rs, fn):
    vals = [v for r in rs if num(v := fn(r))]
    return statistics.median(vals) if vals else None


def ratio(r, n, d):
    return r[n]/r[d] if num(r.get(n)) and num(r.get(d)) and r[d] > 0 else None


def cpu_pct(r):
    if all(num(r.get(k)) and r[k]>0 for k in ('snapshot_interval_s','cpu')) and num(r.get('cpu_usage_usec')):
        return 100*r['cpu_usage_usec']/1e6/r['snapshot_interval_s']/r['cpu']
    return None


def memory_pct(r):
    return 100*r['peak_bytes']/(r['ram_mib']*1024**2) if num(r.get('peak_bytes')) and num(r.get('ram_mib')) and r['ram_mib']>0 else None


def worker_pool_saturated(r):
    busy = r.get('worker_busy_pct')
    peak, capacity = r.get('queue_peak'), r.get('queue_capacity')
    return bool(r.get('dropped', 0) > 0 and (
        (num(busy) and busy >= 95) or
        (num(peak) and num(capacity) and capacity > 0 and peak >= capacity)
    ))


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('folder',type=Path);p.add_argument('--p99',type=float,default=100);p.add_argument('--errors',type=float,default=.001);p.add_argument('--goodput-ratio',type=float,default=.98);p.add_argument('--generator-cpu-limit',type=float,default=70);a=p.parse_args()
    if a.p99<=0 or not 0<=a.errors<=1 or not 0<a.goodput_ratio<=1 or not 0<a.generator_cpu_limit<=100: p.error('invalid thresholds')
    meta=json.loads((a.folder/'environment.json').read_text(encoding='utf-8'));expected=meta['arguments']['repeats']
    groups=collections.defaultdict(list)
    for line in (a.folder/'runs.jsonl').read_text(encoding='utf-8').splitlines():
        r=json.loads(line)['row'];r['classification']=classify(r,a);groups[tuple(r[k] for k in ('profile','gc','rate','cpu','ram_mib'))].append(r)
    rows=[]
    for (profile,gc,rate,cpu,ram),rs in sorted(groups.items()):
        counts=collections.Counter(r['classification'] for r in rs)
        complete=len(rs)==expected and {r['rep'] for r in rs}==set(range(1,expected+1))
        valid=[r for r in rs if r['classification'] in ('pass','slo_fail','slo_fail_with_drops')]
        incomplete_metrics=sum(r.get('runtime_metrics_complete') is False for r in rs)
        if counts['oom'] or counts['slo_fail'] or counts['slo_fail_with_drops']: decision='observed_failure'
        elif not complete or counts['invalid'] or counts['generator_uncertain']: decision='uncertain'
        elif incomplete_metrics: decision='observed_pass_metrics_incomplete'
        elif counts['pass']==expected: decision='observed_pass'
        else: decision='uncertain'
        rows.append(dict(profile=profile,gc=gc,rate=rate,cpu=cpu,ram_mib=ram,repeats=len(rs),complete=complete,passed=counts['pass'],slo_fail=counts['slo_fail'],slo_fail_with_drops=counts['slo_fail_with_drops'],oom=counts['oom'],invalid=counts['invalid'],generator_uncertain=counts['generator_uncertain'],runtime_metrics_incomplete=incomplete_metrics,worker_pool_saturated=sum(worker_pool_saturated(r) for r in rs),decision=decision,median_p99_ms=med(valid,lambda r:r.get('p99_ms')),median_generator_cpu_pct=med(valid,lambda r:r.get('load_cpu_utilization_pct')),median_worker_busy_pct=med(valid,lambda r:r.get('worker_busy_pct')),max_worker_busy_pct=max([r['worker_busy_pct'] for r in rs if num(r.get('worker_busy_pct'))],default=None),median_queue_peak=med(valid,lambda r:r.get('queue_peak')),queue_capacity=med(valid,lambda r:r.get('queue_capacity')),median_inflight=med(valid,lambda r:r.get('mean_inflight_requests')),median_queue_wait_p99_ms=med(valid,lambda r:r.get('queue_wait_p99_ms')),median_response_p99_ms=med(valid,lambda r:r.get('response_p99_ms')),median_schedule_lag_p99_ms=med(valid,lambda r:r.get('schedule_lag_p99_ms')),median_server_quota_usage_pct=med(valid,cpu_pct),median_peak_ram_pct=med(valid,memory_pct),median_gc_cycles=med(valid,lambda r:r.get('gc_cycles')),median_gc_cpu_s=med(valid,lambda r:r.get('gc_cpu_s')),median_alloc_bytes_per_success=med(valid,lambda r:ratio(r,'alloc_bytes','successful')),median_scan_live_ratio=med(valid,lambda r:ratio(r,'scan_bytes','live_bytes')),median_scan_live_ratio_before=med(valid,lambda r:ratio(r,'scan_before_bytes','live_before_bytes'))))
    if not rows: raise SystemExit('No results')
    for r in rows:
        r['pareto_observed']=r['decision']=='observed_pass' and not any(t['decision']=='observed_pass' and (t['profile'],t['gc'],t['rate'])==(r['profile'],r['gc'],r['rate']) and t['cpu']<=r['cpu'] and t['ram_mib']<=r['ram_mib'] and (t['cpu'],t['ram_mib'])!=(r['cpu'],r['ram_mib']) for t in rows)
    with (a.folder/'boundary_summary.csv').open('w',newline='',encoding='utf-8-sig') as f:
        w=csv.DictWriter(f,fieldnames=list(rows[0]));w.writeheader();w.writerows(rows)
    (a.folder/'boundary_criteria.json').write_text(json.dumps({k:v for k,v in vars(a).items() if k!='folder'},indent=2),encoding='utf-8')
    for r in rows:
        print({k:r[k] for k in ('profile','gc','rate','cpu','ram_mib','decision','passed','median_p99_ms','median_server_quota_usage_pct','median_peak_ram_pct','median_generator_cpu_pct','median_worker_busy_pct','median_queue_peak','worker_pool_saturated')})
    print('Empirical boundary only. Drops do not identify their causal source; observed_pass is not a reliability guarantee.')

if __name__=='__main__': main()
