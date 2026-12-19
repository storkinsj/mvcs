#!/bin/bash
# Generate patches/qemu-server-<version>.patch from the pristine files of that release.
#   tools/rebase.sh <version> [image]    (image: a test image from test/Dockerfile, needs network)
set -euo pipefail
repo=$(cd "$(dirname "$0")/.." && pwd)
v=${1:?usage: tools/rebase.sh <qemu-server version> [image]}
image=${2:-pve-microvm-test:9.2.24}
files="PVE/QemuServer.pm PVE/QemuServer/DriveDevice.pm PVE/QemuServer/Machine.pm PVE/QemuServer/USB.pm"
# under the repo, not /tmp: a snap-packaged docker cannot see /tmp
work=$(mktemp -d "$repo/.rebase.XXXXXX"); trap 'rm -rf "$work"' EXIT
mkdir "$work/a" "$work/b"
docker run --rm "$image" bash -c "cd /tmp && apt-get update -qq >&2 && apt-get download -qq qemu-server=$v >&2 &&
    dpkg-deb -x qemu-server_*.deb x && tar -C x/usr/share/perl5 -c $files" | tar -x -C "$work/a"
cp -r "$work/a/PVE" "$work/b/"
python3 -I "$repo/tools/make-patch.py" "$work/b"
{
    printf 'qemu-server: add the QEMU microvm machine type (backend only)\n\nFor qemu-server %s. Rebased and reworked from\n0001-pve-qemu-server-microvm.patch in\nhttps://github.com/credativ/FrOSCon2026-microvm (28bfcdd), MIT,\nCopyright (c) 2026 Alexander Wirt.\n\nApply with: patch -p1 -d /usr/share/perl5\n\n' "$v"
    cd "$work"
    for f in $files; do diff -u --label "a/$f" --label "b/$f" "a/$f" "b/$f" || [ $? = 1 ]; done
} >"$work/out.patch"
cp "$work/out.patch" "$repo/patches/qemu-server-$v.patch"
echo "wrote patches/qemu-server-$v.patch -- now run test/run.sh against an image with $v"
