// ctr-init is PID 1 of a container microVM. It lives in the initramfs, never in the image.
//
// It assembles the root filesystem and volumes, prepares them from inside the image's root, runs
// the entrypoint as an OCI container with crun, turns the power button into the image's stop
// signal, and powers off when the container exits.
package main

import (
	"encoding/base64"
	"encoding/binary"
	"encoding/json"
	"fmt"
	"io"
	"io/fs"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"syscall"
	"time"
	"unsafe"
)

const (
	configPath = "/sys/firmware/qemu_fw_cfg/by_name/opt/ctr/config/raw"
	newRoot    = "/newroot"
	dataDir    = "/data"      // the data disk or NFS export; outside the container's root
	stageDir   = "/.ctr-data" // where the preparation step sees dataDir
	prepareEnv = "CTR_INIT_PREPARE"
	crun       = "/crun"
	container  = "ctr"
)

type config struct {
	Args         []string `json:"args"`
	Env          []string `json:"env"`
	Workdir      string   `json:"workdir"`
	User         string   `json:"user"`
	Volumes      []string `json:"volumes"` // the only paths that survive a restart
	Storage      *storage `json:"storage"` // if set, volumes live on NFS instead of a data disk
	Hostname     string   `json:"hostname"`
	StopSignal   string   `json:"stop_signal"`
	StopTimeout  int      `json:"stop_timeout"`
	Restart      string   `json:"restart"`       // "no" (default), "on-failure" or "always": what to do when the container exits by itself
	RestartDelay int      `json:"restart_delay"` // seconds to wait before restarting (default 5)
	ExecToken    string   `json:"exec_token"`    // if set, pve-ctr exec may run commands in the container over vsock
}

// restartPolicy says whether the VM starts over (a guest reboot) instead of powering off. A stop that was asked for (the power
// button, which is what "qm shutdown" sends) never restarts. "on-failure" restarts when the container did not end with status 0, or
// when it could not even be started (a storage server that is down, say); "always" restarts on any exit.
func restartPolicy(policy string, failed, stopped bool) bool {
	if stopped {
		return false
	}
	switch policy {
	case "always":
		return true
	case "on-failure":
		return failed
	}
	return false
}

// powerButton gets a value for every press of the power button ("qm shutdown"). It is watched from early in the boot, and a press
// that comes before the container runs waits here, so it is not lost (a container that keeps crashing must still be stoppable).
var powerButton = make(chan struct{}, 1)

// restart is what stage1 and run leave behind for main.
var restart struct {
	failed  bool
	stopped bool
}

func logf(format string, a ...any) { fmt.Printf("ctr-init: "+format+"\n", a...) }

func main() {
	if js := os.Getenv(prepareEnv); js != "" {
		if err := prepare(js); err != nil {
			logf("%v", err)
			os.Exit(127)
		}
		return
	}
	again := false
	if err := stage1(); err != nil {
		logf("%v", err)
		restart.failed = true // a failure before the container started counts too
	}
	c, _, cerr := readConfig() // /sys stays mounted; if the config cannot be read there is no policy to follow
	if cerr == nil {
		again = restartPolicy(c.Restart, restart.failed, restart.stopped)
	}
	if again {
		delay := time.Duration(c.RestartDelay) * time.Second
		if delay <= 0 {
			delay = 5 * time.Second
		}
		logf("restart policy %q: starting over in %s", c.Restart, delay)
		if pressed := waitOrPowerButton(delay); pressed {
			logf("power button during the delay: staying off")
			again = false
		}
	}
	syscall.Sync()
	if again {
		_ = syscall.Reboot(syscall.LINUX_REBOOT_CMD_RESTART)
	}
	_ = syscall.Reboot(syscall.LINUX_REBOOT_CMD_POWER_OFF)
}

// waitOrPowerButton waits d, or returns true as soon as the power button is pressed.
func waitOrPowerButton(d time.Duration) bool {
	select {
	case <-powerButton:
		return true
	case <-time.After(d):
		return false
	}
}

