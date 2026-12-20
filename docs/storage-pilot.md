# Storage pilot: CephFS served by NFS-Ganesha (written 2026-12-05)

Goal: one NFS interface for container volumes, used by the microVM and never by the workload.
Pilot on node3 only, test data only. Of "Steps on the cluster", steps 1, 2, 3 and 5 are done.

## Built and tested locally (QEMU microvm under TCG on the dev VM)

- The workload runs under crun 1.31 as an OCI container inside the microVM: own pid, mount, ipc,
  uts and cgroup namespaces, Docker's default capabilities minus MKNOD, private /dev, read-only
  /sys and /proc/sys, config blob hidden. The kernel has no user namespaces.
- `storage` in the config blob: the card with that MAC is moved to a private network namespace,
  and this container's folder of the export is mounted from there. The workload sees one card and no storage route.
- Tests: `test/ctr-in-container.sh`, and `test/storage-in-container.sh` against NFS-Ganesha 6.5
  (VFS backend, not CephFS). NFS 4.1 and 4.0 both work; a 4.0-only server refuses 4.1.

Not covered: no seccomp profile; no way yet to grant an image extra privileges; CephFS backend;
performance; behaviour when the server goes away (the mount is `hard`, so I/O and shutdown wait).

## `pve-ctr` (package 0.7.1 installed on node3 only; 0.8.0 adds the quota, see below)

    pve-ctr create 9002 postgres:alpine --volume /var/lib/postgresql \
        --nfs SERVER:/EXPORT --storage-ip ADDRESS/BITS [--folder NAME]

- Adds `net1` on `ctrstor` (`--storage-vnet`), puts `GROUP ctr-nfs -i net1` above `ctr-default`,
  and mounts with NFS 4.0 unless `--nfs-version 4.1`.
- Each container gets its own folder in the export (default `VMID-NAME`). No data disk and no
  deletion protection: destroying the VM leaves the folder, and `--folder` attaches it again.
- Refuses: a storage VNet with a gateway; a `ctr-nfs` group accepting anything but outbound TCP
  2049, or not naming the server; a folder or storage address another VM in the cluster uses.
- `pve-ctr check` applies the same rules to existing VMs.

Tested: `test/pve-ctr-checks.py` (stand-in API), `test/storage-in-container.sh` (`build` with these
options, real Ganesha), PVE's own parser reading the firewall file (pve-firewall 6.0.9), and guest
card names with two cards in PVE's order under QEMU (`net0` is `eth0`). Not tested: `create` on a
node.

## Layout: one NFS server per node (decided 2026-12-05)

- Each node runs its own Ganesha for its own containers, all at the same local address 10.4.0.3 on `ctrstor`
  (a Simple zone with no uplink). Storage traffic between nodes is Ceph's, on its own network.
- File data goes from each Ganesha straight to the OSDs; metadata goes through the active MDS.
- The Ganesha instances do not share state. One writer per folder (`pve-ctr` refuses a second). Restart of a
  container on another node after a failure is untested; a live move was tested 2026-12-20 (see "Moving a container").
- `pve-ctr` does not resolve firewall aliases, so with `nfs-server` in the `ctr-nfs` rule it cannot check that
  the rule names the server given.

## Limits of the pilot

- CVE-2026-123042 (NFSv4.1) is unfixed in Debian 13's Ganesha 6.5-5. Pilot with `Minor_Versions = 0`
  and mount with `version: "4.0"`. That this avoids the bug is an inference from its description.
