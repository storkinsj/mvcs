#!/usr/bin/python3
"""Start the generated microvm command paused, so QEMU has to create every device."""
import subprocess
import sys

args = open(sys.argv[1]).read().splitlines()
out, i = [], 0
while i < len(args):
    a, v = args[i], args[i + 1] if i + 1 < len(args) else ""
    if a == "-daemonize":
        i += 1
    elif a in ("-pidfile",) or (a == "-chardev" and "qmp" in v) or (a == "-mon" and "qmp" in v):
        i += 2
    elif a == "-object" and "qmp" in v:
        i += 2
    elif a == "-netdev":  # no tap devices or bridge helper scripts in a container
        out += ["-netdev", "hubport,id=net0,hubid=0"]
        i += 2
    else:
        out.append(a.replace('"aio":"io_uring"', '"aio":"threads"'))  # blocked by Docker seccomp
        i += 1
out += ["-S", "-monitor", "stdio"]
p = subprocess.run(out, input="info qtree\nquit\n", capture_output=True, text=True, timeout=60)
sys.stderr.write(p.stderr)
for line in p.stdout.splitlines():
    if line.strip().startswith("dev: virtio-") and "-device" not in line:
        continue
    if "dev: virtio" in line:
        print(line.strip())
sys.exit(p.returncode)