func mount(src, dst, fstype string, flags uintptr, data string) error {
	if err := os.MkdirAll(dst, 0o755); err != nil {
		return err
	}
	if err := syscall.Mount(src, dst, fstype, flags, data); err != nil {
		return fmt.Errorf("mount %s on %s: %w", src, dst, err)
	}
	return nil
}

func waitFor(path string) error {
	for i := 0; i < 100; i++ {
		if _, err := os.Stat(path); err == nil {
			return nil
		}
		time.Sleep(50 * time.Millisecond)
	}
	return fmt.Errorf("%s did not appear", path)
}

func readConfig() (config, string, error) {
	var c config
	raw, err := os.ReadFile(configPath)
	if err != nil {
		return c, "", fmt.Errorf("no config from host: %w", err)
	}
	js, err := base64.StdEncoding.DecodeString(strings.TrimSpace(string(raw)))
	if err != nil {
		return c, "", fmt.Errorf("config is not base64: %w", err)
	}
	if err := json.Unmarshal(js, &c); err != nil {
		return c, "", fmt.Errorf("config: %w", err)
	}
	sort.Strings(c.Volumes) // parents before children
	if len(c.Args) == 0 {
		return c, "", fmt.Errorf("config has no command")
	}
	return c, string(js), nil
}

// leaveInitramfs moves PID 1 onto a tmpfs: crun needs pivot_root, which cannot leave an initramfs.
func leaveInitramfs() error {
	if err := mount("tmpfs", "/sysroot", "tmpfs", 0, "mode=755"); err != nil {
		return err
	}
	if err := copyFile(crun, "/sysroot"+crun); err != nil {
		return err
	}
	if err := os.Chmod("/sysroot"+crun, 0o755); err != nil {
		return err
	}
	_ = os.Remove(crun) // free the initramfs copy
	if err := os.Chdir("/sysroot"); err != nil {
		return err
	}
	if err := syscall.Mount(".", "/", "", syscall.MS_MOVE, ""); err != nil {
		return fmt.Errorf("leave initramfs: %w", err)
	}
	if err := syscall.Chroot("."); err != nil {
		return err
	}
	return os.Chdir("/")
}

func stage1() error {
	if err := leaveInitramfs(); err != nil {
		return err
	}
	for _, m := range [][3]string{{"proc", "/proc", "proc"}, {"sysfs", "/sys", "sysfs"}, {"devtmpfs", "/dev", "devtmpfs"}, {"cgroup2", "/sys/fs/cgroup", "cgroup2"}} {
		if err := mount(m[0], m[1], m[2], 0, ""); err != nil && !strings.Contains(err.Error(), "busy") {
			return err
		}
	}
	if err := openConsole(); err != nil {
		logf("console: %v", err)
	}
	watchPowerButton(powerButton)
	c, js, err := readConfig()
	if err != nil {
		return err
	}

	// read-only image disk with a throwaway tmpfs overlay
	if err := waitFor("/dev/vda"); err != nil {
		return err
	}
	fstype, options := "ext4", "noload"
	if isErofs("/dev/vda") {
		fstype, options = "erofs", ""
	}
	if err := mount("/dev/vda", "/lower", fstype, syscall.MS_RDONLY, options); err != nil {
		return err
	}
	if err := mount("tmpfs", "/rw", "tmpfs", 0, "mode=755"); err != nil {
		return err
	}
	for _, d := range []string{"/rw/upper", "/rw/work"} {
		if err := os.MkdirAll(d, 0o755); err != nil {
			return err
		}
	}
	if err := mount("overlay", newRoot, "overlay", 0, "lowerdir=/lower,upperdir=/rw/upper,workdir=/rw/work"); err != nil {
		return err
	}
	if c.Hostname != "" {
		_ = syscall.Sethostname([]byte(c.Hostname))
	}
	if err := linkUp("lo"); err != nil {
		logf("loopback: %v", err)
	}
	// no unprivileged way to new capabilities; absent if the kernel has no user namespaces
	_ = os.WriteFile("/proc/sys/user/max_user_namespaces", []byte("0"), 0o644)
	if len(c.Volumes) > 0 {
		// never continue without the volumes' backing: the container would write into tmpfs
		if c.Storage != nil {
			if err := mountStorage(*c.Storage, dataDir); err != nil {
				return fmt.Errorf("storage: %w", err)
			}
		} else {
			if err := waitFor("/dev/vdb"); err != nil {
				return err
			}
			if err := mount("/dev/vdb", dataDir, "ext4", 0, ""); err != nil {
				return err
			}
		}
		defer func() {
			if err := syscall.Unmount(dataDir, 0); err != nil {
				logf("unmount volumes: %v", err)
			}
		}()
	}
	u, err := runPrepare(c, js)
	if err != nil {
		return fmt.Errorf("prepare: %w", err)
	}
	// crun resolves a bind source among our own files, so a store must not be a link
	for _, v := range c.Volumes {
		store := filepath.Join(dataDir, storeName(v))
		if info, err := os.Lstat(store); err != nil || !info.IsDir() {
			return fmt.Errorf("volume %s: %s is not a directory", v, store)
		}
	}
	if err := writeBundle(c, u); err != nil {
		return err
	}
	return run(c)
}

