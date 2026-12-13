package main

import (
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"math"
	"net"
	"net/http"
	"os"
	"runtime"
	"sort"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"greentea-pilot/cmd/internal/clockstamp"
)

type job struct {
	id       int
	at       time.Time
	queuedAt time.Time
}

type observation struct {
	scheduleLagMS     float64
	queueWaitMS       float64
	responseMS        float64
	e2eMS             float64
	success           bool
	completedInWindow bool
}

func cpuUsageUsec() int64 {
	b, err := os.ReadFile("/sys/fs/cgroup/cpu.stat")
	if err != nil {
		return -1
	}
	for _, line := range strings.Split(string(b), "\n") {
		fields := strings.Fields(line)
		if len(fields) == 2 && fields[0] == "usage_usec" {
			value, err := strconv.ParseInt(fields[1], 10, 64)
			if err == nil {
				return value
			}
		}
	}
	return -1
}

func cpuCapacity() int {
	b, err := os.ReadFile("/sys/fs/cgroup/cpuset.cpus.effective")
	if err != nil {
		return runtime.NumCPU()
	}
	count := 0
	for _, part := range strings.Split(strings.TrimSpace(string(b)), ",") {
		bounds := strings.SplitN(part, "-", 2)
		first, err := strconv.Atoi(bounds[0])
		if err != nil {
			continue
		}
		last := first
		if len(bounds) == 2 {
			last, err = strconv.Atoi(bounds[1])
			if err != nil || last < first {
				continue
			}
		}
		count += last - first + 1
	}
	if count == 0 {
		return runtime.NumCPU()
	}
	return count
}

func percentile(values []float64, p float64) any {
	if len(values) == 0 {
		return nil
	}
	sort.Float64s(values)
	i := int(math.Ceil(p*float64(len(values)))) - 1
	if i < 0 {
		i = 0
	}
	return values[i]
}

func updateMax(dst *atomic.Int64, value int64) {
	for current := dst.Load(); value > current; current = dst.Load() {
		if dst.CompareAndSwap(current, value) {
			return
		}
	}
}

func overlapNanos(a, b, windowStart, windowEnd time.Time) int64 {
	if a.Before(windowStart) {
		a = windowStart
	}
	if b.After(windowEnd) {
		b = windowEnd
	}
	if !b.After(a) {
		return 0
	}
	return b.Sub(a).Nanoseconds()
}

