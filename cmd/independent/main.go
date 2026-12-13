// Independent in-memory product catalog API used only for external validation.
// It has a request path and object model distinct from the synthetic allocator.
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
	"sync/atomic"
	"time"

	"greentea-pilot/cmd/internal/clockstamp"
)

type seller struct {
	ID       uint64
	Name     string
	Region   string
	Verified bool
}
type product struct {
	ID         uint64
	Name       string
	PriceCents int64
	Seller     *seller
	Categories []string
	Attributes map[string]string
	Related    []*product
}
type result struct {
	ID         uint64            `json:"id"`
	Name       string            `json:"name"`
	PriceCents int64             `json:"price_cents"`
	Seller     string            `json:"seller"`
	Attributes map[string]string `json:"attributes"`
}

var catalog []*product
var byCategory map[string][]*product
var profile = "catalog"
var activeConn, startedRequests, finishedRequests atomic.Int64
var diagnostics = os.Getenv("PARS_DIAGNOSTICS") == "1"
var processStart = time.Now()
var kv map[string]*kvEntry
var orders map[uint64]*order

type kvEntry struct {
	Key     string
	Value   []byte
	Counter uint64
	Next    *kvEntry
	Tags    map[string]string
}
type lineItem struct {
	SKU      *product
	Quantity int64
}
type order struct {
	ID       uint64
	Customer *seller
	Lines    []*lineItem
	Metadata map[string]string
}

func envInt(name string, fallback int) int {
	v, err := strconv.Atoi(os.Getenv(name))
	if err != nil || v <= 0 {
		return fallback
	}
	return v
}

func buildCatalog(n int) {
	catalog = make([]*product, n)
	byCategory = map[string][]*product{"books": {}, "home": {}, "outdoor": {}, "toys": {}}
	regions := []string{"north", "south", "east", "west"}
	categories := []string{"books", "home", "outdoor", "toys"}
	for i := 0; i < n; i++ {
		s := &seller{ID: uint64(i % 128), Name: fmt.Sprintf("seller-%03d", i%128), Region: regions[i%len(regions)], Verified: i%3 != 0}
		p := &product{
			ID: uint64(i), Name: fmt.Sprintf("product-%06d", i), PriceCents: int64(299 + (i*37)%25000), Seller: s,
			Categories: []string{categories[i%4], categories[(i+1)%4]},
			Attributes: map[string]string{"color": regions[i%4], "material": []string{"wood", "steel", "cotton", "plastic"}[i%4], "condition": "new"},
		}
		catalog[i] = p
		for _, c := range p.Categories {
			byCategory[c] = append(byCategory[c], p)
		}
	}
	// Retain a graph edge for a subset of records, as real catalog relations do.
	for i, p := range catalog {
		if i%3 == 0 {
			p.Related = []*product{catalog[(i+17)%n], catalog[(i+101)%n]}
		}
	}
}

