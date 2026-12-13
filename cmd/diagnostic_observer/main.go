// Collect the target container's telemetry from outside its resource cgroup.
package main

import (
	"encoding/json"
	"flag"
	"fmt"
	"net/http"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"time"

	"greentea-pilot/cmd/internal/clockstamp"
)

func readNumbers(path string) map[string]uint64 {
	data, err := os.ReadFile(path)
	if err != nil {
		return nil
	}
	values := make(map[string]uint64)
	for _, line := range strings.Split(string(data), "\n") {
		fields := strings.Fields(line)
		if len(fields) == 2 {
			if value, err := strconv.ParseUint(fields[1], 10, 64); err == nil {
				values[fields[0]] = value
			}
		}
	}
	return values
}

func main() {
	id := flag.String("id", "", "Docker container ID")
	url := flag.String("url", "", "target telemetry URL")
	flag.Parse()
	if len(*id) != 64 || strings.ContainsAny(*id, "/\\") || *url == "" {
		panic("a full Docker container ID and telemetry URL are required")
	}
	paths := []string{
		filepath.Join("/cg/docker", *id),
		filepath.Join("/cg/system.slice", "docker-"+*id+".scope"),
	}
	root := ""
	for _, path := range paths {
		if _, err := os.Stat(filepath.Join(path, "memory.current")); err == nil {
			root = path
			break
		}
	}
	if root == "" {
		fmt.Fprintln(os.Stderr, "unable to locate target Docker cgroup")
		os.Exit(1)
	}
	client := &http.Client{Timeout: 100 * time.Millisecond}
	out := json.NewEncoder(os.Stdout)
	ticker := time.NewTicker(500 * time.Millisecond)
	start := time.Now()
	defer ticker.Stop()
	for {
		now := time.Now()
		sample := map[string]any{"unix_ns": now.UnixNano(), "monotonic_ns": now.Sub(start).Nanoseconds(),
			"shared_monotonic_ns": clockstamp.MonotonicNS(), "cgroup_path": root}
		for _, name := range []string{"memory.current", "memory.peak", "memory.max", "pids.current"} {
			if data, err := os.ReadFile(filepath.Join(root, name)); err == nil {
				if value, err := strconv.ParseUint(strings.TrimSpace(string(data)), 10, 64); err == nil {
					sample[name] = value
				}
			}
		}
		for _, name := range []string{"memory.stat", "memory.events", "cpu.stat"} {
			sample[name] = readNumbers(filepath.Join(root, name))
		}
		if response, err := client.Get(*url); err == nil {
			var runtime map[string]any
			decoder := json.NewDecoder(response.Body)
			decoder.UseNumber()
			if response.StatusCode == http.StatusOK && decoder.Decode(&runtime) == nil {
				sample["runtime"] = runtime
			}
			response.Body.Close()
		}
		if err := out.Encode(sample); err != nil {
			return
		}
		<-ticker.C
	}
}