// runPrepare does the work that touches paths inside the image in a child chrooted there, so that
// the image's symlinks cannot point it at our own files.
func runPrepare(c config, js string) (u user, err error) {
	if len(c.Volumes) > 0 {
		// the name is ours: whatever the image has there (a link, say) goes, in the RAM overlay only
		if err := os.RemoveAll(newRoot + stageDir); err != nil {
			return u, err
		}
		if err := mount(dataDir, newRoot+stageDir, "", syscall.MS_BIND, ""); err != nil {
			return u, err
		}
		defer func() {
			if e := syscall.Unmount(newRoot+stageDir, 0); e == nil {
				_ = os.Remove(newRoot + stageDir)
			} else if err == nil {
				err = e
			}
		}()
	}
	r, w, err := os.Pipe()
	if err != nil {
		return u, err
	}
	defer r.Close()
	cmd := exec.Command("/proc/self/exe")
	cmd.Env = []string{prepareEnv + "=" + js}
	cmd.Stdout, cmd.Stderr = os.Stdout, os.Stderr
	cmd.ExtraFiles = []*os.File{w}
	err = cmd.Start()
	w.Close()
	if err != nil {
		return u, err
	}
	decodeErr := json.NewDecoder(r).Decode(&u)
	if err := cmd.Wait(); err != nil {
		return u, err
	}
	return u, decodeErr
}

// openConsole swaps the stdio inherited from the kernel (a root-only node in the initramfs) for
// the devtmpfs console, made reopenable so non-root images can open /dev/stdout and /dev/stderr.
func openConsole() error {
	for _, tty := range []string{"/dev/console", "/dev/ttyS0"} {
		if err := os.Chmod(tty, 0o666); err != nil {
			return err
		}
	}
	f, err := os.OpenFile("/dev/console", os.O_RDWR|syscall.O_NOCTTY, 0)
	if err != nil {
		return err
	}
	defer f.Close()
	for fd := 0; fd <= 2; fd++ {
		if err := syscall.Dup3(int(f.Fd()), fd, 0); err != nil {
			return err
		}
	}
	return nil
}

func isErofs(dev string) bool {
	f, err := os.Open(dev)
	if err != nil {
		return false
	}
	defer f.Close()
	magic := make([]byte, 4)
	_, err = f.ReadAt(magic, 1024)
	return err == nil && binary.LittleEndian.Uint32(magic) == 0xE0F5E1E2
}

