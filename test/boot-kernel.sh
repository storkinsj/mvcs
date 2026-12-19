#!/bin/bash
# Boot kernel/output/vmlinuz-slim in a container.   test/boot-kernel.sh [image with pve-qemu-kvm]
set -euo pipefail
repo=$(cd "$(dirname "$0")/.." && pwd)
docker run --rm -v "$repo:/repo:ro" "${1:-pve-microvm-test:9.2.24}" bash -euc '
    apt-get update -qq >/dev/null; apt-get install -y -qq --no-install-recommends busybox-static cpio python3 >/dev/null 2>&1
    mkdir -p /tmp/i/{bin,proc,sys,dev}
    cp /bin/busybox /tmp/i/bin/; ln -s busybox /tmp/i/bin/sh
    install -m 755 /repo/test/boot-init.sh /tmp/i/init
    (cd /tmp/i && find . | cpio -o -H newc --quiet | gzip) >/tmp/initrd.gz
    python3 -I /repo/test/boot-kernel.py /repo/kernel/output/vmlinuz-slim /tmp/initrd.gz
'