- 9P stays off (`Protocols = 4`).
- The export is unauthenticated with No_Root_Squash. So `Bind_addr` must be 10.4.0.3 only and clients limited
  to 10.4.0.0/24 (host firewalls are off). Nodes no longer route (see your site's network notes), but a LAN
  machine that routes 10.4.0.3 via the node's own address would probably still be delivered to it (untested).
- One export for all containers lets a compromised microVM *kernel* read other containers' folders.
  Before real data: one export per container, restricted to its address, with IP filtering.

## Steps on the cluster

Each needs approval of the exact commands, with syntax checked on node3 first.

| # | Step | Where | Undo |
|---|---|---|---|
| 1 | **Done 2026-12-05.** VNet `ctrstor` in Simple zone `ctrlocal` (no uplink); security group `ctr-nfs` and alias `nfs-server` | user, in the UI | delete them |
| 2 | **Done 2026-12-05.** node3 has 10.4.0.3 on `ctrstor` from `/etc/network/interfaces.d/zz-ctrstor-host` | node3 | delete the file; `ip addr del 10.4.0.3/24 dev ctrstor` |
| 3 | **Done 2026-12-06.** Ceph key migration finished (a site-specific note); MDS on node3; pools `ctrfs_metadata` (16 PGs) and `ctrfs_data` (32 PGs), both size 3 on `slow_rule`, no storage entry; filesystem `ctrfs`. HEALTH_OK. Originally: first look at Ceph's existing HEALTH_ERR (insecure auth key types). Then metadata server and a small CephFS (`pveceph mds create`, `pveceph fs create`). Changes the shared Ceph cluster: new daemon, new pools | cluster | remove storage entry, destroy the filesystem and its pools, destroy the MDS |
| 4 | **Done 2026-12-06** (see below). Install `nfs-ganesha` and `nfs-ganesha-ceph` (6.5-5); Ceph key limited to a pilot directory; config as above | node3 | purge packages, delete key |
| 5 | **Done 2026-12-05.** New kernel and initrd installed; VM 9001 restarted, data intact, isolation checked, `pve-ctr check` passed. Old pair in `/root/ctr-boot-backup-20261205`. Later the same day: package 0.7.1 and the init with the review fixes installed, 9001 restarted and rechecked; previous pair in `/root/ctr-boot-backup-20261205-2` | node3 | copy the old pair back |
| 6 | Test VM with a volume: isolation checks, restart, then postgres benchmark against its RBD disk | node3 | destroy the VM |

Step 5 can be done on its own, ahead of the storage work.

## Quota per container (built 2026-12-06, package 0.8.0, not installed on any node)

Each container's folder is a CephFS subvolume with a size limit, 32 GiB unless `--quota GiB`.

- `pve-ctr create --nfs` makes the subvolume on the node before the VM exists (`ceph fs subvolumegroup create ctrfs ctr`,
  then `ceph fs subvolume create ctrfs NAME --group_name ctr --size BYTES --mode 0700`) and puts its real path
  (`NAME/<uuid>`) in the config blob as `subpath`. ctr-init mounts that directory and no longer makes the
  folder when `subpath` is set, so a guest cannot make an unlimited one. If the VM is not created, a subvolume made
  by that run is removed again.
- An existing subvolume (`--folder`) is reused with its limit; one without a limit is refused.
- `pve-ctr check` fails a folder that is not a subvolume with a limit.
- Ganesha's export must have Path `/volumes/ctr` (pseudo path e.g. `/ctr`, used in `--nfs SERVER:/ctr`).
- The limit is enforced by the Ganesha host's CephFS client; it may overshoot slightly, and limits space only,
  not file count or speed.
- Tested: `test/pve-ctr-checks.py` against a stand-in for `ceph fs`. Not tested: real `ceph fs subvolume`
  calls, ctr-init's `subpath` mount (the Go builds and vets; `test/storage-in-container.sh` still takes the old path),
  a write past the limit.

## Ganesha on node3 (installed 2026-12-06)

- Packages `nfs-ganesha`, `nfs-ganesha-ceph` 6.5-5. Config `/etc/ganesha/ganesha.conf` (0600; holds the key of
  `client.ganesha-node3`, which `ceph fs authorize ctrfs client.ganesha-node3 /volumes/ctr rw` limited to
  that path); the packaged example is `ganesha.conf.dist`. Binds 10.4.0.3:2049 only, NFS 4 over TCP, minor version 0,
  export `/volumes/ctr` as pseudo path `/ctr`, clients 10.4.0.0/24 only, No_Root_Squash.
- Gotcha: Debian starts the service as soon as the package is installed, with the packaged example config, which
  listened on every address (port 2049 and others) for about two minutes until it was stopped. No export was
  defined then. Next node: stop it right after the install, before the config exists, or install with
  `policy-rc.d` denying starts.
- Log shows `gss_principal_init ... CRIT: Cannot acquire credentials for principal nfs`: Kerberos, unused (`SecType = sys`).
- Verified: the MDS lists a session for `ganesha-node3`, Ceph HEALTH_OK. Not yet verified: a mount from a microVM,
  writes, the quota, a restart of the service while a container runs.

## Tests on VM 9002 (postgres, folder on CephFS through Ganesha, 2026-12-06)

- Persistence: 1000 rows written, VM stopped and started, same rows and checksum.
- Quota: with the limit at 1 GiB Postgres wrote until 1.14 GB (about 6% over the limit), then
  `PANIC: could not fsync file "pg_wal/xlogtemp...": Quota exceeded`. The container exited, so the microVM
  powered off, and a restart could not recover while the folder was full. After raising the limit to 32 GiB and
  starting the VM, Postgres recovered and all earlier rows were intact. Lesson: a full folder crashes the
  database (WAL cannot be written) rather than failing one query; an alert before the limit is needed, and a
  limit change needs a VM start if the VM has already powered off. Test VM only.
- Isolation (probe VM 9003, alpine, same export, destroyed afterwards): the workload saw `eth0 lo sit0` only, one
  address (its `ctrnet` one) and the default route on `eth0`; its folder was writable; `mount -t nfs` was refused;
  connections to 10.4.0.3 ports 2049, 22 and 8006 and to `node3` ports 22 and 8006 all failed. Caveats: the
  `node3` results may be a failed name lookup rather than the firewall, and `/proc/mounts` still shows one
  nfs mount line (its own folder). `sit0` is the kernel's tunnel device, not a card.
- Ganesha restart under load (VM 9002, one Postgres session inserting every 0.5 s through the restart): the restart
  itself took 0.1 s; Ganesha was IN GRACE for 90 s (NFS 4.0 recovery). The session survived with no error, writes
  kept going, and one stall of 22 s ended at 10:04:33, five seconds after the grace period ended (10:04:28). My
  reading, not verified: that was a create of a new WAL file, which waits for the end of grace. All earlier rows and
  checksums intact. Not tested: a stop (not restart) of Ganesha, a node reboot, or heavier load.
  A lingering client entry of the destroyed test VM 9003 (10.4.0.21) disappeared with the restart.
- The benchmark is still untested.

## Host firewall, storage network (2026-12-06, node3 only)

- Datacenter rules in `cluster.fw`, `[RULES]`, above the groups:
  `IN ACCEPT -i ctrstor -p tcp -dport 2049` then `IN DROP -i ctrstor`. Policy stays ACCEPT, so nothing else changes.
  They reach every node but only act where the node's own firewall is on: only node3 (`host.fw` `enable: 1`).
  Backups of both files: `/root/fw-backup-20261206` on node3. Undo: `enable: 0` in `host.fw`, delete the two rules.
- Tested from a temporary network namespace on `ctrstor` (10.4.0.50): 2049 connects; 22, 8006, 3128, 111 and ping are
  dropped. After enabling: new SSH, port 8006 on all four nodes, quorum, Ceph and VMs 9001/9002 fine.
- Side effect of any enabled host firewall: connection-tracking INVALID packets to the host are dropped.
- node1, node2 and node4: enable their host firewalls once they have `ctrstor` (zone `ctrlocal` lists node3 only).

## Postgres benchmark (2026-12-06)

pgbench 20 (about 300 MB) from the LAN against two identical microVMs (2 cores, 1 GiB): 9001 keeps its data on a Ceph
RBD disk (`slow-storage`), 9002 on a CephFS subvolume through Ganesha (NFS 4.0, one node, same OSDs). Default
Postgres settings (fsync on). Run one after the other; the cluster was otherwise idle.

| Test | 9001 RBD disk | 9002 NFS on CephFS |
|---|---|---|
| 1 client, write mix, 30 s | 73.6 tps, 13.6 ms | 49.6 tps, 20.1 ms |
| 8 clients, write mix, 60 s (2 runs) | 686 and 692 tps, 11.6 ms | 400 and 432 tps, 18.5-20.0 ms |
| 8 clients, read only, 30 s | 11,906 tps | 12,286 tps |

Reading: reads are the same (cache). Commits, which wait for the WAL to reach storage, take about 6-7 ms longer
on NFS (extra hop through Ganesha and the MDS-managed filesystem), so write throughput is about 60-65% of the RBD
disk. One run each, one client machine, single Ganesha; not tuned (no `nfs` mount options, `wal_sync_method`,
or WAL on another disk examined). Cleanup: pgbench tables dropped on both.

## Where the commit time goes (fio on node3, 2026-12-06)

8 KiB writes, each followed by a sync, 10 s, on a scratch subvolume (removed afterwards): kernel CephFS mount on node3 versus
a kernel NFS 4.0 mount from a network namespace on `ctrstor` through Ganesha 6.5 (FSAL_CEPH). One 4 KiB write to the data pool
takes about 3.2 ms (`rados bench`, 1 thread). Ceph operation counts are deltas of the OSDs' `op_w` and the MDS's
`mds_log.evadd` (journal events) over the run.

| One sync per write | syncs/s | sync latency | OSD writes per sync | MDS journal events per sync |
|---|---|---|---|---|
| direct CephFS, overwrite, fdatasync | 313 | 3.2 ms (p99 8.1) | 1.0 | 0.01 |
| NFS via Ganesha, overwrite, fdatasync | 130 | 7.6 ms (p99 17) | 2.1 | 1.0 |
| NFS via Ganesha, overwrite, fsync | 151 | 6.6 ms (p99 19) | 2.1 | 1.0 |
| NFS via Ganesha, append, fdatasync | 128 | 7.8 ms (p99 11) | 2.0 | 1.0 |
| NFS via Ganesha, append, fsync | 138 | 7.2 ms (p99 10) | 2.0 | 1.0 |

Reading: every synced write through Ganesha makes the MDS journal one event, and that journal write is a second
sequential OSD write, so a commit costs about two Ceph round trips instead of one. The kernel client does not do
this per sync. The sync type and file growth make no difference. It is not network or the guest: the cost is the
FSAL_CEPH sync/commit path flushing caps to the MDS. The libcephfs cache (200 MB, writeback on) cannot hide it
because a sync waits for the flush. Ganesha is a user-space process; kernel memory is not involved.

CORRECTION: an earlier version of this section (commit 1959ba3) reported 20 ms through Ganesha. That run was wrong:
`ip netns exec` gives the command its own mount namespace, so the NFS mount was gone outside it and fio wrote to node3's
local disk. Mount and fio must run in the same `ip netns exec`. The wire capture decoded no NFS operations
(tcpdump 4.99 does not decode NFSv4 compounds here); the Ceph counters were the evidence instead.

Next experiment: Ganesha's VFS backend exporting a kernel CephFS mount (kernel client syncs at one round trip, and
the kernel page cache then holds the data). Nothing that acknowledges a write before it is stable.

### Ganesha's VFS backend over a kernel CephFS mount (2026-12-06, temporary test)

A second Ganesha (own config, own private D-Bus, address 10.4.0.4 on `ctrstor`, NFS 4.0) exported a kernel CephFS mount of a
scratch subvolume with the VFS backend; same fio runs from the test namespace. Package `nfs-ganesha-vfs` 6.5-5 is installed
on node3 (not used by the live service); everything else was removed.

