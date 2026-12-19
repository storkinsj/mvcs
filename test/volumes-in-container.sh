#!/bin/bash
# Volume paths in hostile or awkward images, microVM under TCG. Needs network for the image.
#   docker run --rm -v "$PWD":/repo:ro IMAGE bash /repo/test/volumes-in-container.sh
set -uo pipefail
apt-get update -qq >/dev/null
apt-get install -y -qq --no-install-recommends skopeo umoci e2fsprogs python3 binutils >/dev/null 2>&1
ctr() { python3 -I /repo/package/usr/sbin/pve-ctr "$@" >/dev/null; }
boot() { python3 -I /repo/test/boot-ctr.py "$1" /repo >"$1.log" 2>&1 || true; }
failed=0
want() { if grep -qE -- "$2" "$1.log"; then echo "ok: $3"; else echo "FAIL: $3"; strings "$1.log" | grep -E 'PROBE|ctr-init|rror' | tail -8; failed=1; fi; }
refuse() { if grep -qE -- "$2" "$1.log"; then echo "FAIL: $3"; strings "$1.log" | grep -E "$2" | tail -3; failed=1; else echo "ok: $3"; fi; }

skopeo copy --quiet docker://docker.io/library/nginx:alpine oci-archive:/tmp/nginx.tar
# an image that plants symlinks where volumes and the init's staging directory go
skopeo copy --quiet oci-archive:/tmp/nginx.tar oci:/tmp/layout:latest
umoci unpack --image /tmp/layout:latest /tmp/bundle >/dev/null 2>&1
r=/tmp/bundle/rootfs
mkdir -p $r/bundle $r/elsewhere $r/srv/real
echo from-the-image >$r/bundle/marker
echo seeded >$r/srv/real/seed
ln -s /bundle $r/grab
ln -s /srv/real $r/linked
ln -s / $r/everything
umoci repack --image /tmp/layout:evil /tmp/bundle >/dev/null 2>&1
skopeo copy --quiet oci:/tmp/layout:evil oci-archive:/tmp/evil.tar
# and one that also plants a link where the init stages volumes
rm -rf /tmp/bundle; umoci unpack --image /tmp/layout:evil /tmp/bundle >/dev/null 2>&1
ln -s /elsewhere /tmp/bundle/rootfs/.ctr-data
umoci repack --image /tmp/layout:staged /tmp/bundle >/dev/null 2>&1
skopeo copy --quiet oci:/tmp/layout:staged oci-archive:/tmp/staged.tar

ctr build /tmp/evil.tar /tmp/grab --name grab --volume /grab --data-size 1 -- sh -c 'echo "PROBE grab=$(ls /grab | tr "\n" " ")"'
boot /tmp/grab
want /tmp/grab "PROBE grab=marker$" "a symlinked volume stays inside the image (not the init's files)"

ctr build /tmp/staged.tar /tmp/linked --name linked --volume /linked --data-size 1 -- sh -c \
    'echo "PROBE seed=$(cat /srv/real/seed) count=$(cat /linked/count 2>/dev/null || echo none)"; echo 1 >/linked/count'
boot /tmp/linked; want /tmp/linked "PROBE seed=seeded count=none" "a volume behind a symlink is filled from its target"
boot /tmp/linked; want /tmp/linked "PROBE seed=seeded count=1" "and keeps its data, although the image ships /.ctr-data as a link"

ctr build /tmp/evil.tar /tmp/all --name all --volume /everything --data-size 1 -- sh -c 'echo PROBE ran'
boot /tmp/all
want /tmp/all "ctr-init: prepare" "a volume that links to / is refused"
refuse /tmp/all "PROBE ran" "and the workload does not start"

# volume names that differ only by the old temporary suffix
ctr build /tmp/nginx.tar /tmp/one --name one --volume /srv/app.new --data-size 1 -- sh -c 'echo precious >/srv/app.new/f'
boot /tmp/one
ctr build /tmp/nginx.tar /tmp/two --name two --volume /srv/app --volume /srv/app.new --data-size 1 -- \
    sh -c 'echo "PROBE kept=$(cat /srv/app.new/f 2>/dev/null || echo LOST)"'
cp /tmp/one/data.img /tmp/two/data.img
boot /tmp/two
want /tmp/two "PROBE kept=precious" "filling a new volume leaves /srv/app.new's data alone"
exit $failed