func run(c config) error {
	cmd := exec.Command(crun, "--cgroup-manager=cgroupfs", "run", "--bundle", bundleDir, container)
	cmd.Env = []string{}
	cmd.Stdin, cmd.Stdout, cmd.Stderr = os.Stdin, os.Stdout, os.Stderr
	if err := cmd.Start(); err != nil {
		return fmt.Errorf("start container: %w", err)
	}
	done := make(chan error, 1)
	go func() { done <- cmd.Wait() }()
	execRunning.Store(true)
	defer execRunning.Store(false)
	startExec(c.ExecToken)
	power := powerButton
	signal := func(s syscall.Signal) {
		kill := exec.Command(crun, "--cgroup-manager=cgroupfs", "kill", container, strconv.Itoa(int(s)))
		if out, err := kill.CombinedOutput(); err != nil {
			logf("signal container: %v: %s", err, out)
		}
	}

	var kill <-chan time.Time
	for {
		select {
		case err := <-done:
			if err != nil {
				restart.failed = true
				return fmt.Errorf("container exited: %w", err)
			}
			logf("container exited: status 0")
			return nil
		case <-power:
			execRunning.Store(false) // no new sessions while the container is being stopped
			restart.stopped = true
			sig, timeout := stopSignal(c.StopSignal), c.StopTimeout
			if timeout <= 0 {
				timeout = 30
			}
			logf("power button: sending signal %d, killing after %ds", sig, timeout)
			signal(sig)
			if kill == nil {
				kill = time.After(time.Duration(timeout) * time.Second)
			}
		case <-kill:
			logf("stop timeout reached, killing the container")
			signal(syscall.SIGKILL)
		}
	}
}

func stopSignal(name string) syscall.Signal {
	known := map[string]syscall.Signal{"HUP": syscall.SIGHUP, "INT": syscall.SIGINT, "QUIT": syscall.SIGQUIT,
		"KILL": syscall.SIGKILL, "USR1": syscall.SIGUSR1, "USR2": syscall.SIGUSR2, "TERM": syscall.SIGTERM,
		"RTMIN+3": syscall.Signal(37), "WINCH": syscall.SIGWINCH}
	if n, err := strconv.Atoi(name); err == nil && n > 0 && n < 65 {
		return syscall.Signal(n)
	}
	if s, ok := known[strings.TrimPrefix(strings.ToUpper(name), "SIG")]; ok {
		return s
	}
	return syscall.SIGTERM
}

// watchPowerButton reports KEY_POWER presses, which is what "qm shutdown" produces. The input device appears a moment after the
// kernel starts, so it is looked for for a few seconds; the watching then goes on for as long as the VM runs.
func watchPowerButton(ch chan<- struct{}) {
	go func() {
		var devs []string
		for i := 0; i < 100 && len(devs) == 0; i++ {
			if devs, _ = filepath.Glob("/dev/input/event*"); len(devs) == 0 {
				time.Sleep(100 * time.Millisecond)
			}
		}
		if len(devs) == 0 {
			logf("no power button device: qm shutdown will not reach the container")
		}
		for _, dev := range devs {
			f, err := os.Open(dev)
			if err != nil {
				continue
			}
			go func() {
				ev := make([]byte, 24) // struct input_event on 64-bit
				for {
					if _, err := io.ReadFull(f, ev); err != nil {
						return
					}
					typ, code := binary.LittleEndian.Uint16(ev[16:]), binary.LittleEndian.Uint16(ev[18:])
					if typ == 1 && code == 116 && binary.LittleEndian.Uint32(ev[20:]) == 1 {
						select {
						case ch <- struct{}{}:
						default:
						}
					}
				}
			}()
		}
	}()
}

func linkUp(name string) error {
	fd, err := syscall.Socket(syscall.AF_INET, syscall.SOCK_DGRAM, 0)
	if err != nil {
		return err
	}
	defer syscall.Close(fd)
	var req struct {
		name  [16]byte
		flags uint16
		_     [22]byte
	}
	copy(req.name[:], name)
	req.flags = syscall.IFF_UP | syscall.IFF_RUNNING
	if _, _, e := syscall.Syscall(syscall.SYS_IOCTL, uintptr(fd), syscall.SIOCSIFFLAGS, uintptr(unsafe.Pointer(&req))); e != 0 {
		return e
	}
	return nil
}

