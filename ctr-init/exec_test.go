package main

import (
	"bytes"
	"encoding/binary"
	"encoding/json"
	"io"
	"net"
	"os"
	"os/exec"
	"syscall"
	"testing"
	"time"
	"unsafe"
)

// session runs serveExec against one end of a socket pair, the way the host would, and returns what the host sees.
type seen struct {
	stdout, stderr []byte
	status         int
	errMsg         string
	gotExit        bool
}

func hostSide(t *testing.T, token string, req execRequest, script func(host net.Conn)) seen {
	t.Helper()
	guest, host := net.Pipe()
	go serveExec(guest, token)
	req.Token = token
	data, _ := json.Marshal(req)
	fw := &frameWriter{w: host}
	if err := fw.send(fHello, data); err != nil {
		t.Fatal(err)
	}
	if script != nil {
		go script(host)
	}
	var s seen
	host.SetReadDeadline(time.Now().Add(20 * time.Second))
	for {
		typ, d, err := readFrame(host)
		if err != nil {
			break
		}
		switch typ {
		case fStdout:
			s.stdout = append(s.stdout, d...)
		case fStderr:
			s.stderr = append(s.stderr, d...)
		case fExit:
			s.status, s.gotExit = int(binary.BigEndian.Uint16(d)), true
		case fError:
			s.errMsg = string(d)
		}
	}
	host.Close()
	return s
}

// asShell replaces crun exec with running the request's command directly, so the protocol can be tested without a container.
func asShell(t *testing.T) {
	t.Helper()
	old := execCommand
	execCommand = func(req execRequest, pidFile, sock string) *exec.Cmd {
		cmd := exec.Command(req.Argv[0], req.Argv[1:]...)
		cmd.Env = append([]string{"PATH=/usr/bin:/bin"}, req.Env...)
		return cmd
	}
	execRunning.Store(true)
	t.Cleanup(func() { execCommand = old; execRunning.Store(false) })
}

func TestFrameRoundTrip(t *testing.T) {
	var b bytes.Buffer
	fw := &frameWriter{w: &b}
	fw.send(fStdout, []byte("hello"))
	fw.send(fExit, []byte{0, 3})
	typ, d, err := readFrame(&b)
	if err != nil || typ != fStdout || string(d) != "hello" {
		t.Fatalf("got %d %q %v", typ, d, err)
	}
	typ, d, _ = readFrame(&b)
	if typ != fExit || !bytes.Equal(d, []byte{0, 3}) {
		t.Fatalf("got %d %v", typ, d)
	}
	var big bytes.Buffer
	big.Write([]byte{fStdin, 0xff, 0xff, 0xff, 0xff})
	if _, _, err := readFrame(&big); err == nil {
		t.Error("a frame of 4 GiB must be refused")
	}
}

func TestTokenRefused(t *testing.T) {
	asShell(t)
	s := hostSide(t, "secret", execRequest{Argv: []string{"echo", "x"}}, nil)
	_ = s
	guest, host := net.Pipe()
	go serveExec(guest, "secret")
	fw := &frameWriter{w: host}
	d, _ := json.Marshal(execRequest{Token: "wrong", Argv: []string{"echo", "no"}})
	fw.send(fHello, d)
	typ, msg, _ := readFrame(host)
	if typ != fError || string(msg) != "token refused" {
		t.Errorf("wrong token: got %d %q", typ, msg)
	}
	host.Close()
	guest2, host2 := net.Pipe()
	go serveExec(guest2, "") // a container without a token accepts nothing
	fw = &frameWriter{w: host2}
	d, _ = json.Marshal(execRequest{Token: "", Argv: []string{"echo", "no"}})
	fw.send(fHello, d)
	typ, _, _ = readFrame(host2)
	if typ != fError {
		t.Errorf("empty token must be refused, got frame %d", typ)
	}
	host2.Close()
}

func TestOutputAndExitStatus(t *testing.T) {
	asShell(t)
	s := hostSide(t, "k", execRequest{Argv: []string{"sh", "-c", "echo out; echo err >&2; exit 7"}}, nil)
	if string(s.stdout) != "out\n" || string(s.stderr) != "err\n" || !s.gotExit || s.status != 7 {
		t.Errorf("got %+v", s)
	}
	s = hostSide(t, "k", execRequest{Argv: []string{"sh", "-c", "echo $A"}, Env: []string{"A=from-request"}}, nil)
	if string(s.stdout) != "from-request\n" || s.status != 0 {
		t.Errorf("env: got %+v", s)
	}
}

func TestStdinStreamsAndEnds(t *testing.T) {
	asShell(t)
	s := hostSide(t, "k", execRequest{Argv: []string{"cat"}}, func(host net.Conn) {
		fw := &frameWriter{w: host}
		fw.send(fStdin, []byte("one "))
		fw.send(fStdin, []byte("two"))
		fw.send(fStdinEOF, nil)
	})
	if string(s.stdout) != "one two" || s.status != 0 {
		t.Errorf("got %+v", s)
	}
}

func TestSignalAndKilledStatus(t *testing.T) {
	asShell(t)
	s := hostSide(t, "k", execRequest{Argv: []string{"sleep", "30"}}, func(host net.Conn) {
		time.Sleep(300 * time.Millisecond)
		(&frameWriter{w: host}).send(fSignal, []byte{byte(syscall.SIGTERM)})
	})
	if s.status != 128+int(syscall.SIGTERM) {
		t.Errorf("killed by TERM: got status %d (%+v)", s.status, s)
	}
}

