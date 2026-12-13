#!/usr/bin/env python3
"""Randomized, paired pilot; each measurement gets a fresh server container."""
import argparse, csv, itertools, json, pathlib, random, subprocess, time, urllib.request, uuid, platform, sys

SERVICE_APPS = ('catalog', 'kv', 'orders', 'reports', 'sessions')

def cmd(*args, check=True):
    p = subprocess.run(args, text=True, capture_output=True)
    if check and p.returncode:
        raise RuntimeError(f'{args}: {p.stderr.strip()}')
    return p.stdout.strip()

def stats(port, attempts=5):
    last_error = None
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(f'http://127.0.0.1:{port}/stats', timeout=3) as r:
                return json.load(r)
        except Exception as exc:
            last_error = exc
            if attempt + 1 < attempts:
                time.sleep(.5)
    raise RuntimeError(f'/stats unavailable after {attempts} attempts: {last_error}')

def delta(a,b,k,sub=None):
    try:
        x,y=a[k],b[k]
        if sub: x,y=x[sub],y[sub]
        return y-x
    except (KeyError,TypeError): return None

def stop_if_oom(container):
    observed = cmd('docker', 'inspect', container, '--format', '{{.State.OOMKilled}}', check=False)
    if observed == 'true':
        raise RuntimeError('container was already terminated by OOM')


def start_observer(folder, name, server_id, server, network, image, cpuset):
    log = folder / 'server_telemetry.jsonl'
    args = ['docker', 'run', '--rm', '--name', name, '--network', network, '--cgroupns', 'host',
            '--mount', 'type=bind,source=/sys/fs/cgroup,target=/cg,readonly']
    if cpuset:
        args += ['--cpuset-cpus', cpuset]
    with log.open('wb') as stdout, (folder/'observer.stderr').open('wb') as stderr:
        process = subprocess.Popen([*args, image, '/usr/local/bin/diagnostic-observer',
                                    '--id', server_id, '--url', f'http://{server}:8080/telemetry'],
                                   stdout=stdout, stderr=stderr)
    return process


def wait_for_observer(folder, process):
    for _ in range(60):
        if (folder/'server_telemetry.jsonl').stat().st_size:
            return
        if process.poll() is not None:
            break
        time.sleep(.1)
    raise RuntimeError('diagnostic observer did not record a cgroup sample')


