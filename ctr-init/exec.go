package main

// exec: run a command inside the running container on behalf of "pve-ctr exec" on the host (docs/exec-design.md).
//
// The host connects over vsock (the guest's address is its VMID). One connection is one session: a hello frame with a JSON request
// and the token, then frames in both directions for stdin, stdout, stderr, resize, signals and the exit status. Each session runs
// "crun exec" on the container, so the command joins the container's namespaces, cgroup, capabilities and seccomp profile.

import (
	"crypto/subtle"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"
	"unsafe"
)

const (
	execPort      = 1024
	afVsock       = 40
	vmaddrCIDAny  = 0xFFFFFFFF
	vmaddrCIDHost = 2
	maxSessions   = 8
	maxFrame      = 1 << 20
)

// frame types
const (
	fHello    byte = iota // host to guest: JSON execRequest, always first
	fStdin                // host to guest
	fStdinEOF             // host to guest: no more input
	fStdout               // guest to host (the only output stream with a terminal)
	fStderr               // guest to host
	fResize               // host to guest: rows and columns, two big-endian uint16
	fSignal               // host to guest: one byte, the signal number
	fExit                 // guest to host: the exit status, a big-endian uint16; always last
	fError                // guest to host: a message, then the session ends
)

type execRequest struct {
	Token string   `json:"token"`
	Argv  []string `json:"argv"`
	Env   []string `json:"env"`
	Cwd   string   `json:"cwd"`
	User  string   `json:"user"`
	TTY   bool     `json:"tty"`
	Rows  uint16   `json:"rows"`
	Cols  uint16   `json:"cols"`
}

// execRunning is true while the container runs and is not being stopped; exec is refused otherwise.
var execRunning atomic.Bool

var execSlots = make(chan struct{}, maxSessions)

// execCommand builds the process that runs the request inside the container; tests replace it.
var execCommand = crunExec

func crunExec(req execRequest, pidFile, consoleSock string) *exec.Cmd {
	args := []string{"--cgroup-manager=cgroupfs", "exec", "--pid-file", pidFile}
	if req.TTY {
		args = append(args, "--tty", "--console-socket", consoleSock)
	}
	if req.Cwd != "" {
		args = append(args, "--cwd", req.Cwd)
	}
	if req.User != "" {
		args = append(args, "--user", req.User)
	}
	for _, e := range req.Env {
		args = append(args, "--env", e)
	}
	args = append(args, container)
	args = append(args, req.Argv...)
	cmd := exec.Command(crun, args...)
	cmd.Env = []string{}
	return cmd
}

type frameWriter struct {
	mu sync.Mutex
	w  io.Writer
}

func (f *frameWriter) send(typ byte, data []byte) error {
	f.mu.Lock()
	defer f.mu.Unlock()
	var head [5]byte
	head[0] = typ
	binary.BigEndian.PutUint32(head[1:], uint32(len(data)))
	if _, err := f.w.Write(head[:]); err != nil {
		return err
	}
	_, err := f.w.Write(data)
	return err
}

func readFrame(r io.Reader) (byte, []byte, error) {
	var head [5]byte
	if _, err := io.ReadFull(r, head[:]); err != nil {
		return 0, nil, err
	}
	n := binary.BigEndian.Uint32(head[1:])
	if n > maxFrame {
		return 0, nil, fmt.Errorf("frame of %d bytes", n)
	}
	data := make([]byte, n)
	if _, err := io.ReadFull(r, data); err != nil {
		return 0, nil, err
	}
	return head[0], data, nil
}

// serveExec handles one connection until the session ends, then closes it.
func serveExec(conn io.ReadWriteCloser, token string) {
	defer conn.Close()
	fw := &frameWriter{w: conn}
	typ, data, err := readFrame(conn)
	if err != nil || typ != fHello {
		return
	}
	var req execRequest
	if json.Unmarshal(data, &req) != nil {
		fw.send(fError, []byte("bad request"))
		return
	}
	if token == "" || subtle.ConstantTimeCompare([]byte(req.Token), []byte(token)) != 1 {
		time.Sleep(time.Second) // slows down guessing; sessions are few anyway
		fw.send(fError, []byte("token refused"))
		logf("exec: refused a connection (wrong token)")
		return
	}
	if len(req.Argv) == 0 {
		fw.send(fError, []byte("no command"))
		return
	}
	if !execRunning.Load() {
		fw.send(fError, []byte("the container is not running"))
		return
	}
	select {
	case execSlots <- struct{}{}:
		defer func() { <-execSlots }()
	default:
		fw.send(fError, []byte("too many exec sessions"))
		return
	}
	if req.User, err = execUser(req.User); err != nil {
		fw.send(fError, []byte(err.Error()))
		return
	}
	logf("exec: %q as %q (tty %v)", req.Argv, req.User, req.TTY)
	var status int
	if req.TTY {
		status, err = runTTY(conn, fw, req)
	} else {
		status, err = runPipes(conn, fw, req)
	}
	if err != nil {
		logf("exec: %v", err)
		fw.send(fError, []byte(err.Error()))
		return
	}
	logf("exec: %q finished with status %d", req.Argv, status)
	var out [2]byte
	binary.BigEndian.PutUint16(out[:], uint16(status))
	fw.send(fExit, out[:])
}