// prepare runs chrooted in the image: it fills new volumes, writes the network files and resolves
// the image's user, which it reports on file descriptor 3.
func prepare(js string) error {
	var c config
	if err := json.Unmarshal([]byte(js), &c); err != nil {
		return err
	}
	pnp, _ := os.ReadFile("/proc/net/pnp") // what the kernel learned from DHCP; read before leaving
	if err := syscall.Chroot(newRoot); err != nil {
		return err
	}
	if err := os.Chdir("/"); err != nil {
		return err
	}
	// from here every path, including symlinks in the image, resolves inside the container root

	if err := initVolumes(c.Volumes); err != nil {
		return fmt.Errorf("volumes: %w", err)
	}
	writeNetworkFiles(c.Hostname, string(pnp))

	uid, gid, groups, home, err := lookupUser(c.User)
	if err != nil {
		return err
	}
	env := append([]string{}, c.Env...)
	has := func(key string) bool {
		for _, kv := range env {
			if k, v, _ := strings.Cut(kv, "="); k == key && v != "" {
				return true
			}
		}
		return false
	}
	for _, d := range [][2]string{{"PATH", "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"},
		{"HOME", home}, {"HOSTNAME", c.Hostname}} {
		if d[1] != "" && !has(d[0]) {
			env = append(env, d[0]+"="+d[1])
		}
	}
	workdir := c.Workdir
	if workdir == "" {
		workdir = "/"
	}
	if err := os.MkdirAll(workdir, 0o755); err != nil {
		return err
	}
	return json.NewEncoder(os.NewFile(3, "result")).Encode(user{uid, gid, groups, env, workdir})
}

// initVolumes makes sure each volume path exists in the image and has its directory on the data
// store. These are the only places whose contents survive a restart.
func initVolumes(volumes []string) error {
	for _, v := range volumes {
		if filepath.Clean(v) != v || !filepath.IsAbs(v) || v == "/" {
			return fmt.Errorf("bad volume path %q", v)
		}
		if err := os.MkdirAll(v, 0o755); err != nil {
			return err
		}
	}
	for _, v := range volumes {
		// the image may reach the path through links; they resolve inside its root (we are chrooted)
		target, err := filepath.EvalSymlinks(v)
		if err != nil {
			return err
		}
		if target == "/" || target == stageDir || strings.HasPrefix(target, stageDir+"/") {
			return fmt.Errorf("volume %s leads to %s", v, target)
		}
		if err := initVolume(v, target); err != nil {
			return err
		}
	}
	return nil
}

func storeName(v string) string { return url.PathEscape(strings.TrimPrefix(v, "/")) }

// initVolume creates the store directory for v. The first time, it is filled from what the image has
// at target, where v leads (as Docker does for named volumes).
func initVolume(v, target string) error {
	store := filepath.Join(stageDir, storeName(v))
	if _, err := os.Stat(store); os.IsNotExist(err) {
		// renamed only when complete, so a power cut cannot leave half a copy. PathEscape never
		// produces "%n", so this cannot be another volume's store.
		tmp := store + "%new"
		if err := os.RemoveAll(tmp); err != nil {
			return err
		}
		if err := copyTree(target, tmp); err != nil {
			return fmt.Errorf("initialise %s: %w", v, err)
		}
		syscall.Sync()
		if err := os.Rename(tmp, store); err != nil {
			return err
		}
	} else if err != nil {
		return err
	}
	return nil
}