| One sync per write | syncs/s | sync latency | OSD writes per sync | MDS journal events per sync |
|---|---|---|---|---|
| direct CephFS (kernel) | 313 | 3.2 ms | 1.0 | 0.01 |
| Ganesha FSAL_CEPH (live setup) | 130 | 7.6 ms | 2.1 | 1.0 |
| Ganesha VFS over kernel CephFS, overwrite fdatasync | 230 | 4.3 ms (p99 15) | 2.0 | 1.0 |
| same, overwrite fsync | 201 | 4.9 ms | 2.0 | 1.0 |
| same, append fdatasync | 216 | 4.6 ms | 2.0 | 1.0 |

About 40% less commit latency than FSAL_CEPH, still 1.4 ms above direct. The MDS still journals one event per sync, but the
kernel path hides most of its cost. Data check: a 16 MiB random file written with sync through NFS had the same md5 read through
NFS, through the kernel mount, and the original. Not tested: Ganesha or MDS restarts, MDS eviction of the kernel client,
file handles across restarts, quota enforcement through this path, an unreachable Ceph (a hung kernel mount can block
processes on the hypervisor, which a user-space client does not do), memory use of the kernel cache.

## Metadata server standbys and failover (2026-12-06)

- Standby MDS added on node2 and node4 (`pveceph mds create --name HOST`), so `ctrfs` has node3 active and two standbys (node1 left
  out until its ECC question is settled). All MDS daemons listen on the Ceph network (10.1.0.x, `vmbr1`, MTU 9000).
- Failover test with Postgres in VM 9002 inserting every 0.5 s through a single session:
  1. Clean restart of the active MDS (node3): a standby (node2) went replay, reconnect, rejoin, active in about 4 s;
     the write stalled 4.5 s, then continued. No Ganesha restart, no error.
  2. `kill -9` of the active MDS (node2): systemd restarted the same daemon and it took rank 0 again in about 5 s; the
     write stalled 4.9 s. This measured the daemon restarting, not a standby taking over (the first test was the takeover).
  Both: 454 rows written, same session, earlier rows and checksum intact, `HEALTH_OK` afterwards.
  The crash test was my addition; the user had approved a restart only. Not tested: loss of the whole node holding the active
  MDS (beacon grace is longer, 15 s by default), or an MDS failure while the Ganesha host is under heavy load.

## Quota alert (package 0.8.1, installed and enabled on node3 2026-12-06; node1, node2, node4 not yet)

Follows the usual pattern for a node monitor: a systemd timer every minute (`pve-ctr-quota.timer` runs `pve-ctr quota --alert`),
state in `/run/pve-ctr-quota/<vmid>`, mute file `/etc/pve/ctr-quota.mute`, notifications through `PVE::Notify` (template `ctr-quota`,
field `type=ctr-quota`) with mail to root as fallback, and the existing `OnFailure` page for a failing unit.

- Looks at every VM on this node whose config has a folder (so it follows migrations; stopped VMs too, since a full folder powers
  the VM off). Reads `bytes_used` and `bytes_quota` of its subvolume.
- 90% (`QUOTA_ALERT_PCT`): one `error` (your `Alert` matcher: Pushover and mail), a `warning` reminder every 30 minutes (mail
  only), one `info` when back under 85%. Between 85% and 90% it stays quiet and armed.
- `pve-ctr quota` prints the table; `pve-ctr quota --test-notify error` sends a test (pages your phone).
- Tested with a stand-in for `ceph fs` and `PVE::Notify`. On node3: the timer runs every minute (9002 at 2%), and `--test-notify error`
  was sent; the log shows it went to the targets `mail-to-root` and `Pushover`. A real crossing was tested on VM 9002 (limit lowered to
  634 MiB, 92% used): the `error` was sent to `Pushover` and `mail-to-root` within 40 s and arrived on the phone (user confirmed);
  after the limit went back to 32 GiB the state returned to ok within 50 s and the recovery `info` went to `mail-to-root` only.
  Reminders (30 min) and warning routing were not tested.

## Rollout of `ctrstor` and Ganesha to the other nodes (started 2026-12-06)

- Zone `ctrlocal` lists all four nodes (user, UI; SDN Applied): `ctrstor` exists on each, no ports, 10.4.0.3 only where set below.
  Zone `lan` stays node3 only. Host forwarding stayed off through the Apply.
- node2 done: `/etc/network/interfaces.d/zz-ctrstor-host` (same file as node3) plus `ip addr add 10.4.0.3/24 dev ctrstor` (no
  ifreload); Ganesha installed with `/usr/sbin/policy-rc.d` returning 101 so that it never started with the packaged example
  config (removed again afterwards); key `client.ganesha-node2` (`ceph fs authorize ctrfs client.ganesha-node2 /volumes/ctr rw`);
  the same `ganesha.conf` as node3 with that key, mode 600; service enabled. Listens only on 10.4.0.3:2049; MDS shows its session.
- node4 and node1 done the same way (keys `client.ganesha-node4`, `client.ganesha-node1`); all four nodes now serve 10.4.0.3:2049 on their own `ctrstor`.
- Host firewall: node2 done (backup `/root/fw-backup-20261206/host.fw.node2`, 10 min revert timer set and cancelled).
  Probe from a temporary namespace on `ctrstor`: 2049 connects; 22, 8006, 3128, 111 and ping are dropped. The first probe on node2
  reported everything blocked because `nc` is not installed there (and no `tcpdump`); redone with Python sockets. Use those on
  node1, node2 and node4.
- Host firewall on node4 and node1 done the same way (backups `/root/fw-backup-20261206/host.fw.node4` and `.node1`); probe results identical to node2. All four nodes now have `enable: 1` and the two `ctrstor` rules. Ganesha on these nodes has no clients until the microVM
  package is installed there.

## Test containers on node2, node4 and node1 (2026-12-06)

Prerequisites done first: zone `lan` lists all four nodes (the switch ports tag all networks), `pve-microvm` 0.8.2 applied on node1, node2
(qemu-server 9.2.13 patch) and node4 (9.2.11 patch), `umoci` and the boot files on each.

| Node | VM | Folder (1 GiB) | Storage address | Result |
|---|---|---|---|---|
| node2 | 9012 pgtest2 | 9012-pgtest2 | 10.4.0.22 | boots, mounts via node2 Ganesha, Postgres 19 accepts a write |
| node4 | 9014 pgtest4 | 9014-pgtest4 | 10.4.0.24 | same |
| node1 | 9011 pgtest1 | 9011-pgtest1 | 10.4.0.21 | same |

Each container shows up as an NFS client of its own node's Ganesha only. Command:
`pve-ctr create ID postgres:alpine --name N --env POSTGRES_PASSWORD=<random, root-only file> --volume /var/lib/postgresql
--nfs 10.4.0.3:/ctr --storage-ip 10.4.0.X/24 --quota 1 --group svc-postgres --start`.

Lessons: without `--group svc-postgres` the VM firewall drops port 5432 (policy_in DROP), so the first node2 run looked dead although
it was healthy (the group was added afterwards through the API). The hypervisor has no address on VLAN 3, so it never learns a
container's address by ARP; find it by scanning the VLAN for the port, or use a DHCP reservation. Storage addresses must be unique
cluster-wide even though every node uses the same 10.4.0.3 server address.

## Removing a container (pve-ctr 0.9.0)

