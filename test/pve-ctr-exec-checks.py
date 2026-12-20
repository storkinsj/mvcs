#!/usr/bin/python3 -I
"""The node side of pve-ctr exec (ctrexec.py) against a stand-in guest on a socket pair: python3 -I test/pve-ctr-exec-checks.py"""
import json
import os
import socket
import struct
import sys
import tempfile
import threading

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "package", "usr", "lib", "pve-microvm"))
import ctrexec as x  # noqa: E402


def expect(what, ok):
    print(("ok: " if ok else "FAIL: ") + what)
    if not ok:
        sys.exit(1)


def guest(script):
    """A stand-in guest: runs script(sock, request) on its end of a socket pair after reading the hello frame."""
    node, far = socket.socketpair()
    seen = {}

    def serve():
        typ, data = x.recv_frame(far)
        seen["hello"] = json.loads(data)
        try:
            script(far, seen)
        finally:
            far.close()

    t = threading.Thread(target=serve)
    t.start()
    return node, t, seen


def pipe_pair():
    r, w = os.pipe()
    return r, w


def run(script, request=None, stdin_data=None, **kw):
    node, t, seen = guest(script)
    out_f, err_f = tempfile.TemporaryFile(), tempfile.TemporaryFile()  # files, not pipes: a pipe fills at 64 KB with nobody reading
    out_w, err_w = out_f.fileno(), err_f.fileno()
    in_r = None
    if stdin_data is not None:
        in_r, in_w = os.pipe()
        os.write(in_w, stdin_data)
        os.close(in_w)
    try:
        status = x.session(node, request or {"argv": ["x"]}, stdin_fd=in_r, stdout_fd=out_w, stderr_fd=err_w, **kw)
    except x.ExecError as e:
        status = e
    finally:
        node.close()
        t.join()
    out_f.seek(0), err_f.seek(0)
    out, err = out_f.read(), err_f.read()
    return status, out, err, seen


def frames_until(sock, stop):
    got = []
    while True:
        typ, data = x.recv_frame(sock)
        got.append((typ, data))
        if typ == stop:
            return got


# the frame format is the one ctr-init/exec.go reads: 1 byte type, 4 bytes big-endian length
a, b = socket.socketpair()
x.send_frame(a, x.STDOUT, b"hi")
raw = b.recv(100)
expect("a frame is a type byte, a big-endian length and the data", raw == bytes([3, 0, 0, 0, 2]) + b"hi")
expect("the type numbers match the guest's", (x.HELLO, x.STDIN, x.STDIN_EOF, x.STDOUT, x.STDERR, x.RESIZE, x.SIGNAL, x.EXIT, x.ERROR) == tuple(range(9)))

status, out, err, seen = run(lambda s, seen: (x.send_frame(s, x.STDOUT, b"out\n"), x.send_frame(s, x.STDERR, b"err\n"), x.send_frame(s, x.EXIT, struct.pack(">H", 7))),
                             request={"token": "t", "argv": ["ls"], "tty": False})
expect("output goes to stdout and stderr, and the exit status is the command's", (status, out, err) == (7, b"out\n", b"err\n"))
expect("the request goes first, as JSON, with the token and the command", seen["hello"]["token"] == "t" and seen["hello"]["argv"] == ["ls"])

status, *_ = run(lambda s, seen: x.send_frame(s, x.EXIT, struct.pack(">H", 143)))
expect("a status above 128 (killed by a signal) is passed through", status == 143)

status, *_ = run(lambda s, seen: x.send_frame(s, x.ERROR, b"token refused"))
expect("an error frame is an ExecError with the guest's message", isinstance(status, x.ExecError) and str(status) == "token refused")

status, *_ = run(lambda s, seen: None)
expect("a connection that ends early is an ExecError, not a status", isinstance(status, x.ExecError) and ("ended before" in str(status) or "was lost" in str(status)))

# stdin: sent in frames, then end of file; without stdin the guest is told at once
def echo(s, seen):
    got = frames_until(s, x.STDIN_EOF)
    seen["stdin"] = b"".join(d for t, d in got if t == x.STDIN)
    x.send_frame(s, x.STDOUT, seen["stdin"])
    x.send_frame(s, x.EXIT, struct.pack(">H", 0))


status, out, _, seen = run(echo, stdin_data=b"typed input")
expect("stdin goes to the guest in frames, then end of file", status == 0 and seen["stdin"] == b"typed input" and out == b"typed input")


def only_eof(s, seen):
    seen["first"] = x.recv_frame(s)[0]
    x.send_frame(s, x.EXIT, struct.pack(">H", 0))


_, _, _, seen = run(only_eof)
expect("without -i the guest sees end of file at once", seen["first"] == x.STDIN_EOF)

# a large output arrives whole and in order
payload = os.urandom(300000)
status, out, *_ = run(lambda s, seen: ([x.send_frame(s, x.STDOUT, payload[i:i + 32768]) for i in range(0, len(payload), 32768)], x.send_frame(s, x.EXIT, struct.pack(">H", 0))))
expect("300 KB of output arrives whole", out == payload)

# connect(): the messages for what a person can fix
real = socket.socket


class Refusing:
    def __init__(self, err):
        self.err = err

    def __call__(self, *a, **k):
        outer = self

        class S:
            def settimeout(self, t): pass
            def close(self): pass

            def connect(self, addr):
                raise OSError(outer.err, os.strerror(outer.err))
        return S()


import errno  # noqa: E402
for code, words in ((errno.ENODEV, "no vsock device"), (errno.ECONNRESET, "not listening")):
    socket.socket = Refusing(code)
    try:
        x.connect(1)
        message = ""
    except x.ExecError as e:
        message = str(e)
    finally:
        socket.socket = real
    expect(f"connect says what is wrong for {errno.errorcode[code]}", words in message)
expect("pve-ctr's own failures use status 125, which a command seldom returns", x.ERROR_STATUS == 125)
