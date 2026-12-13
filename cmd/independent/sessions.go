package main

import (
	"encoding/json"
	"fmt"
	"net/http"
	"sync"
	"time"
)

const sessionCount = 32768
const sessionTTL = 45 * time.Second

type sessionRecord struct {
	ID       string   `json:"session"`
	User     string   `json:"user"`
	Scopes   []string `json:"scopes"`
	Expires  int64    `json:"expires_unix"`
	Revision uint64   `json:"revision"`
}

var sessionShards [64]struct {
	mu      sync.RWMutex
	records map[uint64]sessionRecord
}

func buildSessions() {
	now := time.Now().Unix()
	for i := range sessionShards {
		sessionShards[i].records = make(map[uint64]sessionRecord, sessionCount/len(sessionShards))
	}
	for i := uint64(0); i < sessionCount; i++ {
		shard := &sessionShards[i%uint64(len(sessionShards))]
		shard.records[i] = sessionRecord{ID: fmt.Sprintf("session-%05d", i), User: fmt.Sprintf("user-%04d", i%8192),
			Scopes: []string{"read", [...]string{"mobile", "web", "service"}[i%3]}, Expires: now + int64(1+i%45)}
	}
}

func sessionWork(w http.ResponseWriter, id uint64) {
	key := (id * 40503) % sessionCount
	shard := &sessionShards[key%uint64(len(sessionShards))]
	now := time.Now().Unix()
	var record sessionRecord
	if id%10 < 3 {
		shard.mu.Lock()
		record = shard.records[key]
		record.Revision++
		record.Expires = now + int64(sessionTTL/time.Second)
		shard.records[key] = record
		shard.mu.Unlock()
	} else {
		shard.mu.RLock()
		record = shard.records[key]
		shard.mu.RUnlock()
	}
	w.Header().Set("Content-Type", "application/json")
	_ = json.NewEncoder(w).Encode(struct {
		Session sessionRecord `json:"session"`
		Active  bool          `json:"active"`
	}{record, record.Expires > now})
}
