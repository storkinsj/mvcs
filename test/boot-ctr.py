#!/usr/bin/python3
"""Boot a `pve-ctr build` directory on QEMU microvm, optionally fetch a URL, press power.

usage: boot-ctr.py <builddir> <repo> [--expect TEXT]
"""
import json
import os
import shlex
import socket
import subprocess
import sys
import threading
import time
import urllib.request

build, repo = sys.argv[1:3]
expect = sys.argv[4] if len(sys.argv) > 4 else None
args = shlex.split(open(f"{build}/args").read())
args[args.index("-kernel") + 1] = f"{repo}/kernel/output/vmlinuz-slim"
args[args.index("-initrd") + 1] = f"{repo}/ctr-init/output/ctr-init.gz"
meta = json.load(open(f"{build}/build.json"))
port = meta["config"].get("test_port", 80 if "nginx" == meta["config"]["hostname"] else 8080)
check = os.environ.get("TEST_CMD")  # retried until it succeeds, then the power button is pressed
port = int(os.environ.get("TEST_PORT", port))
cmd = ["qemu-system-x86_64", "-machine", "smm=off,type=microvm", "-cpu", "max", "-m", "512",
       "-nodefaults", "-nographic", "-no-reboot", "-serial", "stdio",
       "-qmp", "unix:/tmp/qmp.sock,server=on,wait=off",
       "-netdev", f"user,id=net0,hostfwd=tcp:127.0.0.1:18080-:{port}",
       "-device", "virtio-net-device,netdev=net0,mac=52:54:00:00:00:01"] + args
if os.environ.get("STORAGE_MAC"):  # a second card; 10.9.0.2 on it is this machine
    cmd += ["-netdev", "user,id=net1,net=10.9.0.0/24",
            "-device", f"virtio-net-device,netdev=net1,mac={os.environ['STORAGE_MAC']}"]
for i, name in enumerate(["root"] + (["data"] if meta["data"] else [])):
    ro = ",readonly=on" if name == "root" else ""
    cmd += ["-drive", f"file={build}/{name}.img,if=none,format=raw,id=d{i}{ro}",
            "-device", f"virtio-blk-device,drive=d{i}"]

p = subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True, errors="replace")
watchdog = threading.Timer(240, p.kill)
watchdog.start()
result = {"body": None}


def power():
    s = socket.socket(socket.AF_UNIX)
    s.connect("/tmp/qmp.sock")
    f = s.makefile("rw")
    f.readline()
    for c in ("qmp_capabilities", "system_powerdown"):
        f.write(json.dumps({"execute": c}) + "\n")
        f.flush()
        f.readline()


def fetch():
    for _ in range(90):
        try:
            with urllib.request.urlopen("http://127.0.0.1:18080/", timeout=2) as r:
                result["body"] = r.read().decode()
            break
        except OSError:
            time.sleep(1)
    print("TEST fetched:", "ok" if result["body"] and expect in result["body"] else repr(result["body"]), flush=True)
    power()


def run_check():
    for _ in range(150):
        r = subprocess.run(check, shell=True, capture_output=True, text=True)
        if r.returncode == 0:
            print("TEST command ok:", r.stdout.strip(), flush=True)
            break
        time.sleep(1)
    else:
        print("TEST command failed:", r.stderr.strip(), flush=True)
    power()


if check:
    threading.Thread(target=run_check, daemon=True).start()
if expect:
    threading.Thread(target=fetch, daemon=True).start()
for line in p.stdout:
    print(line.rstrip(), flush=True)
rc = p.wait()
watchdog.cancel()
if expect and not (result["body"] and expect in result["body"]):
    sys.exit("page not served")
sys.exit(rc)
