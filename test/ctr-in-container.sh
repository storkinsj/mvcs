#!/bin/bash
# End to end: OCI image -> disks -> microVM (TCG). Needs network for the images.
set -euo pipefail
apt-get update -qq >/dev/null
apt-get install -y -qq --no-install-recommends skopeo umoci e2fsprogs python3 binutils postgresql-client >/dev/null 2>&1
ctr() { python3 -I /repo/package/usr/sbin/pve-ctr "$@"; }
boot() {
    local rc=0 start=$SECONDS
    python3 -I /repo/test/boot-ctr.py "$1" /repo "${@:2}" >"$1.log" 2>&1 || rc=$?
    [ $rc = 0 ] || { strings "$1.log" | tail -40; echo "FAIL: boot $1 (status $rc after $((SECONDS - start))s)"; exit 1; }
}
want() { grep -qE -- "$2" "$1.log" || { tail -30 "$1.log"; echo "FAIL: '$2' not in console of $1"; exit 1; }; echo "ok: $3"; }
pull() { skopeo copy --quiet "docker://docker.io/$1" "oci-archive:/tmp/$2.tar"; }

pull library/nginx:alpine nginx
ctr build /tmp/nginx.tar /tmp/web --name nginx --volume /usr/share/nginx/html --data-size 1 >/dev/null
boot /tmp/web --expect "Welcome to nginx"
want /tmp/web "TEST fetched: ok" "nginx serves over DHCP network; page came from the freshly filled volume"
want /tmp/web "power button" "power button reaches ctr-init"
want /tmp/web "container exited: status 0" "nginx stopped cleanly and the VM powered off"

echo "kept across boots" >/tmp/marker
store='usr%2Fshare%2Fnginx%2Fhtml'
debugfs -w -R "rm $store/index.html" /tmp/web/data.img >/dev/null 2>&1
debugfs -w -R "write /tmp/marker $store/index.html" /tmp/web/data.img >/dev/null 2>&1
debugfs -w -R "sif $store/index.html mode 0100644" /tmp/web/data.img >/dev/null 2>&1
boot /tmp/web --expect "kept across boots"
want /tmp/web "TEST fetched: ok" "data on the volume survives a restart and is not overwritten by the image"

ctr build /tmp/nginx.tar /tmp/probe --name probe --env GREETING="two words, and a comma" -- \
    sh -c 'echo "PROBE pid=$$ uid=$(id -u) cwd=$(pwd) host=$(hostname)"; echo "PROBE env=$GREETING"; grep -c nameserver /etc/resolv.conf | sed "s/^/PROBE dns=/"; awk "\$2==\"/\"{print \"PROBE root=\"\$3}" /proc/mounts; ip -o link show lo | grep -o "LOOPBACK,UP" | sed "s/^/PROBE /"; touch /scratch && echo PROBE writable; ls / | grep -c ctr-data' >/dev/null
boot /tmp/probe
want /tmp/probe "PROBE pid=1 uid=0 cwd=/ host=probe" "entrypoint is PID 1 with the right host name"
want /tmp/probe "PROBE env=two words, and a comma" "environment passed through exactly"
want /tmp/probe "PROBE dns=1" "resolv.conf written from DHCP"
want /tmp/probe "PROBE root=overlay" "root is an overlay over the read-only image"
want /tmp/probe "PROBE LOOPBACK,UP" "loopback is up"
want /tmp/probe "PROBE writable" "root is writable (in RAM)"

# nothing persists unless asked for
ctr build /tmp/nginx.tar /tmp/ephemeral --name ephemeral -- \
    sh -c 'if [ -e /var/mark ]; then echo PROBE kept; else echo PROBE fresh; fi; touch /var/mark' >/dev/null
