"""The node's side of `pve-ctr exec`: frames over vsock to the guest's ctr-init (docs/exec-design.md; the guest side is
ctr-init/exec.go). One connection is one session: a hello frame with the request, then frames in both directions."""

import errno
import fcntl
import json
import os
import select
import signal
import socket
import struct
import sys
import termios
import tty

PORT = 1024
ERROR_STATUS = 125  # pve-ctr's own failures; the command's status is passed through as it is

HELLO, STDIN, STDIN_EOF, STDOUT, STDERR, RESIZE, SIGNAL, EXIT, ERROR = range(9)


class ExecError(Exception):
    pass


def send_frame(sock, typ, data=b""):
    sock.sendall(struct.pack(">BI", typ, len(data)) + data)


def recv_exact(sock, n):
    parts = []
    while n:
        chunk = sock.recv(n)
        if not chunk:
            raise ExecError("the connection to the container ended before the command finished")
        parts.append(chunk)
        n -= len(chunk)
    return b"".join(parts)


def recv_frame(sock):
    typ, length = struct.unpack(">BI", recv_exact(sock, 5))
    return typ, recv_exact(sock, length) if length else b""


def connect(cid, port=PORT, timeout=10):
    """A vsock connection to the guest, or ExecError saying what is wrong."""
    sock = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect((cid, port))
    except OSError as e:
        sock.close()
        if e.errno == errno.ENODEV:
            raise ExecError("the VM has no vsock device: it was made without exec, or is not running on this node")
        if e.errno in (errno.ECONNRESET, errno.ECONNREFUSED):
            raise ExecError("the container is not listening for exec: it may still be starting, or it booted a ctr-init without exec "
                            "(restart the container so it boots the current one)")
        if isinstance(e, socket.timeout):
            raise ExecError("the container did not answer")
        raise ExecError(f"cannot reach the container: {e.strerror or e}")
    sock.settimeout(None)
    return sock


def terminal_size(fd):
    try:
        rows, cols = struct.unpack("HHHH", fcntl.ioctl(fd, termios.TIOCGWINSZ, b"\0" * 8))[:2]
        return rows, cols
    except OSError:
        return 0, 0


def write_all(fd, data):
    while data:
        try:
            n = os.write(fd, data)
        except BrokenPipeError:
            return
        data = data[n:]


def session(sock, request, stdin_fd=None, stdout_fd=1, stderr_fd=2, size_fd=None, raw=False, forward_signals=True):
    """Run one session on a connected socket and return the command's exit status. stdin_fd: where input comes from (None: none is
    sent, the command sees end of file). size_fd: a terminal whose size is sent now and on every change. raw: put stdin_fd's terminal
    in raw mode for the session. Raises ExecError for anything that is not the command's own failure."""
    wake_r, wake_w = os.pipe()
    os.set_blocking(wake_w, False)
    pending = []
    old = {}

    def on_signal(num, frame):
        pending.append(num)
        try:
            os.write(wake_w, b"x")
        except OSError:
            pass

    watched = [signal.SIGWINCH] if size_fd is not None else []
    if forward_signals:
        watched += [signal.SIGTERM, signal.SIGHUP] + ([] if raw else [signal.SIGINT])
    for num in watched:
        old[num] = signal.signal(num, on_signal)
    saved = None
    if raw and stdin_fd is not None:
        saved = termios.tcgetattr(stdin_fd)
        tty.setraw(stdin_fd)
    try:
        request = dict(request)
        if size_fd is not None:
            request["rows"], request["cols"] = terminal_size(size_fd)
        send_frame(sock, HELLO, json.dumps(request).encode())
        if stdin_fd is None:
            send_frame(sock, STDIN_EOF)
        reading = stdin_fd
        while True:
            wait = [sock, wake_r] + ([reading] if reading is not None else [])
            ready, _, _ = select.select(wait, [], [])
            if wake_r in ready:
                os.read(wake_r, 64)
                while pending:
                    num = pending.pop(0)
                    if num == signal.SIGWINCH:
                        rows, cols = terminal_size(size_fd)
                        send_frame(sock, RESIZE, struct.pack(">HH", rows, cols))
                    else:
                        send_frame(sock, SIGNAL, bytes([num]))
            if reading is not None and reading in ready:
                data = os.read(reading, 65536)
                if data:
                    send_frame(sock, STDIN, data)
                else:
                    send_frame(sock, STDIN_EOF)
                    reading = None
            if sock in ready:
                typ, data = recv_frame(sock)
                if typ == STDOUT:
                    write_all(stdout_fd, data)
                elif typ == STDERR:
                    write_all(stderr_fd, data)
                elif typ == EXIT:
                    return struct.unpack(">H", data)[0]
                elif typ == ERROR:
                    raise ExecError(data.decode(errors="replace"))
    except (ConnectionError, BrokenPipeError) as e:  # the guest went away mid-session (it stopped, or crashed)
        raise ExecError(f"the connection to the container was lost ({e.strerror or e})")
    finally:
        if saved is not None:
            termios.tcsetattr(stdin_fd, termios.TCSADRAIN, saved)
        for num, handler in old.items():
            signal.signal(num, handler)
        os.close(wake_r)
        os.close(wake_w)
