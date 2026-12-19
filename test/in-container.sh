#!/bin/bash
# Runs inside the throwaway test container, with the repo mounted read-only at /repo.
set -euo pipefail
configs="i440fx-default i440fx-pinned q35 q35-full"
fail() { echo "FAIL: $*"; exit 1; }
mkdir -p /var/run/qemu-server
truncate -s 64M /tmp/root.img /tmp/data.img
dpkg-query -W qemu-server pve-qemu-kvm

for c in $configs; do perl /repo/test/showcmd.pl "$c" >"/tmp/$c.before"; done

# same selection rule the reapply script needs: the first patch that applies without fuzz
chosen=
for p in /repo/patches/qemu-server-*.patch; do
    patch -p1 -d /usr/share/perl5 --fuzz=0 --dry-run -f <"$p" >/dev/null && { chosen=$p; break; }
done
[ -n "$chosen" ] || fail "no patch applies to this qemu-server"
echo "using ${chosen##*/}"
patch -p1 -d /usr/share/perl5 --fuzz=0 <"$chosen"
for m in PVE/QemuServer.pm PVE/QemuServer/{DriveDevice,Machine,USB}.pm; do
    perl -c "/usr/share/perl5/$m" 2>/tmp/c.log || { cat /tmp/c.log; fail "$m does not compile"; }
done
echo "ok: patched modules compile"

for c in $configs; do
    perl /repo/test/showcmd.pl "$c" >"/tmp/$c.after"
    diff -u "/tmp/$c.before" "/tmp/$c.after" || fail "$c: command changed by the patch"
    echo "ok: $c unchanged by the patch"
done

perl /repo/test/showcmd.pl microvm >/tmp/microvm.cmd
cat /tmp/microvm.cmd | paste -sd' ' | sed 's/ -/\n  -/g'
grep -qE -- '-pci|pci-bridge|piix|usb|vmgenid|q35' /tmp/microvm.cmd && fail "microvm command has PCI-era devices"
grep -qx 'type=microvm\|.*,type=microvm\|type=microvm,.*' /tmp/microvm.cmd || fail "machine type is not plain 'microvm'"
echo "ok: microvm command has no PCI devices"
python3 -I /repo/test/boot-devices.py /tmp/microvm.cmd
echo "ok: QEMU created the microvm devices"

# version lookups that qm disk / snapshot / backup do against a running microvm
perl -MPVE::QemuServer::Machine -e '
    PVE::QemuServer::Machine::is_machine_version_at_least("microvm", 10, 0) or die "version check\n";'
echo "ok: running-machine version check"

patch -R -p1 -d /usr/share/perl5 --fuzz=0 <"$chosen" >/dev/null
dpkg -V qemu-server && echo "ok: reverse patch restores the packaged files"
