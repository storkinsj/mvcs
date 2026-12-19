// The workload runs under crun, an OCI runtime. This file writes its configuration.
package main

import (
	"encoding/json"
	"os"
	"path/filepath"
)

const bundleDir = "/bundle"

type user struct {
	UID    int      `json:"uid"`
	GID    int      `json:"gid"`
	Groups []int    `json:"additionalGids"`
	Env    []string `json:"env"`
	Cwd    string   `json:"cwd"`
}

type obj = map[string]any

// Docker's default capabilities without MKNOD. Nothing here allows joining another network
// namespace (SYS_ADMIN), configuring interfaces (NET_ADMIN) or raw device access (SYS_RAWIO).
var capabilities = []string{"CAP_AUDIT_WRITE", "CAP_CHOWN", "CAP_DAC_OVERRIDE", "CAP_FOWNER",
	"CAP_FSETID", "CAP_KILL", "CAP_NET_BIND_SERVICE", "CAP_NET_RAW", "CAP_SETFCAP", "CAP_SETGID",
	"CAP_SETPCAP", "CAP_SETUID", "CAP_SYS_CHROOT"}

// ociConfig describes the container. There is deliberately no network namespace: the workload uses
// the network of PID 1, which never holds the storage card (see storage.go).
func ociConfig(c config, u user) obj {
	caps := obj{"bounding": capabilities}
	if u.UID == 0 {
		caps["effective"], caps["permitted"] = capabilities, capabilities
	}
	mnt := func(dst, typ, src string, opts ...string) obj {
		return obj{"destination": dst, "type": typ, "source": src, "options": opts}
	}
	mounts := []obj{
		mnt("/proc", "proc", "proc"),
		mnt("/dev", "tmpfs", "tmpfs", "nosuid", "strictatime", "mode=755", "size=65536k"),
		mnt("/dev/pts", "devpts", "devpts", "nosuid", "noexec", "newinstance", "ptmxmode=0666", "mode=0620", "gid=5"),
		mnt("/dev/shm", "tmpfs", "shm", "nosuid", "noexec", "nodev", "mode=1777"),
		mnt("/dev/mqueue", "mqueue", "mqueue", "nosuid", "noexec", "nodev"),
		mnt("/sys", "sysfs", "sysfs", "nosuid", "noexec", "nodev", "ro"),
		mnt("/sys/fs/cgroup", "cgroup", "cgroup", "nosuid", "noexec", "nodev", "ro"),
	}
	for _, v := range c.Volumes { // sorted: parents before children
		mounts = append(mounts, mnt(v, "bind", filepath.Join(dataDir, storeName(v)), "bind"))
	}
	devices := []obj{{"allow": false, "access": "rwm"}}
	for _, d := range [][2]int{{1, 3}, {1, 5}, {1, 7}, {1, 8}, {1, 9}, {5, 0}, {5, 1}, {5, 2}} {
		devices = append(devices, obj{"allow": true, "type": "c", "major": d[0], "minor": d[1], "access": "rwm"})
	}
	devices = append(devices, obj{"allow": true, "type": "c", "major": 136, "access": "rwm"})
	hostname := c.Hostname
	if hostname == "" {
		hostname = "container"
	}
	return obj{
		"ociVersion": "1.0.2",
		"hostname":   hostname,
		"root":       obj{"path": newRoot},
		"process": obj{
			"user":         obj{"uid": u.UID, "gid": u.GID, "additionalGids": u.Groups},
			"args":         c.Args,
			"env":          u.Env,
			"cwd":          u.Cwd,
			"capabilities": caps,
		},
		"mounts": mounts,
		"linux": obj{
			"namespaces": []obj{{"type": "pid"}, {"type": "mount"}, {"type": "ipc"}, {"type": "uts"}, {"type": "cgroup"}},
			"resources":  obj{"devices": devices},
			"maskedPaths": []string{"/proc/acpi", "/proc/asound", "/proc/kcore", "/proc/keys", "/proc/latency_stats",
				"/proc/sched_debug", "/proc/scsi", "/proc/timer_list", "/proc/timer_stats", "/sys/firmware"},
			"readonlyPaths": []string{"/proc/bus", "/proc/fs", "/proc/irq", "/proc/sys", "/proc/sysrq-trigger"},
		},
	}
}

func writeBundle(c config, u user) error {
	b, err := json.Marshal(ociConfig(c, u))
	if err != nil {
		return err
	}
	if err := os.MkdirAll(bundleDir, 0o700); err != nil {
		return err
	}
	return os.WriteFile(filepath.Join(bundleDir, "config.json"), b, 0o600)
}