def main():
    p=argparse.ArgumentParser(); p.add_argument('--rate',type=int,default=800);p.add_argument('--seconds',type=int,default=20);p.add_argument('--warmup',type=int,default=5);p.add_argument('--repeats',type=int,default=3);p.add_argument('--seed',type=int,default=42);p.add_argument('--cpus',default='0.5,1,2');p.add_argument('--ram',default='64,128,256');p.add_argument('--objects',type=int,default=512);p.add_argument('--retain',type=int,default=512);p.add_argument('--server-cpuset',default='');p.add_argument('--load-cpuset',default='');p.add_argument('--out',default='results/pilot');p.add_argument('--image',default='greentea-pilot:1.26.8');p.add_argument('--skip-build',action='store_true');p.add_argument('--gomaxprocs',type=int,default=3,help='0 leaves GOMAXPROCS to the Go runtime');p.add_argument('--workers',type=int,default=64);p.add_argument('--app',choices=('synthetic',*SERVICE_APPS),default='synthetic');p.add_argument('--profiles',default='');p.add_argument('--resume',action='store_true');p.add_argument('--require-empty-docker',action='store_true')
    p.add_argument('--gc', choices=('both', 'green', 'old'), default='both',
                   help='GC variant to exercise (default: paired old/green)')
    p.add_argument('--gogc', type=int, default=100)
    p.add_argument('--gomemlimit-mib', type=int, help='Fixed soft limit, defaults to 80 percent of RAM')
    p.add_argument('--container-gomaxprocs', action='store_true',
                   help='Enable Go cgroup-aware defaults even with a pre-1.25 go.mod')
    p.add_argument('--diagnostics', action='store_true', help='Record snapshots outside the server container')
    p.add_argument('--max-inflight', type=int, default=0, help='Experimental open-loop admission limit')
    a=p.parse_args()
    if min(a.rate,a.seconds,a.warmup,a.repeats,a.objects,a.retain)<1 or min(a.workers,a.gomaxprocs,a.gogc)<0: p.error('invalid run settings')
    if a.app == 'reports' and a.gc != 'green':
        p.error('reports is a diagnostic workload for --gc green')
    if a.container_gomaxprocs and a.gomaxprocs:
        p.error('--container-gomaxprocs requires --gomaxprocs 0')
    if a.max_inflight < 0 or (a.max_inflight and a.workers):
        p.error('--max-inflight requires open-loop mode (--workers 0)')
    if a.diagnostics and (a.gc == 'both' or a.repeats != 1
                          or ',' in a.cpus or ',' in a.ram):
        p.error('diagnostics requires a single trial with an explicit collector')
    if a.gomemlimit_mib is not None and not 0 < a.gomemlimit_mib <= min(map(int, a.ram.split(','))):
        p.error('GOMEMLIMIT must be positive and no greater than the smallest RAM limit')
    out=pathlib.Path(a.out)
    if a.diagnostics and (out.parent/'STOP_AFTER_CURRENT_TRIAL').is_file():
        p.exit(66, 'Diagnostic series stopped between trials.\n')
    out.mkdir(parents=True,exist_ok=True)
    existing=[]
    if (out/'runs.jsonl').exists():
        if not a.resume: p.error('output already exists; choose a fresh --out or use --resume')
        existing=[json.loads(line)['row'] for line in (out/'runs.jsonl').read_text(encoding='utf-8').splitlines() if line.strip()]
        if any(r.get('docker_ps_after','').strip() for r in existing): p.error('cannot resume a contaminated dataset; preserve it and use a fresh --out')
    elif a.resume: p.error('--resume requires existing runs.jsonl')
    cmd('docker','info');
    if not a.skip_build: subprocess.run(['docker','build','-t',a.image,'.'],check=True)
    live_docker=cmd('docker','ps','--format','{{.Names}} {{.Status}}')
    if a.require_empty_docker and live_docker.strip(): raise RuntimeError(f'unrelated containers are active: {live_docker}')
    meta={'arguments':vars(a),'host':platform.platform(),'docker_info':json.loads(cmd('docker','info','--format','{{json .}}')),'image_id':cmd('docker','image','inspect',a.image,'--format','{{.Id}}'),'docker_ps_at_start':live_docker}
    if a.resume:
        old=json.loads((out/'environment.json').read_text(encoding='utf-8'))
        if old.get('image_id')!=meta['image_id']: raise RuntimeError('resume image ID differs from original dataset')
        old_args=old.get('arguments',{})
        if old_args.get('gc', 'both') != a.gc:
            raise RuntimeError('resume parameter changed: gc')
        if old_args.get('gogc', 100) != a.gogc or old_args.get('gomemlimit_mib') != a.gomemlimit_mib:
            raise RuntimeError('resume GC parameters changed')
        if old_args.get('container_gomaxprocs', False) != a.container_gomaxprocs:
            raise RuntimeError('resume container GOMAXPROCS mode changed')
        if old_args.get('max_inflight', 0) != a.max_inflight or old_args.get('diagnostics', False) != a.diagnostics:
            raise RuntimeError('resume load protocol changed')
        for key in ('rate','seconds','warmup','repeats','cpus','ram','objects','retain','gomaxprocs','workers','app','profiles'):
            if old_args.get(key)!=vars(a).get(key): raise RuntimeError(f'resume parameter changed: {key}')
        meta=old
    else:
        (out/'environment.json').write_text(json.dumps(meta,indent=2),encoding='utf-8')
    if str(meta['docker_info'].get('CgroupVersion'))!='2': raise RuntimeError('cgroup v2 is required')
    token=uuid.uuid4().hex[:8]; net='gt-net-'+token;cmd('docker','network','create',net)
    profiles=[x.strip() for x in a.profiles.split(',') if x.strip()] if a.profiles else ([a.app] if a.app in SERVICE_APPS else ['linked','scalar'])
    allowed=SERVICE_APPS if a.app!='synthetic' else {'scalar','sparse','balanced','linked','dense'}
    if not profiles or any(x not in allowed for x in profiles): p.error(f'invalid profiles for app={a.app}: {profiles}')
    executable=('independent-' if a.app!='synthetic' else '')
    done={(r['rep'],r['profile'],float(r['cpu']),int(r['ram_mib']),r['gc']) for r in existing}
    rng=random.Random(a.seed); blocks=list(itertools.product(range(1,a.repeats+1),profiles,[float(x) for x in a.cpus.split(',')],[int(x) for x in a.ram.split(',')]));rng.shuffle(blocks); rows=list(existing)
    try:
        for rep,profile,cpu,ram in blocks:
            variants=['old','green'] if a.gc == 'both' else [a.gc];rng.shuffle(variants)
            for gc in variants:
                if (rep,profile,cpu,ram,gc) in done: continue
                soft_limit = a.gomemlimit_mib if a.gomemlimit_mib is not None else int(ram*.8)
                name='gt-srv-'+token; row=dict(app=a.app,rep=rep,profile=profile,cpu=cpu,ram_mib=ram,gc=gc,rate=a.rate,soft_limit_mib=soft_limit,gogc=a.gogc,status='invalid',gomaxprocs_requested=a.gomaxprocs,workers=a.workers);before={};after={};load={};state={}
                row['container_gomaxprocs'] = a.container_gomaxprocs
                row['max_inflight_limit'] = a.max_inflight
                observer, observer_name = None, 'gt-observer-'+token
                try:
                    args=['docker','run','-d','--name',name,'--network',net,'-p','127.0.0.1::8080','--cpus',str(cpu),'--memory',f'{ram}m','--memory-swap',f'{ram}m','-e',f'PROFILE={profile}','-e',f'APP={a.app}','-e',f'OBJECTS={a.objects}','-e',f'RETAIN={a.retain}','-e',f'GOMEMLIMIT={soft_limit}MiB','-e',f'GOGC={a.gogc}']
                    if a.gomaxprocs: args+=['-e',f'GOMAXPROCS={a.gomaxprocs}']
                    if a.container_gomaxprocs: args+=['-e','GODEBUG=containermaxprocs=1,updatemaxprocs=1']
                    if a.diagnostics: args+=['-e','PARS_DIAGNOSTICS=1']
                    if a.server_cpuset: args+=['--cpuset-cpus',a.server_cpuset]
                    container_id = cmd(*args,a.image,'/usr/local/bin/'+executable+gc)
                    port=int(cmd('docker','port',name,'8080/tcp').rsplit(':',1)[1]);
                    if a.diagnostics:
                        observer = start_observer(out, observer_name, container_id, name, net, a.image, a.load_cpuset)
                        wait_for_observer(out, observer)
                    for i in range(60):
                        try: before=stats(port);break
                        except Exception:
                            stop_if_oom(name)
                            time.sleep(.25)
                    else: raise RuntimeError('server not ready')
                    def runload(seconds,offset):
                        args=['docker','run','--rm','--network',net]
                        if a.load_cpuset: args+=['--cpuset-cpus',a.load_cpuset]
                        command = [*args,a.image,'/usr/local/bin/load','--url',f'http://{name}:8080','--rate',str(a.rate),
                                   '--seconds',str(seconds),'--offset',str(offset),'--workers',str(a.workers)]
                        if a.max_inflight:
                            command += ['--max-inflight', str(a.max_inflight)]
                        if not a.diagnostics:
                            return json.loads(cmd(*command))
                        phase = 'warmup' if offset == 0 else 'load'
                        with (out / f'generator_{phase}.jsonl').open('wb') as log:
                            execution = subprocess.run([*command, '--telemetry'], stdout=subprocess.PIPE,
                                                       stderr=log, check=True)
                        return json.loads(execution.stdout)
                    warm=runload(a.warmup,0); row['warmup_error_fraction']=warm['error_fraction']
                    if a.diagnostics:
                        row['warmup_window_start_unix_ns'] = warm['window_start_unix_ns']
                        row['warmup_window_end_unix_ns'] = warm['window_end_unix_ns']
                    if warm['error_fraction']:
                        stop_if_oom(name)
                    before_error=None
                    try: before=stats(port)
                    except Exception as e:
                        stop_if_oom(name)
                        before={};before_error=str(e)
                    measurement_start=time.monotonic();load=runload(a.seconds,a.warmup*a.rate);row['snapshot_interval_s']=time.monotonic()-measurement_start
                    for k in ('cpu_usage_usec','cpu_cores','cpu_capacity','cpu_utilization_pct'):
                        row['warmup_'+k]=warm.get(k)
                        row['load_'+k]=load.get(k)
                    for k in ('cpu_usage_usec','cpu_cores','cpu_capacity','cpu_utilization_pct'):
                        load.pop(k,None)
                    row.update(load)
                    if a.diagnostics and row['error_fraction'] > .001:
                        stop_if_oom(name)
                    after_error=None
                    try: after=stats(port)
                    except Exception as e: after={};after_error=str(e)
                    if a.diagnostics and 'unix_ns' in before and 'unix_ns' in after:
                        row['runtime_snapshot_start_ns'] = before['unix_ns']
                        row['runtime_snapshot_end_ns'] = after['unix_ns']
                        row['runtime_snapshot_wall_interval_s'] = (after['unix_ns'] - before['unix_ns']) / 1e9
                        row['snapshot_interval_s'] = (after['monotonic_ns'] - before['monotonic_ns']) / 1e9
                        shared = (before.get('shared_monotonic_ns'), row.get('window_start_shared_mono_ns'),
                                  row.get('window_end_shared_mono_ns'), after.get('shared_monotonic_ns'))
                        if all(shared):
                            row['runtime_window_clock'] = 'linux_clock_monotonic'
                            row['runtime_snapshot_start_shared_mono_ns'] = shared[0]
                            row['runtime_snapshot_end_shared_mono_ns'] = shared[3]
                            row['runtime_window_covered'] = all(a <= b for a,b in zip(shared, shared[1:]))
                        else:
                            row['runtime_window_clock'] = 'vm_wall'
                            row['runtime_window_covered'] = (before['unix_ns'] <= row['window_start_unix_ns']
                                                             <= row['window_end_unix_ns'] <= after['unix_ns'])
                    row.update(gc_cpu_s=delta(before,after,'/cpu/classes/gc/total:cpu-seconds'),assist_cpu_s=delta(before,after,'/cpu/classes/gc/mark/assist:cpu-seconds'),gc_cycles=delta(before,after,'/gc/cycles/total:gc-cycles'),alloc_bytes=delta(before,after,'/gc/heap/allocs:bytes'),alloc_objects=delta(before,after,'/gc/heap/allocs:objects'),live_bytes=after.get('/gc/heap/live:bytes'),scan_bytes=after.get('/gc/scan/heap:bytes'),cpu_usage_usec=delta(before,after,'cpu.stat','usage_usec'),throttled_usec=delta(before,after,'cpu.stat','throttled_usec'),peak_bytes=after.get('memory.peak'),oom_kill_delta=delta(before,after,'memory.events','oom_kill'))
                    row['gomaxprocs_observed']=after.get('/sched/gomaxprocs:threads');row['live_before_bytes']=before.get('/gc/heap/live:bytes');row['scan_before_bytes']=before.get('/gc/scan/heap:bytes')
                    row['gomaxprocs_before_observed']=before.get('/sched/gomaxprocs:threads')
                    row['runtime_metrics_complete']=bool(before and after and all(row[k] is not None for k in ('gc_cpu_s','gc_cycles','alloc_bytes','scan_bytes','cpu_usage_usec','throttled_usec','oom_kill_delta')))
                    row['status']='ok' if row['runtime_metrics_complete'] else 'partial'
                    if before_error: row['stats_before_error']=before_error
                    if after_error: row['stats_after_error']=after_error
                    if a.gomaxprocs and any(v is not None and v!=a.gomaxprocs for v in (row['gomaxprocs_observed'],row['gomaxprocs_before_observed'])): row['status']='invalid';row['error']='unexpected GOMAXPROCS'
                    if any(row[k] is None for k in ('offered','successful','failed','dropped','error_fraction','goodput_rps','load_cpu_usage_usec','load_cpu_utilization_pct')): row['status']='invalid';row['error']='missing required load metrics'
                except Exception as e: row['error']=str(e)
                finally:
                    raw=cmd('docker','inspect',name,'--format','{{json .State}}',check=False)
                    if raw:
                        state=json.loads(raw);row['oom_killed']=state.get('OOMKilled',False)
                        if row['oom_killed']: row['status']='oom'
                    if observer is not None:
                        if row.get('oom_killed'):
                            # Leave time for one final cgroup sample before removing the target.
                            time.sleep(.6)
                        cmd('docker','rm','-f',observer_name,check=False)
                        try:
                            observer.wait(timeout=15)
                        except subprocess.TimeoutExpired:
                            observer.terminate()
                    row['server_log']=cmd('docker','logs',name,check=False);cmd('docker','rm','-f',name,check=False)
                    row['docker_ps_after']=cmd('docker','ps','--format','{{.Names}} {{.Status}}')
                    rows.append(row)
                    with (out/'runs.jsonl').open('a',encoding='utf-8') as f: f.write(json.dumps({'row':row,'before':before,'after':after,'state':state},ensure_ascii=False)+'\n')
                    print({k:row.get(k) for k in ('rep','profile','cpu','ram_mib','gc','status','p99_ms','error_fraction','runtime_metrics_complete','error')},flush=True)
    finally: cmd('docker','network','rm',net,check=False)
    fields=sorted({k for r in rows for k in r})
    with (out/'runs.csv').open('w',newline='',encoding='utf-8-sig') as f: w=csv.DictWriter(f,fieldnames=fields);w.writeheader();w.writerows(rows)
if __name__=='__main__': main()