func cgroup(name string) any {
	b, err := os.ReadFile("/sys/fs/cgroup/" + name)
	if err != nil {
		return nil
	}
	s := strings.TrimSpace(string(b))
	if v, err := strconv.ParseUint(s, 10, 64); err == nil {
		return v
	}
	m := map[string]uint64{}
	for _, line := range strings.Split(s, "\n") {
		f := strings.Fields(line)
		if len(f) == 2 {
			if v, err := strconv.ParseUint(f[1], 10, 64); err == nil {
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
	keys := []string{"/gc/heap/live:bytes", "/gc/heap/goal:bytes", "/gc/heap/allocs:bytes", "/gc/heap/allocs:objects", "/gc/scan/heap:bytes", "/gc/cycles/total:gc-cycles", "/cpu/classes/total:cpu-seconds", "/cpu/classes/idle:cpu-seconds", "/cpu/classes/gc/total:cpu-seconds", "/cpu/classes/gc/mark/assist:cpu-seconds", "/gc/gomemlimit:bytes", "/memory/classes/total:bytes", "/memory/classes/heap/released:bytes", "/memory/classes/heap/objects:bytes", "/memory/classes/heap/stacks:bytes", "/memory/classes/os-stacks:bytes", "/sched/gomaxprocs:threads", "/sched/goroutines:goroutines"}
	samples := make([]metrics.Sample, len(keys))
	for i, key := range keys {
		samples[i].Name = key
	}
	metrics.Read(samples)
	m := map[string]any{"go": runtime.Version(), "profile": profile, "catalog_products": len(catalog), "categories": len(byCategory)}
	for _, s := range samples {
		switch s.Value.Kind() {
		case metrics.KindUint64:
			m[s.Name] = s.Value.Uint64()
		case metrics.KindFloat64:
			m[s.Name] = s.Value.Float64()
		}
	}
	now := time.Now()
	m["unix_ns"] = now.UnixNano()
	m["monotonic_ns"] = now.Sub(processStart).Nanoseconds()
	m["shared_monotonic_ns"] = clockstamp.MonotonicNS()
	return m
}

func stats(w http.ResponseWriter, _ *http.Request) {
	m := runtimeStats()
	for _, key := range []string{"cpu.stat", "cpu.max", "memory.current", "memory.peak", "memory.max", "memory.events"} {
		m[key] = cgroup(key)
	}
	w.Header().Set("Content-Type", "application/json")
	_ = json.NewEncoder(w).Encode(m)
}

func telemetry(w http.ResponseWriter, _ *http.Request) {
	m := runtimeStats()
	m["connections"] = activeConn.Load()
	m["requests_completed"] = finishedRequests.Load()
	m["requests_started"] = startedRequests.Load()
	w.Header().Set("Content-Type", "application/json")
	_ = json.NewEncoder(w).Encode(m)
}

func work(w http.ResponseWriter, r *http.Request) {
	id, err := strconv.ParseUint(r.URL.Query().Get("id"), 10, 64)
	if err != nil {
		http.Error(w, "id", http.StatusBadRequest)
		return
	}
	if profile == "sessions" {
		sessionWork(w, id)
		return
	}
	if profile == "reports" {
		type bucket struct {
			Region     string `json:"region"`
			Products   int    `json:"products"`
			TotalCents int64  `json:"total_cents"`
		}
		var groups [4]bucket
		position := int(id % uint64(len(catalog)))
		for i := 0; i < 96; i++ {
			p := catalog[(position+i*37)%len(catalog)]
			if p.Seller.Verified {
				g := &groups[p.Seller.ID%4]
				g.Region = p.Seller.Region
				g.Products++
				g.TotalCents += p.PriceCents
			}
		}
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(groups)
		return
	}
	if profile == "kv" {
		key := fmt.Sprintf("key-%06d", id%uint64(len(kv)))
		entry := kv[key]
		counter := atomic.AddUint64(&entry.Counter, 1)
		answer := struct {
			Key     string            `json:"key"`
			Value   []byte            `json:"value"`
			Counter uint64            `json:"counter"`
			Tags    map[string]string `json:"tags"`
		}{key, entry.Value, counter, entry.Tags}
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(answer)
		return
	}
	if profile == "orders" {
		o := orders[id%uint64(len(orders))]
		var total int64
		for _, item := range o.Lines {
			total += item.SKU.PriceCents * item.Quantity
		}
		answer := struct {
			ID       uint64            `json:"id"`
			Region   string            `json:"region"`
			Total    int64             `json:"total_cents"`
			Metadata map[string]string `json:"metadata"`
		}{o.ID, o.Customer.Region, total, o.Metadata}
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(answer)
		return
	}
	category := []string{"books", "home", "outdoor", "toys"}[id%4]
	items := byCategory[category]
	limit := 48
	if len(items) < limit {
		limit = len(items)
	}
	results := make([]result, 0, 6)
	// Product lookup, filtering, projection and JSON encoding form the independent request path.
	start := int(id % uint64(len(items)))
	for k := 0; k < limit; k++ {
		p := items[(start+k)%len(items)]
		if p.Seller.Verified && p.PriceCents < 18000 && len(results) < 6 {
			results = append(results, result{ID: p.ID, Name: p.Name, PriceCents: p.PriceCents, Seller: p.Seller.Name, Attributes: p.Attributes})
		}
	}
	w.Header().Set("Content-Type", "application/json")
	_ = json.NewEncoder(w).Encode(results)
}

func main() {
	profile = os.Getenv("APP")
	if profile == "" {
		profile = "catalog"
	}
	// Keep the preloaded graph large enough to expose pointer scanning, but bounded.
	n := envInt("OBJECTS", 512) * envInt("RETAIN", 512) / 8
	if n < 4096 {
		n = 4096
	}
	if profile == "catalog" || profile == "orders" || profile == "reports" {
		buildCatalog(n)
	}
	if profile == "kv" {
		kv = make(map[string]*kvEntry, n)
		for i := 0; i < n; i++ {
			key := fmt.Sprintf("key-%06d", i)
			kv[key] = &kvEntry{Key: key, Value: []byte{byte(i), 1, 2, 3, 4, 5, 6, 7}, Tags: map[string]string{"tenant": fmt.Sprint(i % 64), "region": "west"}}
		}
	} else if profile == "orders" {
		orders = make(map[uint64]*order, n/4)
		for i := 0; i < n/4; i++ {
			o := &order{ID: uint64(i), Customer: &seller{ID: uint64(i % 128), Name: fmt.Sprintf("customer-%03d", i%128), Region: "west"}, Metadata: map[string]string{"state": "open", "channel": "web"}}
			for j := 0; j < 4; j++ {
				o.Lines = append(o.Lines, &lineItem{SKU: catalog[(i*4+j)%len(catalog)], Quantity: int64(j + 1)})
			}
			orders[o.ID] = o
		}
	} else if profile == "sessions" {
		buildSessions()
	} else if profile != "catalog" && profile != "reports" {
		log.Fatalf("APP must be catalog, kv, orders, reports, or sessions")
	}
	runtime.GC()
	http.HandleFunc("/health", func(w http.ResponseWriter, _ *http.Request) { fmt.Fprint(w, "ok") })
	http.HandleFunc("/stats", stats)
	if diagnostics {
		http.HandleFunc("/telemetry", telemetry)
		http.HandleFunc("/work", func(w http.ResponseWriter, r *http.Request) {
			startedRequests.Add(1)
			defer finishedRequests.Add(1)
			work(w, r)
		})
	} else {
		http.HandleFunc("/work", work)
	}
	port := os.Getenv("PORT")
	if port == "" {
		port = "8080"
	}
	server := &http.Server{Addr: ":" + port}
	if diagnostics {
		server.ConnState = func(_ net.Conn, state http.ConnState) {
			switch state {
			case http.StateNew:
				activeConn.Add(1)
			case http.StateClosed, http.StateHijacked:
				activeConn.Add(-1)
			}
		}
	}
	log.Fatal(server.ListenAndServe())
}