// execUser turns a user name (or name:group) into the numeric uid:gid that crun exec wants, using the container's own passwd and
// group files. A numeric id, or uid:gid, is passed as it is.
func execUser(spec string) (string, error) {
	if spec == "" {
		return "", nil
	}
	numeric := func(s string) bool { _, err := strconv.Atoi(s); return err == nil }
	user, group, hasGroup := strings.Cut(spec, ":")
	if numeric(user) && (!hasGroup || numeric(group)) {
		return spec, nil
	}
	uid, gid, _, _, err := lookupUserIn(newRoot, spec)
	if err != nil {
		return "", err
	}
	return fmt.Sprintf("%d:%d", uid, gid), nil
}

func exitStatus(err error) (int, error) {
	if err == nil {
		return 0, nil
	}
	var ee *exec.ExitError
	if errors.As(err, &ee) {
		if ws, ok := ee.Sys().(syscall.WaitStatus); ok && ws.Signaled() {
			return 128 + int(ws.Signal()), nil
		}
		return ee.ExitCode(), nil
	}
	return 0, err
}

// target is the process a signal goes to: the command itself if crun wrote its pid, else crun.
func target(cmd *exec.Cmd, pidFile string) int {
	if b, err := os.ReadFile(pidFile); err == nil {
		if pid, err := strconv.Atoi(string(b)); err == nil && pid > 1 {
			return pid
		}
	}
	return cmd.Process.Pid
}

// control reads frames from the host until the connection ends and applies them. On end it hangs the command up.
func control(conn io.Reader, cmd *exec.Cmd, pidFile string, stdin io.WriteCloser, master *os.File) {
	defer func() {
		stdin.Close()
		syscall.Kill(target(cmd, pidFile), syscall.SIGHUP)
	}()
	for {
		typ, data, err := readFrame(conn)
		if err != nil {
			return
		}
		switch typ {
		case fStdin:
			if _, err := stdin.Write(data); err != nil {
				// the command stopped reading; keep draining frames so the host is not blocked
			}
		case fStdinEOF:
			if master != nil {
				stdin.Write([]byte{4}) // a terminal's end of file
			} else {
				stdin.Close()
			}
		case fResize:
			if master != nil && len(data) == 4 {
				setWinsize(master, binary.BigEndian.Uint16(data[0:]), binary.BigEndian.Uint16(data[2:]))
			}
		case fSignal:
			if len(data) == 1 && data[0] >= 1 && data[0] <= 31 {
				syscall.Kill(target(cmd, pidFile), syscall.Signal(data[0]))
			}
		}
	}
}

func runPipes(conn io.Reader, fw *frameWriter, req execRequest) (int, error) {
	dir, err := os.MkdirTemp("", "exec-")
	if err != nil {
		return 0, err
	}
	defer os.RemoveAll(dir)
	pidFile := filepath.Join(dir, "pid")
	cmd := execCommand(req, pidFile, "")
	stdin, err := cmd.StdinPipe()
	if err != nil {
		return 0, err
	}
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		return 0, err
	}
	stderr, err := cmd.StderrPipe()
	if err != nil {
		return 0, err
	}
	if err := cmd.Start(); err != nil {
		return 0, fmt.Errorf("start: %w", err)
	}
	var wg sync.WaitGroup
	for _, s := range []struct {
		r   io.Reader
		typ byte
	}{{stdout, fStdout}, {stderr, fStderr}} {
		wg.Add(1)
		go func(r io.Reader, typ byte) {
			defer wg.Done()
			buf := make([]byte, 32*1024)
			for {
				n, err := r.Read(buf)
				if n > 0 {
					fw.send(typ, buf[:n])
				}
				if err != nil {
					return
				}
			}
		}(s.r, s.typ)
	}
	go control(conn, cmd, pidFile, stdin, nil)
	wg.Wait()
	return exitStatus(cmd.Wait())
}

