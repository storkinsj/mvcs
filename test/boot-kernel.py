#!/usr/bin/python3
"""Boot kernel + test initramfs on QEMU's microvm (TCG), then press the power button."""
import json
import socket
import subprocess
import sys
import threading
import time

kernel, initrd = sys.argv[1:3]
cmd = ["qemu-system-x86_64", "-machine", "smm=off,type=microvm", "-cpu", "max", "-m", "512",
       "-nodefaults", "-nographic", "-no-reboot", "-serial", "stdio",
       "-kernel", kernel, "-initrd", initrd, "-append", "console=ttyS0 panic=-1 quiet",
       "-fw_cfg", "name=opt/ctr/config,string=hello-from-host",
       "-qmp", "unix:/tmp/qmp.sock,server=on,wait=off",
       "-netdev", "hubport,id=net0,hubid=0", "-device", "virtio-net-device,netdev=net0"]
for i, size in enumerate((16, 32)):  # same order PVE emits virtio0, virtio1
    with open(f"/tmp/d{i}.img", "wb") as f:
        f.truncate(size << 20)
    cmd += ["-drive", f"file=/tmp/d{i}.img,if=none,format=raw,id=d{i}",
            "-device", f"virtio-blk-device,drive=d{i}"]

p = subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True, errors="replace")
threading.Timer(180, p.kill).start()
for line in p.stdout:
    if "GUEST" in line or "panic" in line:
        print(line.rstrip(), flush=True)
    if "GUEST READY" in line:
        time.sleep(2)
        s = socket.socket(socket.AF_UNIX)
        s.connect("/tmp/qmp.sock")
        f = s.makefile("rw")
        f.readline()
        for c in ("qmp_capabilities", "system_powerdown"):
            f.write(json.dumps({"execute": c}) + "\n")
            f.flush()
            f.readline()
sys.exit(p.wait())
