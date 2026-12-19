#!/usr/bin/python3 -I
"""pve-ctr-logd against stand-in consoles: python3 -I test/pve-ctr-logd-checks.py"""
import importlib.machinery, importlib.util, os, socket, sys, tempfile

path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "package", "usr", "sbin", "pve-ctr-logd")
loader = importlib.machinery.SourceFileLoader("pve_ctr_logd", path)
m = importlib.util.module_from_spec(importlib.util.spec_from_loader("pve_ctr_logd", loader))
sys.dont_write_bytecode = True
loader.exec_module(m)
bad = []


def expect(what, ok):
    print(("ok: " if ok else "FAIL: ") + what)
    if not ok:
        bad.append(what)


# --- which VMs: only the ones pve-ctr made, only on this node
with tempfile.TemporaryDirectory() as d:
    for node, vmid, name, text in (("n1", 100, "db", "args: -fw_cfg name=opt/ctr/config,string=e30=\n"), ("n1", 101, "plain", "args: -foo\n"),
                                   ("n2", 102, "far", "args: -fw_cfg name=opt/ctr/config,string=e30=\n")):
        os.makedirs(f"{d}/nodes/{node}/qemu-server", exist_ok=True)
        with open(f"{d}/nodes/{node}/qemu-server/{vmid}.conf", "w") as f:
            f.write(f"name: {name}\n{text}")
    expect("only pve-ctr's VMs on this node are watched", m.our_vms("n1", f"{d}/nodes") == {100: "db"})

    # --- what `ss -xanH` says (captured from a node): who QEMU accepted, who waits
    ss = ("u_str LISTEN 0      1      /var/run/qemu-server/9004.serial0 116094297 * 0\n"
          "u_str ESTAB  0      0      /var/run/qemu-server/9004.serial0 116117239 * 116131194\n"
          "u_str LISTEN 1      1      /var/run/qemu-server/9005.serial0 116094999 * 0\n"
          "u_str ESTAB  0      0      * 116131194 * 116117239\n"  # the client's own end: no path of its own
          "u_str ESTAB  0      0      /run/something-else.sock 1 * 2\n")
    waiting, holder = m.socket_state(ss)
    expect("ss: the accepted client and the waiting connections are read per socket",
           waiting == {"9004.serial0": 0, "9005.serial0": 1} and holder == {"9004.serial0": 116131194, "something-else.sock": 2})

    # --- the journal record
    msg = m.journal_message(100, "db", b"hello")
    expect("a journal record carries the line, the identifier, the VM id and name",
           msg == b"MESSAGE=hello\nSYSLOG_IDENTIFIER=pve-ctr\nPRIORITY=6\nCTR_VMID=100\nCTR_NAME=db\n")
    expect("colour codes and other control characters are removed, a tab stays",
           m.clean(b"\x1b[0m\x1b[1;32mok\x1b[0m\ttab\x07\x00bell\x1b[2J") == b"ok\ttabbell" and m.clean(b"[    1.2] kernel") == b"[    1.2] kernel")
    expect("a very long line is cut", len(m.journal_message(1, "x", b"a" * 100000)) < m.MAX_LINE + 100)

    # --- a console: a real unix socket stands in for QEMU's, and `ss` is scripted
    run = f"{d}/run"
    os.makedirs(run)
    listener = socket.socket(socket.AF_UNIX)
    listener.bind(f"{run}/100.serial0")
    listener.listen(1)
    now = [1000.0]
    asked = {"waiting": {}, "holder": {}}
    sent = []
    c = m.Collector("n1", sent.append, ask=lambda: (asked["waiting"], asked["holder"]), configs=f"{d}/nodes", run_dir=run, clock=lambda: now[0])
    lines = lambda: [x.split(b"\n")[0][8:] for x in sent]

    def tick(seconds=0.0):
        now[0] += seconds
        c.step(timeout=0.05)

    tick()
    server, _ = listener.accept()  # QEMU accepts the daemon
    server.setblocking(False)
    expect("the daemon connects to the console of a container VM", c.consoles[100].sock is not None)
    asked["holder"] = {"100.serial0": os.fstat(c.consoles[100].sock.fileno()).st_ino}
    server.send(b"hello\r\nwor")
    tick()
    expect("a complete line is written, without the carriage return; a partial one waits", lines() == [b"hello"])
    server.send(b"ld\nsecond\nthird\n")
    tick()
    expect("a line split over two reads is joined; several in one read are all written", lines() == [b"hello", b"world", b"second", b"third"])
    server.send(b"prompt> ")
    tick()
    tick(3)
    expect("a line without a newline is written once it has been quiet for a while", lines()[-1] == b"prompt> ")
    expect("each record names the VM", all(b"CTR_VMID=100\nCTR_NAME=db" in x for x in sent))

    # --- somebody runs `qm terminal`: the daemon lets go, then queues up behind them
    tick(2)  # ask `ss` again
    asked["waiting"] = {"100.serial0": 1}
    tick(2)
    expect("when a person waits for the console the daemon lets go of it", c.consoles[100].sock is None)
    server.setblocking(True)
    server.settimeout(1)
    expect("... the daemon's end is closed, so QEMU can accept the person", server.recv(10) == b"")
    asked["waiting"] = {}
    tick(1)
    expect("it stays away while the person gets in", c.consoles[100].sock is None)
    tick(2)
    expect("then it queues up again", c.consoles[100].sock is not None)
    server2, _ = listener.accept()
    server2.setblocking(False)
    asked["holder"] = {"100.serial0": os.fstat(c.consoles[100].sock.fileno()).st_ino}
    tick(2)
    expect("and logs again once it is accepted", c.consoles[100].attached)
    server2.send(b"after\n")
    tick()
    expect("output after the person left is in the journal", lines()[-1] == b"after")

    # --- the VM stops with half a line written; the socket goes away
    server2.send(b"last words")
    tick()
    server2.close()
    tick()
    expect("when the VM stops the last partial line is written and the console is closed", lines()[-1] == b"last words" and c.consoles[100].sock is None)
    listener.close()
    os.unlink(f"{run}/100.serial0")
    tick(2)
    tick(2)
    expect("a VM that is not running has no socket to watch, and that is not an error", c.consoles[100].sock is None)

    # --- the VM moves to another node: it is dropped
    os.rename(f"{d}/nodes/n1/qemu-server/100.conf", f"{d}/nodes/n2/qemu-server/100.conf")
    tick(10)
    expect("a VM that moved to another node is no longer watched here", 100 not in c.consoles)

print("FAILED: " + ", ".join(bad) if bad else "all ok")
sys.exit(1 if bad else 0)