func runTTY(conn io.Reader, fw *frameWriter, req execRequest) (int, error) {
	dir, err := os.MkdirTemp("", "exec-")
	if err != nil {
		return 0, err
	}
	defer os.RemoveAll(dir)
	pidFile, sock := filepath.Join(dir, "pid"), filepath.Join(dir, "console.sock")
	l, err := net.ListenUnix("unix", &net.UnixAddr{Name: sock, Net: "unix"})
	if err != nil {
		return 0, err
	}
	defer l.Close()
	cmd := execCommand(req, pidFile, sock)
	if err := cmd.Start(); err != nil {
		return 0, fmt.Errorf("start: %w", err)
	}
	waited := make(chan error, 1)
	go func() { waited <- cmd.Wait() }()
	l.SetDeadline(time.Now().Add(15 * time.Second))
	c, err := l.AcceptUnix()
	if err != nil {
		syscall.Kill(cmd.Process.Pid, syscall.SIGKILL)
		<-waited
		return 0, errors.New("the command did not open a terminal")
	}
	master, err := receiveFD(c)
	c.Close()
	if err != nil {
		syscall.Kill(cmd.Process.Pid, syscall.SIGKILL)
		<-waited
		return 0, err
	}
	defer master.Close()
	if req.Rows > 0 && req.Cols > 0 {
		setWinsize(master, req.Rows, req.Cols)
	}
	copied := make(chan struct{})
	go func() {
		defer close(copied)
		buf := make([]byte, 32*1024)
		for {
			n, err := master.Read(buf)
			if n > 0 {
				fw.send(fStdout, buf[:n])
			}
			if err != nil { // EIO once every process on the terminal has gone
				return
			}
		}
	}()
	go control(conn, cmd, pidFile, master, master)
	status, err := exitStatus(<-waited)
	select { // the last output may still be in the terminal's buffer
	case <-copied:
	case <-time.After(2 * time.Second):
	}
	return status, err
}

// receiveFD takes the terminal's master end that crun sends over its console socket.
func receiveFD(c *net.UnixConn) (*os.File, error) {
	buf, oob := make([]byte, 64), make([]byte, syscall.CmsgSpace(4))
	_, oobn, _, _, err := c.ReadMsgUnix(buf, oob)
	if err != nil {
		return nil, err
	}
	msgs, err := syscall.ParseSocketControlMessage(oob[:oobn])
	if err != nil {
		return nil, err
	}
	for _, m := range msgs {
		if fds, err := syscall.ParseUnixRights(&m); err == nil && len(fds) > 0 {
			return os.NewFile(uintptr(fds[0]), "pty"), nil
		}
	}
	return nil, errors.New("no terminal received")
}

func setWinsize(f *os.File, rows, cols uint16) {
	ws := [4]uint16{rows, cols, 0, 0}
	syscall.Syscall(syscall.SYS_IOCTL, f.Fd(), syscall.TIOCSWINSZ, uintptr(unsafe.Pointer(&ws)))
}

// vsock: the standard library has no type for it, so the socket calls are made directly.

type sockaddrVM struct {
	Family   uint16
	Reserved uint16
	Port     uint32
	CID      uint32
	Flags    uint8
	Zero     [3]uint8
}

// vsockConn closes by shutting the socket down first, which also wakes a blocked read.
type vsockConn struct{ f *os.File }

func (v vsockConn) Read(p []byte) (int, error)  { return v.f.Read(p) }
func (v vsockConn) Write(p []byte) (int, error) { return v.f.Write(p) }
func (v vsockConn) Close() error {
	syscall.Shutdown(int(v.f.Fd()), syscall.SHUT_RDWR)
	return v.f.Close()
}

func vsockListen(port uint32) (int, error) {
	fd, err := syscall.Socket(afVsock, syscall.SOCK_STREAM|syscall.SOCK_CLOEXEC, 0)
	if err != nil {
		return -1, err
	}
	sa := sockaddrVM{Family: afVsock, Port: port, CID: vmaddrCIDAny}
	if _, _, e := syscall.Syscall(syscall.SYS_BIND, uintptr(fd), uintptr(unsafe.Pointer(&sa)), unsafe.Sizeof(sa)); e != 0 {
		syscall.Close(fd)
		return -1, e
	}
	if err := syscall.Listen(fd, maxSessions); err != nil {
		syscall.Close(fd)
		return -1, err
	}
	return fd, nil
}

func vsockAccept(fd int) (*os.File, uint32, error) {
	var sa sockaddrVM
	n := uint32(unsafe.Sizeof(sa))
	r, _, e := syscall.Syscall6(syscall.SYS_ACCEPT4, uintptr(fd), uintptr(unsafe.Pointer(&sa)), uintptr(unsafe.Pointer(&n)), syscall.SOCK_CLOEXEC, 0, 0)
	if e != 0 {
		return nil, 0, e
	}
	return os.NewFile(r, "vsock"), sa.CID, nil
}

var execOnce sync.Once

// startExec listens for exec sessions from the host. It does nothing when the container has no token.
func startExec(token string) {
	if token == "" {
		return
	}
	execOnce.Do(func() {
		os.MkdirAll(os.TempDir(), 0o1777) // the guest's root is a bare tmpfs; each session keeps its pid file and console socket here
		fd, err := vsockListen(execPort)
		if err != nil {
			logf("exec: no vsock listener (%v); pve-ctr exec will not work in this container", err)
			return
		}
		go func() {
			for {
				f, cid, err := vsockAccept(fd)
				if err != nil {
					if err == syscall.EINTR || err == syscall.ECONNABORTED {
						continue
					}
					logf("exec: accept: %v", err)
					return
				}
				if cid != vmaddrCIDHost {
					f.Close()
					continue
				}
				go serveExec(vsockConn{f}, token)
			}
		}()
		logf("exec: listening on vsock port %d", execPort)
	})
}
