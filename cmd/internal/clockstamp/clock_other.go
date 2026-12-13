//go:build !linux

package clockstamp

func MonotonicNS() int64 { return 0 }