- `pve-ctr destroy VMID` (on the VM's node): shows what goes, asks you to type the VM id, stops the VM, destroys it with its disks and
  firewall file, then deletes its CephFS folder. `--keep-folder` keeps the data for a new VM (`--folder`), `--yes` skips the question
  (needed from scripts). It refuses VMs that pve-ctr did not make and keeps a folder another VM still uses.
- `pve-ctr folders`: every folder, its VM, how full it is, and **ORPHAN** for folders whose VM was removed, with the exact command to
  remove each one.
- Removing a VM in the web UI does the same as before: the VM goes and the folder stays. That is deliberate (a mis-click must not
  delete a database), and Proxmox has no hook that runs when a VM is destroyed, so the UI cannot be taught to delete the folder.
  Orphans are visible with `pve-ctr folders`.

## Portable setup (pve-microvm-local 0.10.0)

Everything done by hand above is now a script in the package, `pve-ctr-setup` (see `/usr/share/doc/pve-microvm-local/INSTALL.md`):
`status` (read-only), `cluster` (SDN zone and VNet, CephFS and pools, subvolume group, firewall alias, groups and datacenter rules),
`node` (storage address, Ganesha installed without starting, per-node key and config, service, boot files, a metadata server while the cluster has fewer than `MDS_COUNT`; `--mds`/`--no-mds`, `--host-firewall`
with a 10 minute automatic revert). Dry run unless `--apply`; every step checks first. Names and addresses come from `/etc/pve-ctr.conf`.
The nfs-ganesha, ceph and PVE packages are not bundled; the package depends on python3, skopeo, umoci and e2fsprogs only.
Checked read-only on node3 and node2: every step reports `[ok]` against the hand-built state. Not yet run with `--apply` anywhere;
a fresh cluster is the real test (see the stand-in tests in `test/pve-ctr-setup-checks.py`).

Metadata servers: `cluster` makes one on its own node if none is active (the file system serves nothing without one, and the subvolume group needs one); `node` adds more by default up to `MDS_COUNT`; with a single metadata server `standby_count_wanted` is lowered to 0 so Ceph does not warn forever.

## Rebuild of node3 with the package installer (2026-12-06)

node3 was stripped of everything we had added (ctr VMs stopped, host firewall off, Ganesha purged with its config and key, the
`client.ganesha-node3` Ceph key, the storage address, its metadata server, the guest kernel and init, the package with its patch)
and brought back with `dpkg -i` 0.10.1, `pve-microvm apply --yes`, `pve-ctr-setup node --mds --apply` and
`pve-ctr-setup node --host-firewall --apply` plus `confirm-firewall`. Result: `pve-ctr-setup status` shows 18 of 18 steps ok, the
Ganesha config is identical to node2's apart from user and key, the boot files match byte for byte, the firewall probe gives the
same result as before (only 2049 reaches the hypervisor), VM 9002 came back with its Postgres data (tables `beat` and `persist`)
and takes writes. node1, node2 and node4 and the cluster stayed untouched and HEALTH_OK throughout.

What it found: right after `pveceph mds create` and after `systemctl enable --now nfs-ganesha` the script's re-check ran before the
daemon had registered, so the step reported FAIL although the thing came up seconds later. 0.10.2 waits up to 90 s for a step's
result. The `cluster` half (zone, VNet, CephFS and pools, firewall objects) was only checked read-only, since it is shared by all
nodes; test it with renamed objects through /etc/pve-ctr.conf, not by removing the live ones.

## Settings (pve-microvm-local 0.11.0)

Every name and address is a setting with the same four sources, highest first: flag, environment variable `PVE_CTR_<NAME>`,
`/etc/pve-ctr.conf`, built-in default. `pve-ctr config` and `pve-ctr-setup config` print each setting, its value and its source.
pve-ctr has a flag for each of its seven (`--cephfs`, `--subvolume-group`, `--storage-vnet`, `--vnet`, `--fw-group`, `--storage-group`,
`--quota`) on every subcommand; pve-ctr-setup takes `--set KEY=value`. The table lives in one module (`ctrconf.py`) that both
scripts and the shipped config file are checked against. A container records the CephFS and subvolume group it was made with, so
`destroy` and the quota alert act on the right file system even when the defaults change later. A misspelled key in the file is an
error, not ignored.

## vlan-guard (pve-microvm-local 0.12.0)

`pve-ctr vlan-guard` (timer `pve-ctr-vlanguard`, every 5 minutes on each node) looks at the guest ports (`tap`, `veth`, `fwpr`) with
`bridge -j vlan show` and pages when a NIC carries more than one VLAN. An untagged NIC on a VLAN-aware bridge gets VLANs 2-4094 when
it is plugged, so its guest can join any network by tagging its own frames. One page per NIC even when its `tap` and firewall port both
show it; a reminder every 6 hours; an info when it is gone; `/etc/pve/ctr-vlanguard.mute` silences it. VMs meant to carry several VLANs:
`VLAN_GUARD_ALLOW` (comma separated ids) or `--allow`. The alert gives the `qm set` line and the immediate `bridge vlan del`. A separate
bridge `vmbr2` is not VLAN-aware and has no uplink trunk, so it cannot show up. Not covered: tunnels inside a guest (tailscale, ngrok),
which no bridge setting sees. Checked read-only on all four nodes: no guest port carries more than one VLAN.
Checked live on node2 (2026-12-06): a throwaway veth port `veth9999i0` with VLANs 2-4094 on `vmbr0`, then `systemctl start
pve-ctr-vlanguard.service`: one error notification (delivered by `mail-to-root` and `Pushover`; it reached the phone), no repeat on
the next run; after the port was removed, one info notification (mail only, by the matchers: info is not routed to Pushover) and
silence after that. Nothing was left behind (no port, state or mute file); node2's guests ran throughout.

## pve-ctr-networks (pve-microvm-local 0.13.0)

`pve-ctr-networks` prints a network proposal for every NIC of every VM and changes nothing; `--apply` writes it. Per NIC, not per VM:
an untagged NIC on a VLAN-aware bridge is proposed `tag=GUEST_DEFAULT_TAG` (1 = the main network); NICs that already have a tag, an explicit
`trunks=`, sit on a bridge without VLAN support (a separate bridge `vmbr2`) or on an SDN VNet are left alone. Corrections go in
`/etc/pve/ctr-network-overrides` (`VMID netN TAG|keep`). Only the VM config is written, nothing is restarted; a running VM with a virtio
NIC changes at once, so `--apply` skips running VMs unless `--allow-hotplug` is given. Names for the proposal come
from `GUEST_NETWORK_NAMES` (for example `1=Main,3=Containers`). Dry run against the cluster on 2026-12-06: 25 NICs in 23 VMs,
20 proposed changes, VM 101 and the vmbr2 and SDN NICs unchanged. VMs created by `pve-ctr create` that hold a data disk carry
`protection: 1`, so Proxmox refuses to destroy them until `qm set ID --protection 0`.

0.13.1: a running VM takes the tag at once whatever its NIC model (Proxmox re-plugs the tap port; the guest's link drops and returns;
only a model, MAC, queue or MTU change needs a restart). 0.13.0 wrongly said non-virtio NICs wait for a restart and did not hold
them back: VM 100 (vmxnet3) was changed live on the first `--apply`.

## Automatic storage server and address (pve-microvm-local 0.14.0)

`pve-ctr create ID IMAGE --volume PATH` needs no `--nfs` and no `--storage-ip` any more. The volumes go to a folder on the cluster's own
NFS server (`STORAGE_ADDRESS`, export `/<SUBVOLUME_GROUP>`), the VM gets the first free address of `STORAGE_NET` from .10 up, and the
folder is `ID-NAME` with the default size limit. Both are still overridable (`--nfs`, `--storage-ip`, `--folder`, `--quota`). A data disk
now has to be asked for with `--data-size` (before, `--volume` alone made one). `pve-ctr-setup` names the export after the subvolume
group (it was `/ctr` whatever the group was; unchanged with the default). Two creates at the same moment could pick the same address;
`pve-ctr check` and the next create report it.

First real container made this way: VM 122 `pgsql` on node3 (`postgres:19-alpine`, folder `122-pgsql`, 32 GiB, address 10.4.0.30 given
by hand because it ran on 0.13.1), group `svc-postgres`, password in `/root/ctr-122.pgpass` on node3 (mode 600).

## Image update and rollback (pve-microvm-local 0.15.0)

`pve-ctr update VMID [--image REF] [--env NAME=value] [--force]` pulls the image again, builds a new root disk and swaps it into `virtio0`
with the VM stopped (it is started again if it was running). The data (CephFS folder or data disk), the storage card and the MAC are not
touched. What was set by hand at create (`--env`, a command after `--`) is recorded in the container configuration (`overrides`) and
applied to the new image; containers made before that was recorded get it worked out from the image they came from (fetched by digest),
and the update stops with a message if that image can no longer be fetched. The replaced root disk stays as `unusedN`, with its digest
and args in the VM notes; `pve-ctr rollback VMID` swaps back (and a second rollback goes forward again). Only one earlier root disk is
kept: the next update deletes the one from the update before. Not written: the update timer that does this on a schedule.

### Test plan results (2026-12-07, node3, node4, node2)

- **Step 4, image update and rollback** (throwaway VM 9003, `postgres:17.8-alpine`, automatic storage server and address, 1 GiB folder,
  5000 rows): `pve-ctr update 9003 --image docker.io/library/postgres:17.12-alpine` took 24 s, Postgres reported 17.12, all rows and the
  checksum were identical, the old root disk was kept as `unused0`. `pve-ctr rollback 9003`: Postgres 17.8 again, same rows, a new write
  accepted. A container made before overrides were recorded (VM 9002): `pve-ctr update 9002` worked out its by-hand settings from the
  image it came from (by digest), found the digest unchanged and did nothing; its data was untouched.
- **Step 3, restart via HA** (9003 added with `ha-manager add vm:9003 --state started`): `kill -9` of its QEMU process, running again with
  a new process after 3 s, Postgres crash recovery kept all 5001 rows.
- **Step 5, cold migration** (`ha-manager crm-command relocate vm:9003 node2`, HA does stop, offline migrate, start): running on node2
  after 18 s, the container's NFS client is now on node2's Ganesha at the same storage address, 5001 rows intact, a new write accepted.
  vzdump and restore were tested earlier (2026-12-01, PBS). The throwaway VM, its HA entry and its folder were removed afterwards.
- **Step 2, upgrade and break, on node4** (no containers there). `apt reinstall qemu-server` was not used: the repository now carries only
  9.2.24, so it would have upgraded the node from 9.2.11. Instead `pve-microvm revert` put the packaged files back, then dpkg's trigger was fired
  (`dpkg-trigger --by-package=qemu-server --no-await /usr/share/perl5/PVE/QemuServer.pm`, `dpkg --configure --pending`). Result: the postinst did
  NOT patch by itself (by design a person confirms), set `/run/pve-microvm.pending` and paged ("qemu-server 9.2.11 is not patched; someone
  needs to run: pve-microvm apply", mail and Pushover); `pve-microvm apply --yes` restored files identical to before (same fingerprint of the
  patched files). With the patch file moved away: trigger, `/run/pve-microvm.broken` set, page "no patch applies ... microVMs cannot start", the new
  files saved for rebasing; dpkg exit 0 and `dpkg --audit` empty both times. The patch file was put back, applied again, `dpkg -V` clean.
  The design doc says the trigger re-applies; what was built pages and waits instead.

## Choosing the node (pve-microvm-local 0.16.0)

`pve-ctr create` picks the node unless `--node NAME` says. A node is usable when it is online, not in `NODE_EXCLUDE` (comma separated;
`--node` overrides it), has the memory (the container's plus 2 GiB for the host), and answers the readiness check (over ssh, or locally):
the microvm patch applied, the guest kernel and init present, and, for containers with a folder, `nfs-ganesha` running. The usable node
with the most free memory wins (free = what is left after the larger of the node's real use and the memory promised to its running VMs),
then the one with fewer containers. What was chosen and why is printed; `--dry-run` also shows every node with the reason it is out, runs
all the other checks, and changes nothing. The VM is built and made on the node you run it on and, if another node was chosen, moved there
with `qm migrate` while still stopped (disks are on Ceph, so only the configuration moves), then started there.
HA stays the Proxmox feature it is: add a container by hand with `ha-manager add vm:ID --state started`, and for containers also set
`--failback 0 --auto-rebalance 0` (this PVE can live-migrate HA resources for failback and rebalancing, which loses a `host`-CPU microVM when the target CPU is weaker).
What happens to HA containers when their node is shut down or rebooted (`shutdown_policy`) has not been tested.

`pve-ctr update VMID --ip ADDR/BITS,GATEWAY[,DNS]` (0.16.1) gives a container a fixed address inside itself instead of DHCP, because the
kernel's `ip=dhcp` asks once at boot and never renews (some routers forget such a client when the lease runs out). Alone, it changes only the
kernel command line (and the same line in the args kept for rollback): no image is pulled, the root disk, the MAC, the storage card and the
data are not touched, and the VM restarts once. `--ip dhcp` goes back. IPv6 is not set this way: the guest kernel has IPv6 and
`ctr-init` does not turn it off, so a container configures itself from router advertisements on its VLAN, if the network sends any.
Checked on 2026-12-08: VLAN 3 (`ctrnet`, the router) sends none, so a container there has only a link-local IPv6 address until IPv6 with
router advertisements is switched on for that network on the router. The VM firewall also needs an IPv6 source for each service group
(`svc-postgres` has only 198.51.100.0/24).

## A database and an S3 server as containers (2026-12-08)

Two containers were made with `pve-ctr create` and now run for real use.

- **PostgreSQL** (VM 122): image `postgres:19-alpine`, 32 GiB folder, the NFS server and the storage address chosen automatically.
- **S3** (VM 123): image `chrislusf/seaweedfs` (its default command, `weed mini`, serves S3 on port 8333 and keeps everything in
  `/data`), 130 GiB folder, `--volume /data --quota 130`, access and secret key passed with `--env AWS_ACCESS_KEY_ID` and
  `--env AWS_SECRET_ACCESS_KEY`. MinIO was not used: it no longer publishes images that can be pulled. The keys were generated and kept in a
  root-only file on the node that made the container (`/root/ctr-VMID.s3keys`); they are not in any repository file.
- **Where a container is made** is chosen by `pve-ctr create` (see "Choosing the node"): VM 123 was built on the node that ran the command
  and moved stopped to the node with the most free memory, then started there.
- **Fixed address:** a container asks DHCP once at boot and never renews, so a router that forgets the lease can give the address to
  another device. Both containers got a fixed address with `pve-ctr update VMID --ip ADDRESS/BITS,GATEWAY,DNS` (the MAC and the data do not
  change; one restart, about 7 seconds). Keep a DHCP reservation for the MAC as well, or the router may hand the address out.
- **Firewall groups** are per service: `svc-postgres` (TCP 5432) and `svc-s3` (TCP 8333), each allowing only the client network, with one
  rule for IPv4 and one for the same network's IPv6 prefix. A public IPv6 prefix is never allowed.

### IPv6 between a client network and the container network

The guest kernel has IPv6 and `ctr-init` does not turn it off, so a container builds an address from router advertisements if its network
sends any. Checked results:

- A network with no advertisements gives a container only a link-local address, which cannot leave its VLAN.
- To keep it private, the container network got a static private (ULA) prefix on the router, with router advertisements and SLAAC on and
  no public prefix; the container then took an address of that prefix on its next restart.
- A client in another VLAN reaches it only if the router can route back to the client's own prefix. In this setup the client's private
  prefix was advertised by another device on its network, not by the router, so the router forwarded the request and dropped the answer:
  the container received the connection and replied, the reply never reached the client. A static route on the router for that prefix
  (type interface, the client network) fixed it. A capture on the container's port, on the node's physical port and on the client
  shows where a reply is lost; the container's own firewall counters rule it out.
- This depends on the other device's prefix staying the same. If it changes, IPv6 to the containers stops and IPv4 keeps working.
- A client's public IPv6 address (from the router's prefix delegation) is a separate question: whether the router's firewall lets the
  internet reach it was not tested.

### Not covered yet

Neither folder is in a backup job (a VM backup does not include a CephFS folder; PostgreSQL needs a dump), neither container is under HA,
and the S3 server has not been tried under load or after a node failure.

## The firewall: what each control is, and what a container needs (pve-microvm-local 0.17.0)

Proxmox has three firewalls that work together. A file is shown for each; the web UI edits the same data. All the files are in
`/etc/pve/firewall/` on any node (the file system is shared by the cluster); `VMID.fw` means the VM's number plus `.fw`, for example `122.fw`.

| Where in the UI | File | What it does |
|---|---|---|
| Datacenter > Firewall > Options | `cluster.fw`, `[OPTIONS]` | The master switch ("Firewall") and the default for the nodes' own incoming traffic ("Input Policy"). Must be on. |
| Datacenter > Firewall (Rules tab) | `cluster.fw`, `[RULES]` | Rules for the **hypervisors** on every node, not for VMs. Here: the storage network may reach only NFS on the host. |
| Datacenter > Firewall > Security Group | `cluster.fw`, `[group NAME]` | A named, reusable list of rules. Does nothing until a VM refers to it with a `GROUP NAME` rule. |
| Datacenter > Firewall > Alias | `[ALIASES]` | A name for one address (`nfs-server`). |
| Datacenter > Firewall > IPSet | `[IPSET NAME]` | A named list of networks, usable as the source or destination of a rule (`+NAME`). |
| Node > Firewall > Options | `nodes/NODE/host.fw` | The switch of that hypervisor's own firewall. Must be on, or the datacenter rules above are not enforced there. |
| VM > Firewall > Options | `VMID.fw`, `[OPTIONS]` | Enables the VM's firewall, with its own default in/out policy (both DROP), DHCP, NDP and MAC filter. |
| VM > Firewall (Rules tab) | `VMID.fw`, `[RULES]` | What the VM allows: `GROUP` lines and the rules `--expose` writes. |
| VM > Hardware > network device > Firewall | `firewall=1` in the VM config | Without it the VM firewall does not see that card. `pve-ctr create` sets it. |

A container is reachable only when the datacenter firewall is on, the node firewall is on, the VM firewall is on with policy DROP, and the VM
has a rule that accepts the connection. `pve-ctr create` and `pve-ctr check` test the first two and the VM's own settings, and say which menu
to open when one is wrong; they never change the datacenter or node settings.

### Who may reach a container

Outbound limits come from security groups (`ctr-default` for every container, `ctr-nfs` for the storage card). Inbound access is a port
and a source, asked for when the container is made:

    pve-ctr create 123 IMAGE --expose 8333                       # TCP 8333, from the IP set ctr-clients
    pve-ctr create 123 IMAGE --expose 5432 --expose 53/udp
    pve-ctr create 123 IMAGE --expose 8333 --from other-set --from 203.0.113.0/24
    pve-ctr update 123 --expose 8333 --from ctr-clients          # change it later; the VM is not restarted
    pve-ctr update 123 --expose none                             # close every exposed port

The rules are written into the VM's own firewall file, each ending in `# pve-ctr expose`; `update` replaces exactly those and leaves any
rule or group you added by hand. Without `--from` the source is the IP set named by `CLIENT_IPSET` (default `ctr-clients`).

**One-time setup, as the administrator:** the IP set is a Proxmox datacenter firewall object (Datacenter > Firewall > IPSet). Nothing about it
depends on any particular router. Put the networks that hold the workloads that use containers, IPv4 and IPv6 alike, in `CLIENT_NETWORKS`
(`/etc/pve-ctr.conf`, comma separated, for example `198.51.100.0/24, fd00:1234::/64`) and run `pve-ctr-setup cluster`: it shows a plan that makes
the IP set `CLIENT_IPSET` (default `ctr-clients`) and adds each network (`--apply` runs it). It only adds networks; one you no longer want is removed
by hand. Without `CLIENT_NETWORKS` the step only reports whether the set exists and says how to make it yourself (Datacenter > Firewall > IPSet >
Create, name it `ctr-clients`, then select it and Add each network). Anything left out cannot connect, and an IP set that is missing or empty makes
`pve-ctr create --expose` refuse and say so.
`--group NAME` still adds a hand-written security group (Datacenter > Firewall > Security Group > Create, then Add its rules).

## CPU model, the start node and moving a container (pve-microvm-local 0.20.0)

### The CPU model and the start node

`pve-ctr create` gives a container the CPU model `CPU_TYPE`, by default `host` (`--cpu TYPE` overrides it per container). With `host` the
guest is handed the features of the CPU it starts on and keeps using them. A live move to a node whose CPU lacks one of them fails at the
very last step: the target's QEMU logs `Failed to set special registers: Invalid argument`, cannot resume the guest, and the guest is lost.
Proxmox does not check this beforehand. (An early failure of this kind was first put down, wrongly, to the microvm machine type.) The
reverse is fine: a guest that started on a CPU whose features are all present on the target moves live without trouble.

So the rule for `host` is to **start every container on the node with the least capable CPU**. Name that node once in `START_NODE`
(`/etc/pve-ctr.conf`, optional, one node): `pve-ctr create` then builds the container on whichever node you run it on, moves it, still
stopped, to `START_NODE` and starts it there, as long as that node is usable (online, not in `NODE_EXCLUDE`, microvm patch applied, guest
kernel present, NFS server running when the container has a folder, room for the container's memory plus 2 GiB). If it is not usable,
`pve-ctr create` says why, warns that a `host` CPU started elsewhere cannot move live to the weaker nodes, and falls back to the node with
the most free memory. `--node NAME` (also `--start-node NAME`) overrides everything for one container, and `--dry-run` lists every node with the reason it is out. With no `START_NODE`
the node with the most free memory is chosen.

To check that a node's features are contained in another's, compare the flags lines of `/proc/cpuinfo` (`avx2`, `avx512f` and so on): the
weaker node's flags should all be among the stronger one's, apart from kernel-only entries such as `pti` that are not CPU features.

`--cpu TYPE` and `CPU_TYPE` can name another CPU model for a container that needs one; the system never chooses one for you, and the
design does not depend on it. Existing containers keep the CPU they were made with; changing it needs `qm set VMID --cpu TYPE` and a
restart.

### Moving a container

`pve-ctr move VMID NODE`, run on the node that holds the VM, checks the target (online, microvm patch applied, guest kernel present, NFS
server running when the container has a folder, the container's networks and security groups), shuts the container down cleanly, migrates it
offline, starts it on the target and confirms that it is running. `--dry-run` runs the checks and says what would happen. If the move
fails the container is started again where it was. A container under HA is refused, with the `ha-manager crm-command relocate` command to
use instead.

A live move (the UI's Migrate with "online" ticked) works in the direction the CPU model allows: S3 and PostgreSQL containers moved from the
older CPU to the newer ones and kept serving, and each guest reconnected to the NFS server of its new node. Where a live move fails
halfway, the guest is lost and its file locks stay on the old node's NFS server (each node runs its own, on the same CephFS); the container
then cannot start anywhere until they expire, and a database or an S3 server that locks its files exits at once ("resource temporarily
unavailable"). Restarting `nfs-ganesha` on the old node, when no other container uses it, clears them. When the CPUs are not known to be
compatible, use `pve-ctr move`.

Tested 2026-12-20 (QEMU 11.0.3, spare containers of 2048 MB, `qm migrate --online`): a `host` CPU container started on the start node
(the weakest) moved to a stronger node and back in 7 to 8 s and kept running. The initrd file being a different size on the two nodes
(same path) made no difference. A container with an NFS volume moved as well, but its I/O stopped for 63 s while the NFS client
recovered on the new node's NFS server, and then continued with every write present.

A live move that fails is a guest that was not started on the start node. The target's QEMU logs `Failed to set special registers:
Invalid argument` and the guest is lost. This happened in testing to a container that `pve-ctr update` had restarted on a stronger node.
Anything that starts a guest elsewhere breaks the rule for that guest: `--node`, a restart by `pve-ctr update` on a stronger node, an
offline `pve-ctr move` to one, an HA restart. `pve-ctr update` and `pve-ctr move` print a warning on stderr when a running `host`-CPU
container will start on a node other than `START_NODE` (also in `move --dry-run`); they never block, because a container may
legitimately need the features of a stronger CPU and stay there. A container with a named CPU model, or no `START_NODE`, gets no warning.

Help works like a man page: `--help` of `pve-ctr`, `pve-ctr-setup` and `pve-ctr-networks`, and of every subcommand, opens in a pager (`PAGER`, else
`less -R`) when it is longer than the terminal. Arrows and Page Up/Down scroll, `/word` searches, `q` returns to the shell and leaves the screen as it was,
which also works inside tmux without scrolling back. A help text that fits, or one piped into a file or `grep`, is printed as plain text.

Every setting of `/etc/pve-ctr.conf` is also a command line parameter: `pve-ctr` takes `--start-node`, `--node-exclude`, `--client-ipset`,
`--storage-address`, `--storage-net`, `--cpu` and the others by name, and `--set KEY=value` for any setting (the same form `pve-ctr-setup` and
`pve-ctr-networks` use). `pve-ctr config` shows each value and whether it came from a flag, the environment, the file or the default.

## Logs (0.22.0)

A container writes to its console, which is the VM's serial port. QEMU gives that port to one client at a time and drops everything
while nobody is connected, so before 0.22.0 the output of a container nobody was watching was gone.

`pve-ctr-logd` (a systemd service, enabled by the package on every node) is that client for every container VM on its node. It writes each
line to the systemd journal with the identifier `pve-ctr` and the fields `CTR_VMID` and `CTR_NAME`, and `pve-ctr logs` reads them back:

    pve-ctr logs 122                      the last 100 lines
    pve-ctr logs 122 -f                   follow (Ctrl-C ends)
    pve-ctr logs 122 -n 500               the last 500 lines
    pve-ctr logs 122 --since '1 hour ago' everything since then (--until too; journalctl's time formats)
    pve-ctr logs 122 --plain              only the text, no time stamps
    pve-ctr logs 122 --node node2         only one node's journal

The lines are kept in the journal of the node the container ran on, and a container that moved has lines on several. So by default every
node is asked, at the same time, and the lines are merged by time into one history, with the node in the second column (a node that is down
is reported and skipped). `-f` follows on every node at once, so it keeps working while a container moves. There is no cluster-wide
`journalctl` in Proxmox or systemd; a real one means running `systemd-journal-remote` or a log stack such as Loki, which is a server of
its own. Everything is plain journal, so `journalctl -t pve-ctr CTR_VMID=122` works on a node, and the journal can be forwarded to a log
server later like any other.

Things to know:

- **The console stays usable.** `qm terminal` and the console in the web interface connect to the same socket. When one of them waits for
  it, the daemon lets go, queues up again behind the person, and logs again when they leave. What is written while a person holds the
  console is on their screen, not in the journal.
- **Logs are kept per node,** but `pve-ctr logs` reads all of them, so a move does not split the history.
- **Retention is the journal's.** Size and age limits are journald's (`SystemMaxUse`, `MaxRetentionSec` in `/etc/systemd/journald.conf`), shared
  with everything else on the node; there is no per-container limit. The nodes keep a persistent journal (`/var/log/journal`).
- **Only from when it runs.** A container's older output is gone. A container that is starting may lose the first fraction of a second of its
  boot, because the socket is looked for four times a second.
- **Secrets.** Whatever the container prints is stored; the journal is readable by root and the `systemd-journal` group.
- **Turning it off.** `systemctl disable --now pve-ctr-logd`. `qm terminal` then works as before.
- **Control characters** (colours, cursor codes) are removed, because the journal stores a line that contains them as binary.

What it costs, measured on the cluster's nodes: with no container running it wakes four times a second and used 0.13% of one core and
6 MB of memory. With containers it also asks `ss` every two seconds who holds each console (3 ms per call on a node with 366 sockets, about
0.15% of one core). It does not touch the container's data path: the serial port exists whether anyone reads it or not, and a daemon that
always reads promptly is safer for the guest than a person's stalled terminal. Each line is one journal record (about 150 bytes of fields
on top of the text), so a container that prints a lot grows the journal; the unit turns the journal's per-service rate limit off so no
lines are lost, which means a runaway container can push older entries of other services out of the shared journal size limit.

## Listing containers (0.23.0)

    pve-ctr ls                  every container in the cluster
    pve-ctr ls --node node2     only those on one node
    pve-ctr ls --json           everything about each one, for scripts

    VMID  NAME   NODE   STATUS   CPU  MEM    IMAGE                                 ADDRESS        EXPOSED  GROUPS
    122   pgsql  node1  running  2    1024M  docker.io/library/postgres:19-alpine  192.0.2.188  -        svc-postgres

It reads the VM configs and the firewall files, which every node can see, so it runs anywhere in the cluster, needs no ssh and changes nothing.
Only VMs made by `pve-ctr create` are listed. `ADDRESS` is the fixed address set with `update --ip`, or `dhcp` when the container takes
whatever the router gives it (the lease is the router's to know). `EXPOSED` is the ports opened with `--expose` (udp ports are marked);
`GROUPS` is the security groups beyond the two every container gets. `--json` also has the folder name and the CPU model.

## Restart on failure (0.24.0)

A container's VM powers off when its main process exits. The init now has a restart policy, kept in the container's configuration:

    pve-ctr create ... --restart on-failure [--restart-delay 5]
    pve-ctr update 122 --restart on-failure       restarts the VM once, nothing else changes
    pve-ctr update 122 --restart no               back to the default

| policy | the container exits with status 0 | it crashes, or could not start (storage down, say) | you stop it (`qm shutdown`, web interface) |
|---|---|---|---|
| `no` (default) | VM powers off | VM powers off | VM powers off |
| `on-failure` | VM powers off | the VM starts over | VM powers off |
| `always` | the VM starts over | the VM starts over | VM powers off |

"Starts over" is a reboot of the same QEMU process, after `--restart-delay` seconds (default 5), so the VM keeps its place in Proxmox and
its node, and `pve-ctr logs` shows the whole sequence. The init tells a stop you asked for from a crash: a stop arrives as the power button,
which it watches from early in the boot (a press that comes while the container is still starting, or during the delay, is acted on at once),
so a container that keeps crashing can still be stopped with `qm shutdown`. `qm stop` kills the VM and always works.

What this is and is not:

- It needs the init of 0.24.0 on the node (`/var/lib/vz/template/qemu/ctr-init.gz`, replaced like the kernel, see the boot files step of
  `pve-ctr-setup node`). An older init ignores the setting and powers off as before. A VM picks up a new init the next time it starts.
- It restarts the container on the same node. It does not move a container off a node that died; that is what Proxmox HA is for, and it
  stays optional. Adding the first HA resource arms the nodes' (software) watchdog, which resets a node that loses quorum, so it is a
  decision for the whole cluster; this feature is not.
- The delay is fixed, not growing, and there is no limit on attempts: a container that fails at once starts over every few seconds until
  someone stops it, writing its output to the journal each time. `on-failure:N` is not offered for that reason.
- The VM's own boot (kernel, NFS mount) is part of each cycle, about three seconds on this cluster.

### The initramfs is padded to a whole number of pages (QEMU microvm bug)

Rolling out the first build of the new init, the S3 container (2048 MB) hung at boot while the PostgreSQL container (1024 MB) did not.
The guest kernel spun in its early boot (last message `ACPI: Core revision ...`), before the init ran: 95% of a CPU, no console
output, no disk or network use. Another failure of the same family: the guest could not use ACPI at all (`Invalid table length 0x0 in
RSDT/XSDT`, `ACPI: Interpreter disabled`), the init could not read its configuration from QEMU (`no config from host`) and the guest
stopped with `Power off not available: System halted instead`.

Cause: a QEMU bug, reported upstream as QEMU issue 3454 ("microvm with ACPI enabled places initrd over ACPI tables when RAM is
2048M"), which is still open and unfixed in QEMU master at v11.2.0-rc4. Plain URL: https://gitlab.com/qemu-project/qemu/-/work_items/3454
The microvm machine passes 0 as the reserve for firmware data to the Linux loader (`hw/i386/microvm.c`), where the PC machines pass
`PC_FW_DATA`. The loader therefore proposes an initramfs that ends in the last page of RAM, where SeaBIOS (`bios-microvm.bin`) keeps the
ACPI tables. The SeaBIOS option ROM `linuxboot_dma.bin` normally moves the initramfs down, clear of them, but it skips that move when
the initramfs end lies in the same page as the kernel's maximum initrd address, which happens only when the RAM below 4 GiB is exactly
2 GiB. So only guests with 2048 MB are affected, and only when `size mod 4096` is large enough to reach the tables: with
`need = 0x80000000 - (address of the lowest ACPI table)`, the guest breaks when `size mod 4096 > 4096 - need`. In our guests the DSDT is
at `0x7FFFFC40`, so need = 960 and sizes above about 3136 fail; a size that is a whole number of pages leaves the last page free.

What we saw (2048 MB, QEMU 11.0.3, guest kernel 6.18.66): a 1941408-byte file (mod 4096 = 4000) ends at `0x7fffff9f` and the XSDT is
read as length 0; the same file plus 196 bytes ends at `0x7ffff063` and boots with all tables intact. With the old init padded with
zeros to different sizes, the sizes up to about 3040 (mod 4096) booted and from about 3110 up failed (the spare VM had more devices
than the test VM, which moves the threshold). The failing-size file booted at 512, 1024, 3072, 4096, 6144 and 8192 MB and failed only at
2048 MB.

Mitigation in this repository: `ctr-init/build.sh` pads the file with zeros (the kernel skips them) to a multiple of 4096 bytes and
checks it. Padded files booted at 512, 1024, 2048 and 4096 MB. The mitigation stops working only when the ACPI tables outgrow a page
(roughly 50 vCPUs with 8 devices), which these guests do not come near. Whenever the init or the kernel files are replaced on nodes, check
`stat -c %s /var/lib/vz/template/qemu/ctr-init.gz` is a multiple of 4096. Not tried: `acpi=off` (qboot then chooses its own initrd
address), which probably costs the guest's power-off and `qm shutdown` path, since both appeared to need ACPI.

The reproducer, the sweep and a suggested fix (pass `PC_FW_DATA` for microvm) are in the upstream issue.

## Backups (pve-ctr-backup, 0.25.0)

What needs a backup. A container's root disk is rebuilt from its image (`pve-ctr update`, `rollback`), so it holds nothing worth keeping.
The container's configuration (the settings, the environment with its passwords) is in the VM's config: a normal `vzdump` job covers
that, and covers only that. The data is in the container's folder in CephFS, which a VM backup does not see. `pve-ctr-backup` backs up
those folders to a Proxmox Backup Server.

How a running container is copied consistently: a CephFS snapshot of the folder (`ceph fs subvolume snapshot create`: atomic, instant,
free), mounted read-only through the folder's parent directory (the snapshot is visible there under `.snap/<name>`, not under the
subvolume's own directory: a read below the subvolume hangs in the MDS wait and has to be killed), read by `proxmox-backup-client` as
`folder.pxar`, and removed afterwards, whatever happens. Each folder is the group `host/pve-ctr-<folder>`, deduplicated by the server,
pruned after each successful run to BACKUP_KEEP_DAILY daily and BACKUP_KEEP_WEEKLY weekly copies.

    pve-ctr-backup check                         the server answers with these settings
    pve-ctr-backup run [--only 122,s3] [--dry-run]
    pve-ctr-backup list [FOLDER]
    pve-ctr-backup restore FOLDER --to DIR [--snapshot TIME]

Settings (all in `pve-ctr config`, `--set KEY=value`, environment PVE_CTR_KEY or /etc/pve-ctr.conf): BACKUP_REPOSITORY
(`user@realm!token@server:datastore`; empty means backups are off), BACKUP_PASSWORD_FILE (the token secret, root only, never on a command
line: it goes to the client in its environment), BACKUP_FINGERPRINT, BACKUP_NAMESPACE, BACKUP_KEEP_DAILY (7), BACKUP_KEEP_WEEKLY (4),
BACKUP_TIMEOUT_MIN (120). The token needs the backup right on the datastore (to back up and to forget its own backups; prune worked
with that right alone here). To schedule it, enable the timer on ONE node: `systemctl enable --now pve-ctr-backup.timer` (nightly
02:00 with up to 10 minutes of random delay; the package does not enable it). A failure exits non-zero, which shows in the journal and
in `systemctl --failed`, and sends an alert through the same notifier as the other pve-ctr alerts.

Restore. `pve-ctr-backup restore 122-pgsql --to /somewhere/new` writes the files, with owners and modes (run as root), into a directory
that must not exist or be empty. To put them into a container: make a spare container with the same image, volume and a new folder
(`pve-ctr create ... --folder NEW`), mount that folder's CephFS path read-write on a node, copy the restored tree into it with
`rsync -a --numeric-ids`, unmount, start the container. Tested 2026-12-19 with the PostgreSQL 19 container's folder (129 MB, 3236
files): the spare container recovered like after a power loss (WAL replay, an end-of-recovery checkpoint) and reported the database
ready in 4 s. A restore of a folder is not a restore of a dropped table: for that, keep a logical dump too (below).

Measured: S3's folder 14 s, PostgreSQL's folder (129 MB) 5 s for the first backup; a repeat run of an unchanged folder takes 0.2 s.
One first backup took 256 s for 2.8 MiB with the same folder and settings, and later runs were fast; the cause was not found
(reading the snapshot with `tar` was fast; the delay was before any data moved). The timeout setting is there for that.

Not covered: (1) a logical dump of PostgreSQL (`pg_dump`) as a second, easy-to-restore copy: it needs the database's password and a
client, and `pve-ctr` has no exec into a container yet; (2) the VM configuration, which is a `vzdump` job (add the container VMs to
one); (3) the Ceph cluster itself: a snapshot and the server's copy protect against deletion and corruption of a folder, not against
losing the CephFS pools, which is what the copy on the backup server is for.
