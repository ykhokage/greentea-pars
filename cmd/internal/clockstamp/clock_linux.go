//go:build linux

// Package clockstamp reads the VM's shared monotonic clock.
package clockstamp

import (
	"syscall"
	"unsafe"
)

func MonotonicNS() int64 {
	const clockMonotonic = 1
	var t syscall.Timespec
	_, _, errno := syscall.Syscall(syscall.SYS_CLOCK_GETTIME, clockMonotonic, uintptr(unsafe.Pointer(&t)), 0)
	if errno != 0 {
		return 0
	}
	return t.Nano()
}