func TestConnectionDropHangsUp(t *testing.T) {
	asShell(t)
	guest, host := net.Pipe()
	done := make(chan struct{})
	go func() { serveExec(guest, "k"); close(done) }()
	d, _ := json.Marshal(execRequest{Token: "k", Argv: []string{"sleep", "30"}})
	(&frameWriter{w: host}).send(fHello, d)
	time.Sleep(300 * time.Millisecond)
	host.Close() // the host went away
	select {
	case <-done:
	case <-time.After(10 * time.Second):
		t.Fatal("the session did not end when the connection dropped")
	}
}

func TestRefusedWhenNotRunningOrBusy(t *testing.T) {
	asShell(t)
	execRunning.Store(false)
	s := hostSide(t, "k", execRequest{Argv: []string{"echo", "x"}}, nil)
	if s.errMsg != "the container is not running" || s.gotExit {
		t.Errorf("not running: got %+v", s)
	}
	execRunning.Store(true)
	for i := 0; i < maxSessions; i++ {
		execSlots <- struct{}{}
	}
	s = hostSide(t, "k", execRequest{Argv: []string{"echo", "x"}}, nil)
	for i := 0; i < maxSessions; i++ {
		<-execSlots
	}
	if s.errMsg != "too many exec sessions" {
		t.Errorf("busy: got %+v", s)
	}
}

func TestCrunExecArguments(t *testing.T) {
	cmd := crunExec(execRequest{Argv: []string{"ls", "-l"}, Env: []string{"A=1"}, Cwd: "/srv", User: "1000:1000", TTY: true}, "/p", "/s")
	want := []string{crun, "--cgroup-manager=cgroupfs", "exec", "--pid-file", "/p", "--tty", "--console-socket", "/s", "--cwd", "/srv",
		"--user", "1000:1000", "--env", "A=1", container, "ls", "-l"}
	if len(cmd.Args) != len(want) {
		t.Fatalf("got %q", cmd.Args)
	}
	for i := range want {
		if cmd.Args[i] != want[i] {
			t.Fatalf("got %q, want %q", cmd.Args, want)
		}
	}
}

func TestReceiveTerminalAndResize(t *testing.T) {
	master, err := os.OpenFile("/dev/ptmx", os.O_RDWR, 0)
	if err != nil {
		t.Skip("no /dev/ptmx")
	}
	defer master.Close()
	a, b := socketPair(t)
	rights := syscall.UnixRights(int(master.Fd()))
	if _, _, err := a.WriteMsgUnix([]byte("x"), rights, nil); err != nil {
		t.Fatal(err)
	}
	got, err := receiveFD(b)
	if err != nil {
		t.Fatal(err)
	}
	defer got.Close()
	setWinsize(got, 33, 101)
	var ws [4]uint16
	if _, _, e := syscall.Syscall(syscall.SYS_IOCTL, master.Fd(), syscall.TIOCGWINSZ, uintptrOf(&ws)); e != 0 {
		t.Fatal(e)
	}
	if ws[0] != 33 || ws[1] != 101 {
		t.Errorf("window size is %dx%d, want 33x101", ws[0], ws[1])
	}
}

func socketPair(t *testing.T) (*net.UnixConn, *net.UnixConn) {
	t.Helper()
	fds, err := syscall.Socketpair(syscall.AF_UNIX, syscall.SOCK_STREAM, 0)
	if err != nil {
		t.Fatal(err)
	}
	conn := func(fd int) *net.UnixConn {
		c, err := net.FileConn(os.NewFile(uintptr(fd), "sp"))
		if err != nil {
			t.Fatal(err)
		}
		return c.(*net.UnixConn)
	}
	return conn(fds[0]), conn(fds[1])
}

var _ = io.EOF

func uintptrOf(p *[4]uint16) uintptr { return uintptr(unsafe.Pointer(p)) }

func TestExecUser(t *testing.T) {
	// numeric ids are passed on untouched, with no lookup
	for _, spec := range []string{"", "0", "1000", "1000:1000"} {
		if got, err := execUser(spec); err != nil || got != spec {
			t.Errorf("execUser(%q) = %q, %v", spec, got, err)
		}
	}
	root := t.TempDir()
	os.MkdirAll(root+"/etc", 0o755)
	os.WriteFile(root+"/etc/passwd", []byte("root:x:0:0:root:/root:/bin/sh\npostgres:x:70:71:PG:/var/lib/postgresql:/bin/sh\n"), 0o644)
	os.WriteFile(root+"/etc/group", []byte("root:x:0:\npostgres:x:71:postgres\nstaff:x:50:\n"), 0o644)
	uid, gid, _, home, err := lookupUserIn(root, "postgres")
	if err != nil || uid != 70 || gid != 71 || home != "/var/lib/postgresql" {
		t.Errorf("postgres: %d %d %q %v", uid, gid, home, err)
	}
	uid, gid, _, _, err = lookupUserIn(root, "postgres:staff")
	if err != nil || uid != 70 || gid != 50 {
		t.Errorf("postgres:staff: %d %d %v", uid, gid, err)
	}
	if _, _, _, _, err := lookupUserIn(root, "nobody-here"); err == nil {
		t.Error("an unknown name must be an error")
	}
}