sum=$(sha256sum /tmp/ephemeral/root.img)
boot /tmp/ephemeral; boot /tmp/ephemeral
want /tmp/ephemeral "PROBE fresh" "the container root is discarded on restart"
[ "$(sha256sum /tmp/ephemeral/root.img)" = "$sum" ] && echo "ok: the root disk is never written"
pull library/postgres:alpine pg
ctr build /tmp/pg.tar /tmp/pg.d --name pg >/tmp/pg.msg
grep -q "NOT persisted" /tmp/pg.msg && [ ! -e /tmp/pg.d/data.img ] || { cat /tmp/pg.msg; echo "FAIL: declared volume"; exit 1; }
echo "ok: an image's declared volume is reported, not persisted"

# a database that must keep its data
ctr build /tmp/pg.tar /tmp/db --name db --env POSTGRES_PASSWORD=test --volume /var/lib/postgresql --data-size 1 >/dev/null 2>&1 || true
if ! grep -q '"/var/lib/postgresql"' /tmp/db/build.json; then echo "FAIL: db build"; exit 1; fi
sql() { echo "PGPASSWORD=test PGCONNECT_TIMEOUT=3 psql -h 127.0.0.1 -p 18080 -U postgres -tAc \"$1\""; }
TEST_PORT=5432 TEST_CMD="$(sql 'create table kept(v text); insert into kept values (1234)')" boot /tmp/db
want /tmp/db "TEST command ok" "postgres initialises its volume and accepts writes"
want /tmp/db "database system is shut down" "the power button shuts postgres down cleanly"
TEST_PORT=5432 TEST_CMD="$(sql 'select v from kept')" boot /tmp/db
want /tmp/db "TEST command ok: 1234" "the row is still there after the VM restarts"

pull nginxinc/nginx-unprivileged:alpine unpriv
ctr build /tmp/unpriv.tar /tmp/unpriv.d --name unpriv >/dev/null
boot /tmp/unpriv.d --expect "Welcome to nginx"
want /tmp/unpriv.d "TEST fetched: ok" "an image with a non-root User serves and logs to the console"

ctr build /tmp/nginx.tar /tmp/stubborn --name stubborn --stop-timeout 3 -- \
    sh -c 'trap "" TERM QUIT; echo PROBE ready; exec sleep 600' >/dev/null
python3 -I - <<'PY'
import re
p = "/repo/test/boot-ctr.py"
src = open(p).read().replace('if expect:\n    threading', 'threading.Timer(20, power).start()\nif expect:\n    threading')
open("/tmp/boot-stubborn.py", "w").write(src)
PY
python3 -I /tmp/boot-stubborn.py /tmp/stubborn /repo >/tmp/stubborn.log 2>&1 || { tail -20 /tmp/stubborn.log; echo "FAIL: stubborn boot"; exit 1; }
want /tmp/stubborn "stop timeout reached" "a process ignoring the stop signal is killed after the timeout"

# what a root workload is left with
ctr build /tmp/nginx.tar /tmp/boundary --name boundary --env SECRET=hunter2 --volume /data/keep --data-size 1 -- sh -c '
    try() { n=$1; shift; if "$@" >/dev/null 2>&1; then echo "PROBE $n allowed"; else echo "PROBE $n denied"; fi; }
    grep CapBnd /proc/self/status | sed "s/^/PROBE /"
    try mknod mknod /tmp/disk b 254 0
    try netns unshare -n true
    try userns unshare -U true
    try mount mount -t tmpfs x /mnt
    try link ip link add d0 type dummy
    try sysctl sh -c "echo 1 >/proc/sys/net/ipv4/ip_forward"
    try disk sh -c "ls /dev/vda || ls /dev/vdb || ls /dev/mem"
    echo "PROBE firmware=$(ls /sys/firmware | wc -l)"
    echo "PROBE procs=$(ls /proc | grep -c "^[0-9]")"
    try volume sh -c "echo x >/data/keep/f"' >/dev/null
boot /tmp/boundary
want /tmp/boundary "PROBE CapBnd:.*00000000a00425fb" "root holds only the reduced capability set"
for what in mknod netns userns mount link sysctl disk; do
    want /tmp/boundary "PROBE $what denied" "workload: $what denied"
done
want /tmp/boundary "PROBE firmware=0" "the config blob (with its environment) is hidden from the workload"
want /tmp/boundary "PROBE volume allowed" "the mounted volume is writable"
