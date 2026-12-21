#!/bin/sh
# Build dist/pve-microvm-local_<version>_all.deb. Needs only dpkg-deb.
set -eu
cd "$(dirname "$0")"
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
cp -r package/. "$tmp/"
find "$tmp" -name __pycache__ -type d -prune -exec rm -rf {} +  # never ship byte code from a local test run
# the guides are the skills: the real file is .claude/skills/pve-ctr-NAME/SKILL.md and NAME.md beside it is a link, as in the repository
doc=$tmp/usr/share/doc/pve-microvm-local
for f in docs/examples/backup-tasks/*.conf; do install -D -m 644 "$f" "$doc/examples/backup-tasks/$(basename "$f")"; done
for s in backups storage; do
  install -D -m 644 ".claude/skills/pve-ctr-$s/SKILL.md" "$doc/skills/pve-ctr-$s/SKILL.md"
  ln -s "skills/pve-ctr-$s/SKILL.md" "$doc/$s.md"
done
install -d "$tmp/usr/lib/pve-microvm/patches"
install -m 644 patches/*.patch "$tmp/usr/lib/pve-microvm/patches/"
# our own guest kernel and init, when they have been built: pve-ctr-setup node copies them to the template directory
for f in kernel/output/vmlinuz-slim ctr-init/output/ctr-init.gz; do
    if [ -f "$f" ]; then install -D -m 644 "$f" "$tmp/usr/share/pve-microvm/boot/$(basename "$f")"; else echo "note: $f not built; the package will not carry it" >&2; fi
done
chmod -R u=rwX,go=rX "$tmp"
chmod 755 "$tmp/DEBIAN/postinst" "$tmp/DEBIAN/prerm" "$tmp/usr/sbin/pve-microvm" "$tmp/usr/sbin/pve-ctr" "$tmp/usr/sbin/pve-ctr-setup" "$tmp/usr/sbin/pve-ctr-logd" "$tmp/usr/sbin/pve-ctr-backup" "$tmp/usr/lib/pve-microvm/notify-pve"
mkdir -p dist
dpkg-deb --root-owner-group --build "$tmp" "dist/pve-microvm-local_$(sed -n 's/^Version: //p' package/DEBIAN/control)_all.deb"