func copyTree(src, dst string) error {
	return filepath.WalkDir(src, func(p string, d fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		rel, err := filepath.Rel(src, p)
		if err != nil {
			return err
		}
		out := filepath.Join(dst, rel)
		info, err := d.Info()
		if err != nil {
			return err
		}
		st := info.Sys().(*syscall.Stat_t)
		switch {
		case d.IsDir():
			err = os.Mkdir(out, 0o700)
		case d.Type()&fs.ModeSymlink != 0:
			var target string
			if target, err = os.Readlink(p); err == nil {
				err = os.Symlink(target, out)
			}
		case d.Type().IsRegular():
			err = copyFile(p, out)
		default:
			return nil // sockets, fifos and devices do not belong in a fresh volume
		}
		if err != nil {
			return err
		}
		if err := os.Lchown(out, int(st.Uid), int(st.Gid)); err != nil {
			return err
		}
		if d.Type()&fs.ModeSymlink != 0 {
			return nil
		}
		return syscall.Chmod(out, st.Mode&0o7777)
	})
}

func copyFile(src, dst string) error {
	in, err := os.Open(src)
	if err != nil {
		return err
	}
	defer in.Close()
	out, err := os.OpenFile(dst, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0o600)
	if err != nil {
		return err
	}
	if _, err := io.Copy(out, in); err != nil {
		out.Close()
		return err
	}
	return out.Close()
}

func writeNetworkFiles(hostname, pnp string) {
	var resolv []string
	for _, line := range strings.Split(pnp, "\n") {
		f := strings.Fields(line)
		if len(f) == 2 && (f[0] == "nameserver" && f[1] != "0.0.0.0" || f[0] == "domain") {
			resolv = append(resolv, line)
		}
	}
	replace := func(path, content string) {
		_ = os.Remove(path) // may be a symlink to a resolver that is not running
		if err := os.WriteFile(path, []byte(content), 0o644); err != nil {
			logf("%v", err)
		}
	}
	_ = os.MkdirAll("/etc", 0o755)
	if len(resolv) > 0 {
		replace("/etc/resolv.conf", strings.Join(resolv, "\n")+"\n")
	}
	hosts := "127.0.0.1\tlocalhost\n::1\tlocalhost ip6-localhost\n"
	if hostname != "" {
		hosts += "127.0.1.1\t" + hostname + "\n"
		replace("/etc/hostname", hostname+"\n")
	}
	replace("/etc/hosts", hosts)
}

// lookupUser resolves the image's User field (name or id, optionally ":group") in the container.
func lookupUser(spec string) (uid, gid int, groups []int, home string, err error) {
	return lookupUserIn("", spec)
}

// lookupUserIn is lookupUser for the passwd and group files under root ("" is the root we run in).
func lookupUserIn(root, spec string) (uid, gid int, groups []int, home string, err error) {
	home = "/"
	user, group, hasGroup := strings.Cut(spec, ":")
	if user == "" {
		user = "0"
	}
	records := func(path string) (out [][]string) {
		b, _ := os.ReadFile(path)
		for _, l := range strings.Split(string(b), "\n") {
			out = append(out, strings.Split(l, ":"))
		}
		return
	}
	name, found := "", false
	for _, f := range records(root + "/etc/passwd") {
		if len(f) >= 7 && (f[0] == user || f[2] == user) {
			name, found, home = f[0], true, f[5]
			uid, _ = strconv.Atoi(f[2])
			gid, _ = strconv.Atoi(f[3])
			break
		}
	}
	if !found {
		if uid, err = strconv.Atoi(user); err != nil {
			return 0, 0, nil, "", fmt.Errorf("unknown user %q", user)
		}
	}
	etcGroup := records(root + "/etc/group")
	if hasGroup {
		ok := false
		for _, f := range etcGroup {
			if len(f) >= 3 && (f[0] == group || f[2] == group) {
				gid, _ = strconv.Atoi(f[2])
				ok = true
				break
			}
		}
		if !ok {
			if gid, err = strconv.Atoi(group); err != nil {
				return 0, 0, nil, "", fmt.Errorf("unknown group %q", group)
			}
		}
	}
	groups = []int{gid}
	for _, f := range etcGroup {
		if !hasGroup && name != "" && len(f) >= 4 {
			for _, m := range strings.Split(f[3], ",") {
				if id, e := strconv.Atoi(f[2]); m == name && e == nil && id != gid {
					groups = append(groups, id)
				}
			}
		}
	}
	return uid, gid, groups, home, nil
}
