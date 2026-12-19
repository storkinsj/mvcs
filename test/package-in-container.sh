#!/bin/bash
# Package behaviour in a throwaway 9.2.11 container (needs network to fetch qemu-server debs).
set -uo pipefail
fail() { echo "FAIL: $*"; exit 1; }
ok() { echo "ok: $*"; }
pristine() { [ -z "$(dpkg -V qemu-server)" ]; }
state() { pve-microvm status | sed -n 's/^state: //p'; }
nbackups() { ls /var/lib/pve-microvm/backups | wc -l; }
export DEBIAN_FRONTEND=noninteractive

# default notifier, against a stand-in PVE::Notify that records the call (or fails)
mkdir -p /tmp/mock/PVE
cat >/tmp/mock/PVE/Notify.pm <<'PM'
package PVE::Notify;
sub notify { die "no target\n" if $ENV{MOCK_FAIL}; open my $f, '>', '/tmp/pve-notify'; print $f join('|', $_[0], $_[1], $_[2]{body}, $_[3]{type}), "\n"; }
1;
PM
printf '#!/bin/sh\ncat >/tmp/mail\n' >/tmp/sendmail; chmod +x /tmp/sendmail; cp /tmp/sendmail /usr/sbin/sendmail
PERL5LIB=/tmp/mock bash /repo/package/usr/lib/pve-microvm/notify-pve "hello" || fail notifier
grep -qx 'error|pve-microvm-alert|hello|microvm-patch' /tmp/pve-notify && [ ! -e /tmp/mail ] || fail "notify call"
MOCK_FAIL=1 PERL5LIB=/tmp/mock bash /repo/package/usr/lib/pve-microvm/notify-pve "hello" 2>/dev/null
grep -q 'pve-microvm needs attention' /tmp/mail || fail "mail fallback"
ok "default notifier calls PVE::Notify and falls back to mail"
rm -rf /tmp/tpl; PVE_NOTIFY_TEMPLATES=/tmp/tpl PERL5LIB=/tmp/mock bash /repo/package/usr/lib/pve-microvm/notify-pve "hello" || fail "notifier with templates"
grep -qx '{{title}}' /tmp/tpl/pve-microvm-alert-subject.txt.hbs && grep -q '{{body}}' /tmp/tpl/pve-microvm-alert-body.txt.hbs || fail "notification template not written"
echo custom >/tmp/tpl/pve-microvm-alert-body.txt.hbs; PVE_NOTIFY_TEMPLATES=/tmp/tpl PERL5LIB=/tmp/mock bash /repo/package/usr/lib/pve-microvm/notify-pve "hello"
[ "$(cat /tmp/tpl/pve-microvm-alert-body.txt.hbs)" = custom ] || fail "an existing template was overwritten"
PVE_NOTIFY_TEMPLATES=/proc/nonexistent/x PERL5LIB=/tmp/mock bash /repo/package/usr/lib/pve-microvm/notify-pve "hello" || fail "an unwritable template directory must not stop the page"
ok "the notification template is written once, never overwritten, and an unwritable directory does not stop the page"

mkdir -p /tmp/debs /var/lib/vz/template/qemu /etc/pve-microvm
echo fake-guest-kernel >/var/lib/vz/template/qemu/vmlinuz-slim
printf '#!/bin/sh\necho "$1" >>/tmp/notified\n' >/etc/pve-microvm/notify; chmod +x /etc/pve-microvm/notify
(cd /tmp/debs && apt-get update -qq && apt-get download -qq qemu-server=9.2.11 qemu-server=9.2.13 qemu-server=9.2.24) >/dev/null || fail "download"
deb() { echo /tmp/debs/qemu-server_"$1"_*.deb; }

