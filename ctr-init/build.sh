#!/bin/bash
# Build ctr-init/output/ctr-init.gz, the initramfs for container microVMs. Needs go, cpio and curl.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
CRUN=1.31
CRUN_SHA256=44d493d4b00914ea2f153631ad825c7653aacfa09c373c50dfe08c61258ede9d
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
mkdir -p "$tmp/dev" "$here/output"
crun=$here/output/crun-$CRUN
if [ ! -f "$crun" ]; then
    curl -fsSL -o "$crun.part" \
        "https://github.com/containers/crun/releases/download/$CRUN/crun-$CRUN-linux-amd64-disable-systemd"
    mv "$crun.part" "$crun"
fi
echo "$CRUN_SHA256  $crun" | sha256sum -c --quiet
(cd "$here" && test -z "$(gofmt -l .)" && go vet . && CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go build -trimpath -ldflags "-s -w" -o "$tmp/init" .)
install -m 755 "$crun" "$tmp/crun"
(cd "$tmp" && printf 'crun\ndev\ninit\n' | cpio -o -H newc --quiet -R 0:0 | gzip -9) >"$here/output/ctr-init.gz"
# Pad the file with zeros (the kernel skips them) to a multiple of 4096 bytes. QEMU's microvm places the initrd by page, and with an
# initrd whose size ends in the last quarter of a page (a size mod 4096 above about 3072 at 2048 MB of guest RAM) the guest kernel
# spins in its early ACPI setup, or cannot read its configuration. A size that is a whole number of pages avoids that at every
# guest memory size tried (512 to 4096 MB); a few bytes of code change had been enough to cross the line.
truncate -s %4096 "$here/output/ctr-init.gz"
[ $(( $(stat -c %s "$here/output/ctr-init.gz") % 4096 )) -eq 0 ]
ls -l "$here/output/ctr-init.gz"
