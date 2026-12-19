#!/bin/bash
# Volumes on NFS (NFS-Ganesha in this container), microVM under TCG. The storage card must be
# invisible to the workload. Needs network for the image.
#   docker run --rm --cap-add DAC_READ_SEARCH -v /srv -v "$PWD":/repo:ro IMAGE bash /repo/test/storage-in-container.sh
set -euo pipefail
apt-get update -qq >/dev/null
apt-get install -y -qq --no-install-recommends skopeo umoci e2fsprogs python3 binutils nfs-ganesha nfs-ganesha-vfs >/dev/null 2>&1
ganesha.nfsd -v | head -2
ctr() { python3 -I /repo/package/usr/sbin/pve-ctr "$@"; }
want() { grep -qE -- "$2" "$1.log" || { strings "$1.log" | tail -40; tail -20 /tmp/ganesha.log; echo "FAIL: '$2' not in console of $1"; exit 1; }; echo "ok: $3"; }
# /srv must be a volume: the VFS backend cannot export overlayfs or tmpfs
mkdir -p /srv/vol /var/run/ganesha
serve() { # minor versions
    pkill ganesha.nfsd 2>/dev/null && sleep 3 || true
    cat >/tmp/ganesha.conf <<CONF
NFS_CORE_PARAM { Protocols = 4; allow_set_io_flusher_fail = true;
                 Enable_UDP = false; Enable_RQUOTA = false; Enable_NLM = false; }
NFSv4 { Graceless = true; Minor_Versions = $1; }
EXPORT { Export_Id = 1; Path = /srv/vol; Pseudo = /vol; Protocols = 4; Transports = TCP;
         Access_Type = RW; Squash = No_Root_Squash; SecType = sys; FSAL { Name = VFS; } }
CONF
    ganesha.nfsd -f /tmp/ganesha.conf -L /tmp/ganesha.log -p /var/run/ganesha/pid
    sleep 5
    pgrep -f ganesha.nfsd >/dev/null || { tail -20 /tmp/ganesha.log; echo "FAIL: ganesha did not start"; exit 1; }
}
# build options that put the volumes on the test server
nfs() { echo "--nfs 10.9.0.2:/vol --storage-ip 10.9.0.15/24 --storage-mac 52:54:00:00:00:02 --folder $1 --nfs-version $2"; }
boot() {
    STORAGE_MAC=52:54:00:00:00:02 python3 -I /repo/test/boot-ctr.py "$1" /repo >"$1.log" 2>&1 ||
        { strings "$1.log" | tail -40; tail -20 /tmp/ganesha.log; echo "FAIL: boot $1"; exit 1; }
}
skopeo copy --quiet docker://docker.io/library/nginx:alpine oci-archive:/tmp/nginx.tar
for run in "4.1 1,2" "4.0 0"; do
    read -r version minors <<<"$run"
    rm -rf /srv/vol/* /tmp/nfs
    serve "$minors"
    ctr build /tmp/nginx.tar /tmp/nfs --name nfs $(nfs web "$version") --volume /usr/share/nginx/html --data-size 1 -- sh -c '
        f=/usr/share/nginx/html/count; n=$(($(cat $f 2>/dev/null || echo 0) + 1)); echo $n >$f
        echo "PROBE boot=$n"
        grep " /usr/share/nginx/html nfs4 " /proc/mounts | grep -o "vers=[0-9.]*" | sed "s/^/PROBE /"
        echo "PROBE links=$(ls /sys/class/net | tr "\n" " ")"
        ip -4 -o addr | grep -q 10.9.0 && echo PROBE storage-address-visible || echo PROBE no-storage-address
        ip route | grep -q 10.9.0 && echo PROBE storage-route-visible || echo PROBE no-storage-route
        nc -w 5 10.9.0.2 2049 </dev/null && echo PROBE server-reached || echo PROBE server-unreachable' >/dev/null
    [ ! -e /tmp/nfs/data.img ] || { echo "FAIL: data disk built for an NFS volume"; exit 1; }
    boot /tmp/nfs
    want /tmp/nfs "PROBE boot=1" "NFS $version: volume mounted and writable"
    want /tmp/nfs "PROBE vers=$version" "NFS $version negotiated"
    want /tmp/nfs "PROBE links=eth[01] lo" "workload sees one network card"
    want /tmp/nfs "PROBE no-storage-address" "no storage address in the workload"
    want /tmp/nfs "PROBE no-storage-route" "no storage route in the workload"
    want /tmp/nfs "PROBE server-unreachable" "workload cannot connect to the NFS server on the storage network"
    boot /tmp/nfs
    want /tmp/nfs "PROBE boot=2" "NFS $version: data survives a restart"
    [ -f '/srv/vol/web/usr%2Fshare%2Fnginx%2Fhtml/index.html' ] && echo "ok: new volume was filled from the image, on the server"
done

# a server limited to 4.0 must refuse 4.1 clients
serve 0
ctr build /tmp/nginx.tar /tmp/refused --name refused $(nfs refused 4.1) --volume /data -- sh -c 'echo PROBE ran' >/dev/null
boot /tmp/refused
want /tmp/refused "ctr-init: storage: mount" "a 4.0-only server refuses a 4.1 mount"
! grep -q "PROBE ran" /tmp/refused.log && echo "ok: the workload does not start without its volume"

# another folder of the same export starts empty and leaves the first alone
echo 7 >'/srv/vol/web/usr%2Fshare%2Fnginx%2Fhtml/count'
ctr build /tmp/nginx.tar /tmp/other --name other $(nfs other 4.0) --volume /usr/share/nginx/html -- sh -c \
    'echo "PROBE count=$(cat /usr/share/nginx/html/count 2>/dev/null || echo none)"' >/dev/null
boot /tmp/other
want /tmp/other "PROBE count=none" "a second container gets its own folder"
[ "$(cat '/srv/vol/web/usr%2Fshare%2Fnginx%2Fhtml/count')" = 7 ] && echo "ok: the first folder is untouched"