dpkg -i /repo/dist/*.deb >/tmp/install.log 2>&1 || { cat /tmp/install.log; fail install; }
pristine && [ -f /run/pve-microvm.pending ] && grep -q 'not patched' /tmp/notified || { cat /tmp/install.log; fail "unattended install must not patch"; }
ok "unattended install changes nothing, marks pending, notifies"

echo n | script -qec 'env -u DEBIAN_FRONTEND pve-microvm apply' /dev/null >/tmp/n.log; pristine || fail "answer n still patched"
grep -q 'Apply it now' /tmp/n.log || { cat /tmp/n.log; fail "no prompt"; }
ok "asks, and 'n' changes nothing"
echo y | script -qec 'env -u DEBIAN_FRONTEND pve-microvm apply' /dev/null >/tmp/y.log
[[ $(state) == applied* ]] || { cat /tmp/y.log; fail "answer y did not patch"; }
[ ! -e /run/pve-microvm.pending ] || fail "pending marker left"
b=$(ls -d /var/lib/pve-microvm/backups/*-9.2.11-unpatched* | tail -1)
grep -q fake-guest-kernel "$b/guest-kernels/vmlinuz-slim" || fail "guest kernel not backed up"
mkdir /tmp/x && tar -C /tmp/x -xf "$b/files.tar" && ! grep -rq microvm /tmp/x || fail "backup is not unpatched"
ok "'y' patches after backing up the unpatched files and guest kernels"

n=$(nbackups); pve-microvm apply >/dev/null || fail "second apply"; [ "$(nbackups)" = "$n" ] || fail "no-op made a backup"
ok "second apply is a no-op"

# an earlier version of the patch (without the USB hunks) gets replaced, after asking
awk '/^--- a\/PVE\/QemuServer\/USB.pm/{exit} {print}' /usr/lib/pve-microvm/patches/qemu-server-9.2.11.patch >/tmp/old.patch
pve-microvm revert >/dev/null && patch -p1 -d /usr/share/perl5 -s --no-backup-if-mismatch </tmp/old.patch
cp /tmp/old.patch /var/lib/pve-microvm/applied.patch; rm -f /run/pve-microvm.pending
pve-microvm apply >/dev/null; grep -q machine_type_is_microvm /usr/share/perl5/PVE/QemuServer/USB.pm && fail "replaced unattended"
[ -f /run/pve-microvm.pending ] || fail "old patch not reported"
pve-microvm apply --yes >/tmp/rep.log || { cat /tmp/rep.log; fail replace; }
grep -q machine_type_is_microvm /usr/share/perl5/PVE/QemuServer/USB.pm || { cat /tmp/rep.log; fail "not replaced"; }
ok "an older applied patch is replaced, only after a yes"

dpkg -i "$(deb 9.2.11)" >/tmp/re.log 2>&1 || fail "reinstall failed"
pristine && [ -f /run/pve-microvm.pending ] || { cat /tmp/re.log; fail "trigger did not report pending"; }
ok "reinstalling qemu-server fires the trigger, which waits instead of patching"
pristine || fail "expected pristine files"
echo y | script -qec "env -u DEBIAN_FRONTEND dpkg -i $(deb 9.2.11)" /dev/null >/tmp/int.log
grep -q 'Apply it now' /tmp/int.log && [[ $(state) == applied* ]] || { cat /tmp/int.log; fail "prompt inside dpkg"; }
ok "at a terminal, dpkg pauses at the prompt and patches on 'y'"

dpkg --force-depends -i "$(deb 9.2.13)" >/tmp/br.log 2>&1 || { cat /tmp/br.log; fail "dpkg must stay clean when no patch applies"; }
pristine && [ -f /run/pve-microvm.broken ] && grep -q 'no patch applies' /tmp/notified || { cat /tmp/br.log; fail "broken case"; }
[ "$(dpkg-query -W -f='${db:Status-Abbrev}' pve-microvm-local | tr -d ' ')" = ii ] || fail "package state"
ls -d /var/lib/pve-microvm/backups/*-9.2.13-no-patch-applies >/dev/null || fail "no copy of the new files"
ok "9.2.13: no patch applies, nothing changed, notified, new files saved, dpkg clean"

pve-microvm restore "$(basename "$b")" >/dev/null && fail "restored files from another version"
pristine || fail "refused restore changed files"
ok "refuses to restore a backup from a different qemu-server version"

mkdir -p /etc/pve-microvm/patches
perl -e 'use PVE::QemuServer;' 2>/dev/null || ok "(9.2.13 forced in without dependencies)"
# a real upgrade: drop the image's version pins and let apt bring the dependencies
rm -f /etc/apt/preferences.d/pin-test-node
apt-get install -y -qq --no-install-recommends qemu-server=9.2.24 >/tmp/up.log 2>&1 || { tail -30 /tmp/up.log; fail "upgrade"; }
pristine && [ -f /run/pve-microvm.pending ] || { tail -30 /tmp/up.log; fail "upgrade should leave it pending"; }
ok "apt upgrade to 9.2.24 leaves the files unpatched and pending"
cp /usr/lib/pve-microvm/patches/qemu-server-9.2.24.patch /etc/pve-microvm/patches/fixed.patch
pve-microvm apply --yes >/tmp/fx.log || { cat /tmp/fx.log; fail "apply after upgrade"; }
grep -q 'applied fixed.patch' /tmp/fx.log || fail "/etc patch not preferred"
ok "9.2.24 patches, and a patch dropped in /etc/pve-microvm/patches is used first"

rm /etc/pve-microvm/patches/fixed.patch
pve-microvm revert >/dev/null && pristine || fail revert
ok "revert returns the packaged files"
pve-microvm apply --yes >/dev/null; u=$(ls /var/lib/pve-microvm/backups | grep -- '-9.2.24-unpatched' | tail -1)
pve-microvm restore "$u" >/dev/null && pristine || fail restore
ok "restore returns the files from a backup"

pve-microvm apply --yes >/dev/null
dpkg -r pve-microvm-local >/tmp/rm.log 2>&1 || { cat /tmp/rm.log; fail remove; }
pristine || fail "removal left the patch"
ok "removing the package backs the patch out"
