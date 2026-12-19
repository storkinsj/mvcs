#!/bin/bash
# Build kernel/output/vmlinuz-slim in a container.   kernel/build.sh [version]
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
KVER=${1:-6.18.66}
mkdir -p "$here/output"
docker run --rm -e KVER="$KVER" -e OWNER="$(id -u):$(id -g)" -v "$here:/k" debian:trixie bash -euc '
    apt-get update -qq
    apt-get install -y -qq --no-install-recommends build-essential flex bison libelf-dev libssl-dev bc xz-utils curl ca-certificates cpio >/dev/null
    base=https://cdn.kernel.org/pub/linux/kernel/v${KVER%%.*}.x
    cd /tmp
    curl -fsSLO "$base/linux-$KVER.tar.xz"
    # checksum from the same server: catches a damaged download, not a tampered mirror
    curl -fsSL "$base/sha256sums.asc" | grep " linux-$KVER.tar.xz\$" | sha256sum -c -
    tar xf "linux-$KVER.tar.xz"; cd "linux-$KVER"
    make -s x86_64_defconfig kvm_guest.config
    make -s mod2yesconfig
    ./scripts/kconfig/merge_config.sh -m .config /k/microvm.fragment >/dev/null
    make -s olddefconfig
    # fail if kconfig silently dropped anything we asked for
    grep "=y$" /k/microvm.fragment | while read -r line; do grep -qx "$line" .config || { echo "missing: $line"; exit 1; }; done
    ! grep -qx CONFIG_MODULES=y .config || { echo "modules still enabled"; exit 1; }
    make -s -j"$(nproc)" bzImage
    cp arch/x86/boot/bzImage /k/output/vmlinuz-slim
    cp .config /k/output/config-$KVER
    chown -R "$OWNER" /k/output
'
ls -l "$here/output"
