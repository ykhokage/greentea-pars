package main

import (
	"encoding/json"
	"fmt"
	"log"
	"net"
	"net/http"
	"os"
	"runtime"
	"runtime/metrics"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"
	"unsafe"

	"greentea-pilot/cmd/internal/clockstamp"
)

// Both object layouts occupy 64 bytes on amd64. References stay inside a batch.
type linked struct {
	P [4]*linked
	V [4]uint64
}
type scalar struct{ V [8]uint64 }

// Separate layouts: 64 bytes on amd64, with one and two pointer fields.
type sparseObject struct {
	P [1]*sparseObject
	V [7]uint64
}
type balancedObject struct {
	P [2]*balancedObject
	V [6]uint64
}
type slot struct {
	mu    sync.Mutex
	value any
}

var store []slot
var profile string
var count int
var pointerCount int
var processStart = time.Now()
var diagnostics = os.Getenv("PARS_DIAGNOSTICS") == "1"
var received, finished atomic.Uint64
var connections atomic.Int64

func envInt(name string, fallback int) int {
	v, e := strconv.Atoi(os.Getenv(name))
	if e == nil && v > 0 {
		return v
	}
	return fallback
}
func alloc(id uint64) any {
	if profile == "sparse" {
		a := make([]*sparseObject, count)
		for i := range a {
			a[i] = &sparseObject{V: [7]uint64{id, uint64(i), id ^ uint64(i), 1}}
		}
		for i, p := range a {
			p.P[0] = a[(i+1)%count]
		}
		return a
	}
	if profile == "balanced" {
		a := make([]*balancedObject, count)
		for i := range a {
			a[i] = &balancedObject{V: [6]uint64{id, uint64(i), id ^ uint64(i), 1}}
		}
		for i, p := range a {
			for j := range p.P {
				p.P[j] = a[(i+j+1)%count]
			}
		}
		return a
	}
	if profile == "linked" || profile == "dense" {
		a := make([]*linked, count)
		for i := range a {
			a[i] = &linked{V: [4]uint64{id, uint64(i), id ^ uint64(i), 1}}
		}
		for i, p := range a {
			for j := 0; j < pointerCount; j++ {
				target := i + j + 1
				if profile == "dense" {
					target = i*17 + j*97 + 1
				}
				p.P[j] = a[target%count]
			}
		}
		return a
	}
	a := make([]*scalar, count)
	for i := range a {
		a[i] = &scalar{V: [8]uint64{id, uint64(i), id ^ uint64(i), 1, uint64(i + 1), uint64(i + 2), uint64(i + 3), uint64(i + 4)}}
	}
	return a
}
func cgroup(name string) any {
	b, e := os.ReadFile("/sys/fs/cgroup/" + name)
	if e != nil {
		return nil
	}
	s := strings.TrimSpace(string(b))
	if v, e := strconv.ParseUint(s, 10, 64); e == nil {
		return v
	}
	m := map[string]uint64{}
	for _, l := range strings.Split(s, "\n") {
		f := strings.Fields(l)
		if len(f) == 2 {
			if v, e := strconv.ParseUint(f[1], 10, 64); e == nil {
				m[f[0]] = v
			}
		}
	}
	if len(m) > 0 {
		return m
	}
	return s
}
func runtimeStats() map[string]any {
	keys := []string{"/gc/heap/live:bytes", "/gc/heap/allocs:bytes", "/gc/heap/allocs:objects", "/gc/scan/heap:bytes", "/gc/cycles/total:gc-cycles", "/cpu/classes/gc/total:cpu-seconds", "/cpu/classes/gc/mark/assist:cpu-seconds", "/gc/gomemlimit:bytes", "/memory/classes/total:bytes", "/memory/classes/heap/released:bytes", "/sched/gomaxprocs:threads"}
	if diagnostics {
		keys = append(keys, "/gc/heap/goal:bytes", "/cpu/classes/total:cpu-seconds", "/cpu/classes/idle:cpu-seconds", "/memory/classes/heap/objects:bytes", "/memory/classes/heap/stacks:bytes", "/sched/goroutines:goroutines")
	}
	samples := make([]metrics.Sample, len(keys))
	for i, k := range keys {
		samples[i].Name = k
	}
	metrics.Read(samples)
	m := map[string]any{"go": runtime.Version(), "profile": profile, "objects_per_request": count, "retained_batches": len(store), "object_bytes": unsafe.Sizeof(linked{}), "scalar_bytes": unsafe.Sizeof(scalar{})}
	for _, s := range samples {
		switch s.Value.Kind() {
		case metrics.KindUint64:
			m[s.Name] = s.Value.Uint64()
		case metrics.KindFloat64:
			m[s.Name] = s.Value.Float64()
		}
	}
	if diagnostics {
		now := time.Now()
		m["unix_ns"] = now.UnixNano()
		m["monotonic_ns"] = now.Sub(processStart).Nanoseconds()
		m["shared_monotonic_ns"] = clockstamp.MonotonicNS()
	}
	return m
}
func stats(w http.ResponseWriter, _ *http.Request) {
	m := runtimeStats()
	for _, k := range []string{"cpu.stat", "cpu.max", "memory.current", "memory.peak", "memory.max", "memory.events"} {
		m[k] = cgroup(k)
	}
	w.Header().Set("Content-Type", "application/json")
	json.NewEncoder(w).Encode(m)
}
func telemetry(w http.ResponseWriter, _ *http.Request) {
	m := runtimeStats()
	m["requests_completed"] = finished.Load()
	m["requests_started"] = received.Load()
	m["connections"] = connections.Load()
	w.Header().Set("Content-Type", "application/json")
	json.NewEncoder(w).Encode(m)
}
func main() {
	profile = os.Getenv("PROFILE")
	if profile == "" {
		profile = "linked"
	}
	switch profile {
	case "scalar":
		pointerCount = 0
	case "sparse":
		pointerCount = 1
	case "balanced":
		pointerCount = 2
	case "linked", "dense":
		pointerCount = 4
	default:
		log.Fatal("PROFILE must be scalar, sparse, balanced, linked, or dense")
	}
	count = envInt("OBJECTS", 512)
	store = make([]slot, envInt("RETAIN", 512))
	if unsafe.Sizeof(linked{}) != 64 || unsafe.Sizeof(scalar{}) != 64 || unsafe.Sizeof(sparseObject{}) != 64 || unsafe.Sizeof(balancedObject{}) != 64 {
		log.Fatal("object sizes differ; use 64-bit platform")
	}
	for i := range store {
		store[i].value = alloc(uint64(i))
	}
	runtime.GC()
	http.HandleFunc("/health", func(w http.ResponseWriter, r *http.Request) { fmt.Fprint(w, "ok") })
	http.HandleFunc("/stats", stats)
	if diagnostics {
		http.HandleFunc("/telemetry", telemetry)
	}
	http.HandleFunc("/work", func(w http.ResponseWriter, r *http.Request) {
		if diagnostics {
			received.Add(1)
			defer finished.Add(1)
		}
		id, e := strconv.ParseUint(r.URL.Query().Get("id"), 10, 64)
		if e != nil {
			http.Error(w, "id", 400)
			return
		}
		v := alloc(id)
		s := &store[id%uint64(len(store))]
		s.mu.Lock()
		s.value = v
		s.mu.Unlock()
		fmt.Fprint(w, "ok")
	})
	port := os.Getenv("PORT")
	if port == "" {
		port = "8080"
	}
	server := &http.Server{Addr: ":" + port}
	if diagnostics {
		server.ConnState = func(_ net.Conn, state http.ConnState) {
			switch state {
			case http.StateNew:
				connections.Add(1)
			case http.StateClosed, http.StateHijacked:
				connections.Add(-1)
			}
		}
	}
	log.Fatal(server.ListenAndServe())
}
