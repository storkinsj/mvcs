#!/bin/bash
# pve-microvm when things go wrong, in a throwaway container with qemu-server (no network).
#   docker run --rm --network none -v "$PWD":/repo:ro IMAGE bash /repo/test/pve-microvm-failures.sh
set -uo pipefail
failed=0
expect() { if eval "$2"; then echo "ok: $1"; else echo "FAIL: $1"; failed=1; fi; }
mkdir -p /usr/lib/pve-microvm/patches /etc/pve-microvm/patches /var/lib/vz/template/qemu /tmp/bin
cp /repo/patches/*.patch /usr/lib/pve-microvm/patches/
echo fake-kernel >/var/lib/vz/template/qemu/vmlinuz-slim
printf '#!/bin/sh\necho "$1" >>/tmp/notified\n' >/etc/pve-microvm/notify; chmod +x /etc/pve-microvm/notify
tool() { bash /repo/package/usr/sbin/pve-microvm "$@" >/tmp/out 2>&1; }
pristine() { [ -z "$(dpkg -V qemu-server)" ]; }
sums() { (cd /usr/share/perl5 && sha256sum PVE/QemuServer.pm PVE/QemuServer/{DriveDevice,Machine,USB}.pm); }
real_tar=$(command -v tar)
printf '#!/bin/sh\ncase "$*" in *-cf*) echo "tar: No space left on device" >&2; exit 2;; esac\nexec %s "$@"\n' "$real_tar" >/tmp/bin/tar
chmod +x /tmp/bin/tar
reset() { sums_now=; rm -rf /var/lib/pve-microvm /etc/pve-microvm/patches/* /run/pve-microvm.*; : >/tmp/notified; }
unpatch() { local p; p=$(cat /var/lib/pve-microvm/applied.patch 2>/dev/null) && patch -p1 -d /usr/share/perl5 -R -s <<<"$p"; }

reset
PATH=/tmp/bin:$PATH tool apply --yes; rc=$?
expect "apply fails when the backup fails" '[ $rc != 0 ]'
expect "and patches nothing" 'pristine'
unpatch 2>/dev/null; reset
tool apply --yes || { cat /tmp/out; exit 1; }
before=$(sums)
PATH=/tmp/bin:$PATH tool revert; rc=$?
expect "revert fails when the backup fails, and changes nothing" '[ $rc != 0 ] && [ "$(sums)" = "$before" ]'
tool revert; pristine || { echo "could not get back to pristine"; exit 1; }

# an older patch is applied and its replacement does not load
reset
good=$(for p in /usr/lib/pve-microvm/patches/*.patch; do patch -p1 -d /usr/share/perl5 --fuzz=0 --dry-run -f -s <"$p" >/dev/null 2>&1 && { echo "$p"; break; }; done)
awk '/^--- a\/PVE\/QemuServer\/USB.pm/{exit} {print}' "$good" >/tmp/old.patch
patch -p1 -d /usr/share/perl5 -s --no-backup-if-mismatch </tmp/old.patch
mkdir -p /var/lib/pve-microvm; cp /tmp/old.patch /var/lib/pve-microvm/applied.patch
before=$(sums)
rm -rf /tmp/p; mkdir -p /tmp/p/a /tmp/p/b
(cd /usr/share/perl5 && cp --parents PVE/QemuServer.pm PVE/QemuServer/{DriveDevice,Machine,USB}.pm /tmp/p/a/)
patch -p1 -d /tmp/p/a -R -s </tmp/old.patch; cp -a /tmp/p/a/. /tmp/p/b/
patch -p1 -d /tmp/p/b -s <"$good"; echo '}}} this is not perl' >>/tmp/p/b/PVE/QemuServer/USB.pm
(cd /tmp/p && diff -ru a b >/etc/pve-microvm/patches/broken.patch)
tool apply --yes; rc=$?
expect "replacing with a patch that does not load fails" '[ $rc != 0 ]'
expect "and leaves the older, working patch in place" '[ "$(sums)" = "$before" ] && cmp -s /tmp/old.patch /var/lib/pve-microvm/applied.patch'
expect "and says so" 'grep -q "older patch" /tmp/notified'
expect "qemu-server still loads" 'perl -e "use PVE::QemuServer; use PVE::QemuServer::USB;" 2>/dev/null'

# two backups in the same second
rm -rf /etc/pve-microvm/patches/*; patch -p1 -d /usr/share/perl5 -R -s </tmp/old.patch; reset
printf '#!/bin/sh\ncase "$*" in *%%Y%%m%%d*) echo 20260101T000000Z;; *) exec /bin/date "$@";; esac\n' >/tmp/bin/date; chmod +x /tmp/bin/date
rm /tmp/bin/tar
PATH=/tmp/bin:$PATH tool apply --yes; PATH=/tmp/bin:$PATH tool revert; PATH=/tmp/bin:$PATH tool apply --yes
v=$(dpkg-query -W -f='${Version}' qemu-server)
expect "a second backup in the same second keeps version and reason" '[ -d "/var/lib/pve-microvm/backups/20260101T000000Z-$v-unpatched.2" ]'
exit $failed