func main() {
	url := flag.String("url", "http://127.0.0.1:18080", "base URL")
	rate := flag.Int("rate", 500, "offered requests/s")
	sec := flag.Int("seconds", 15, "duration")
	workers := flag.Int("workers", 64, "concurrent workers")
	offset := flag.Int("offset", 0, "request id offset")
	endpoint := flag.String("endpoint", "/work", "request path; use /health to calibrate the generator")
	telemetry := flag.Bool("telemetry", false, "emit diagnostic samples as JSONL on stderr")
	inflightLimit := flag.Int("max-inflight", 0, "experimental open-loop admission limit, 0 leaves it unbounded")
	flag.Parse()
	if *rate <= 0 || *sec <= 0 || *workers < 0 || *inflightLimit < 0 || (*workers > 0 && *inflightLimit > 0) {
		panic("rate and duration must be positive; workers must be nonnegative (0 = open-loop)")
	}
	if !strings.HasPrefix(*endpoint, "/") {
		panic("endpoint must start with /")
	}
	connectionPool := *workers
	if connectionPool == 0 {
		connectionPool = 8192
	}
	transport := &http.Transport{
		MaxIdleConns:        2 * connectionPool,
		MaxIdleConnsPerHost: connectionPool,
		// Keep the open-loop path free from a hidden connection semaphore.
		MaxConnsPerHost: 0,
	}
	client := &http.Client{Timeout: 2 * time.Second, Transport: transport}
	total := *rate * *sec
	var jobs chan job
	if *workers > 0 {
		jobs = make(chan job, *workers)
	}
	observations := make(chan observation, total)
	var failed, dropped, transportFailed, timeoutFailed, statusFailed atomic.Int64
	var started, active, maxActive, queuePeak atomic.Int64
	var offeredAtSample, finishedAtSample, succeededAtSample atomic.Int64
	var admission chan struct{}
	if *inflightLimit > 0 {
		admission = make(chan struct{}, *inflightLimit)
	}
	var workerBusyNanos atomic.Int64
	var wg sync.WaitGroup
	process := func(j job) {
		defer wg.Done()
		if admission != nil {
			defer func() { <-admission }()
		}
		workerStart := time.Now()
		activeNow := active.Add(1)
		started.Add(1)
		updateMax(&maxActive, activeNow)
		target := strings.TrimRight(*url, "/") + *endpoint
		if *endpoint == "/work" {
			target = fmt.Sprintf("%s/work?id=%d", strings.TrimRight(*url, "/"), j.id)
		}
		requestStart := time.Now()
		resp, err := client.Get(target)
		responseMS := float64(time.Since(requestStart).Microseconds()) / 1000
		success := false
		if err != nil {
			failed.Add(1)
			transportFailed.Add(1)
			var ne net.Error
			if errors.As(err, &ne) && ne.Timeout() {
				timeoutFailed.Add(1)
			}
		} else {
			_, bodyErr := io.Copy(io.Discard, resp.Body)
			resp.Body.Close()
			responseMS = float64(time.Since(requestStart).Microseconds()) / 1000
			if bodyErr != nil || resp.StatusCode != http.StatusOK {
				failed.Add(1)
				statusFailed.Add(1)
			} else {
				success = true
			}
		}
		finished := time.Now()
		completedInWindow := !finished.After(windowEnd)
		if *telemetry {
			finishedAtSample.Add(1)
			if success {
				succeededAtSample.Add(1)
			}
		}
		workerBusyNanos.Add(overlapNanos(requestStart, finished, windowStart, windowEnd))
		observations <- observation{
			scheduleLagMS:     float64(j.queuedAt.Sub(j.at).Microseconds()) / 1000,
			queueWaitMS:       float64(workerStart.Sub(j.queuedAt).Microseconds()) / 1000,
			responseMS:        responseMS,
			e2eMS:             float64(finished.Sub(j.at).Microseconds()) / 1000,
			success:           success,
			completedInWindow: completedInWindow,
		}
		active.Add(-1)
	}
	for i := 0; i < *workers; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for j := range jobs {
				wg.Add(1)
				process(j)
			}
		}()
	}

	cpuBefore := cpuUsageUsec()
	start := time.Now()
	sharedStart := clockstamp.MonotonicNS()
	windowStart = start
	windowEnd = start.Add(time.Duration(*sec) * time.Second)
	type stamp struct {
		wall   time.Time
		shared int64
	}
	var windowMarker chan stamp
	if *telemetry {
		windowMarker = make(chan stamp, 1)
		time.AfterFunc(time.Until(windowEnd), func() {
			windowMarker <- stamp{time.Now(), clockstamp.MonotonicNS()}
		})
	}
	var endTelemetry chan struct{}
	var flushed chan struct{}
	if *telemetry {
		endTelemetry, flushed = make(chan struct{}), make(chan struct{})
		go func() {
			defer close(flushed)
			ticker := time.NewTicker(500 * time.Millisecond)
			defer ticker.Stop()
			emit := func() {
				_ = json.NewEncoder(os.Stderr).Encode(map[string]any{
					"unix_ns": time.Now().UnixNano(), "monotonic_ns": time.Since(start).Nanoseconds(),
					"shared_monotonic_ns": clockstamp.MonotonicNS(), "active": active.Load(),
					"offered": offeredAtSample.Load(), "started": started.Load(),
					"completed": finishedAtSample.Load(), "succeeded": succeededAtSample.Load(),
					"failed": failed.Load(), "dropped": dropped.Load(), "goroutines": runtime.NumGoroutine(),
				})
			}
			emit()
			for {
				select {
				case <-ticker.C:
					emit()
				case <-endTelemetry:
					emit()
					return
				}
			}
		}()
	}
	scheduleLag := make([]float64, 0, total)
	var enqueued int64
	for i := 0; i < total; i++ {
		at := start.Add(time.Duration(int64(i) * int64(time.Second) / int64(*rate)))
		if d := time.Until(at); d > 0 {
			time.Sleep(d)
		}
		queuedAt := time.Now()
		if *telemetry {
			offeredAtSample.Add(1)
		}
		scheduleLag = append(scheduleLag, float64(queuedAt.Sub(at).Microseconds())/1000)
		j := job{id: i + *offset, at: at, queuedAt: queuedAt}
		if *workers == 0 {
			if admission != nil {
				select {
				case admission <- struct{}{}:
				default:
					dropped.Add(1)
					continue
				}
			}
			enqueued++
			wg.Add(1)
			go process(j)
		} else {
			select {
			case jobs <- j:
				enqueued++
				updateMax(&queuePeak, int64(len(jobs)))
			default:
				dropped.Add(1)
			}
		}
	}
	scheduleFinished := time.Since(start).Seconds()
	if d := time.Until(windowEnd); d > 0 {
		time.Sleep(d)
	}
	markedEnd := stamp{time.Now(), clockstamp.MonotonicNS()}
	if windowMarker != nil {
		markedEnd = <-windowMarker
	}
	activeAtWindowEnd := active.Load()
	queuedAtWindowEnd := len(jobs)
	cpuAfter := cpuUsageUsec()
	cpuSampleElapsed := time.Since(start).Seconds()
	if jobs != nil {
		close(jobs)
	}
	wg.Wait()
	if *telemetry {
		close(endTelemetry)
		<-flushed
	}
	completionElapsed := time.Since(start).Seconds()
	transport.CloseIdleConnections()

	close(observations)
	allQueueWait := make([]float64, 0, enqueued)
	allResponse := make([]float64, 0, enqueued)
	successE2E := make([]float64, 0, enqueued)
	var completedInWindow int64
	for o := range observations {
		allQueueWait = append(allQueueWait, o.queueWaitMS)
		allResponse = append(allResponse, o.responseMS)
		if o.success {
			successE2E = append(successE2E, o.e2eMS)
			if o.completedInWindow {
				completedInWindow++
			}
		}
	}

	var cpuUsed any
	var cpuCores any
	var cpuUtilization any
	capacity := cpuCapacity()
	if cpuBefore >= 0 && cpuAfter >= cpuBefore && *sec > 0 {
		used := cpuAfter - cpuBefore
		denominator := float64(*sec)
		if *telemetry {
			denominator = cpuSampleElapsed
		}
		cores := float64(used) / 1e6 / denominator
		cpuUsed = used
		cpuCores = cores
		cpuUtilization = cores / float64(capacity) * 100
	}
	var workerBusyPct any
	if *workers > 0 {
		workerBusyPct = 100 * float64(workerBusyNanos.Load()) / float64(*workers) / (float64(*sec) * 1e9)
	}
	meanInflight := float64(workerBusyNanos.Load()) / 1e9 / float64(*sec)

	json.NewEncoder(os.Stdout).Encode(map[string]any{
		"endpoint": *endpoint, "workers": *workers, "mode": map[bool]string{true: "open_loop", false: "bounded_workers"}[*workers == 0], "offered": total, "enqueued": enqueued,
		"started": started.Load(), "successful": len(successE2E), "successful_in_window": completedInWindow, "failed": failed.Load(),
		"dropped": dropped.Load(), "transport_failures": transportFailed.Load(),
		"timeout_failures": timeoutFailed.Load(), "http_or_body_failures": statusFailed.Load(),
		"active_workers_at_window_end": activeAtWindowEnd,
		"max_active_workers":           maxActive.Load(), "max_inflight_requests": maxActive.Load(),
		"queue_capacity": cap(jobs), "queue_peak": queuePeak.Load(), "queued_at_window_end": queuedAtWindowEnd,
		"load_window_s": *sec, "completion_elapsed_s": completionElapsed,
		"elapsed_s": completionElapsed, "goodput_rps": float64(completedInWindow) / float64(*sec),
		"window_start_unix_ns": start.UnixNano(), "window_end_unix_ns": markedEnd.wall.UnixNano(),
		"window_start_shared_mono_ns": sharedStart, "window_end_shared_mono_ns": markedEnd.shared,
		"nominal_end_unix_ns": windowEnd.UnixNano(), "window_end_marker_elapsed_s": markedEnd.wall.Sub(start).Seconds(),
		"cpu_sample_elapsed_s": cpuSampleElapsed, "schedule_finished_elapsed_s": scheduleFinished,
		"max_inflight_limit": *inflightLimit,
		"p50_ms":             percentile(successE2E, .50), "p95_ms": percentile(successE2E, .95),
		"p99_ms":              percentile(successE2E, .99),
		"queue_wait_p50_ms":   percentile(allQueueWait, .50),
		"queue_wait_p95_ms":   percentile(allQueueWait, .95),
		"queue_wait_p99_ms":   percentile(allQueueWait, .99),
		"response_p50_ms":     percentile(allResponse, .50),
		"response_p95_ms":     percentile(allResponse, .95),
		"response_p99_ms":     percentile(allResponse, .99),
		"schedule_lag_p99_ms": percentile(scheduleLag, .99),
		"worker_busy_pct":     workerBusyPct, "mean_inflight_requests": meanInflight,
		"error_fraction": float64(failed.Load()+dropped.Load()) / float64(total),
		"cpu_usage_usec": cpuUsed, "cpu_cores": cpuCores, "cpu_capacity": capacity,
		"cpu_utilization_pct": cpuUtilization,
	})
}

var windowStart, windowEnd time.Time
