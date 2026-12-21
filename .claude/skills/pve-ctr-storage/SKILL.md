---
name: pve-ctr-storage
description: Set up, check or change the storage behind pve-ctr containers (pve-microvm-local): the isolated storage network, CephFS, a per-node NFS-Ganesha server, the firewall rules and the per-container quota. Use when someone asks how the container storage works, how to install or repair it on a cluster or a new node, why a container's volume is slow, full or unreachable, or what pve-ctr-setup changes.
---

# Container storage

A container keeps its data in its own folder (a CephFS subvolume with a size limit). The microVM, never the workload, mounts that
folder over NFS from a per-node NFS-Ganesha server on an isolated storage network. The workload sees one network card and no route to
the storage network. `pve-ctr-setup` builds all of it; every step checks first, so running it again is safe, and without `--apply`
it only prints what it would do.

> **Where things are:** settings in `/etc/pve-ctr.conf` (`pve-ctr-setup config` shows each value and where it came from), the NFS
> server's configuration in `/etc/ganesha/ganesha.conf` (mode 600, it holds a Ceph key), the node's storage address in
> `/etc/network/interfaces.d/zz-ctrstor-host`, firewall objects in the datacenter firewall, and each container's folder under
> `/volumes/<SUBVOLUME_GROUP>` of the CephFS. The full list is "Where everything lives" in the README.

## What it builds

Once per cluster (`pve-ctr-setup cluster --apply`):

- an SDN zone (`STORAGE_ZONE`, Simple, all nodes) and an isolated VNet (`STORAGE_VNET`: isolated ports, no subnet, no gateway), so
  guests on it cannot reach each other or anything else; apply SDN afterwards (Datacenter > SDN > Apply)
- a CephFS (`CEPHFS`) with a metadata and a data pool, a metadata server, and a subvolume group (`SUBVOLUME_GROUP`) that is the NFS export
- a datacenter firewall alias for the NFS server address, a group that allows a guest only outbound TCP 2049 to it, a rule that lets
  only NFS in from the storage network, and an IP set of who may reach a container's exposed ports
- optionally (if `CTR_ZONE`, `CTR_VLAN` and `DNS_SERVER` are set) the container VLAN and a default firewall group

On every node (`pve-ctr-setup node --apply`):

- the storage address (`STORAGE_ADDRESS`, the same one on every node, each on its own bridge, so a guest always finds its own node's server)
- `nfs-ganesha` and `nfs-ganesha-ceph`, a Ceph key limited to this node's export, and a Ganesha configuration bound to the storage
  address only (NFS 4.0, clients limited to `STORAGE_NET`)
- a metadata server while the cluster has fewer than `MDS_COUNT`, and the guest kernel and init in the template directory
- with `--host-firewall`: the node's own firewall on, which reverts by itself after 10 minutes unless you run
  `pve-ctr-setup confirm-firewall` after checking you can still log in over ssh, reach port 8006 and keep quorum

## Order

1. Install the package on every node and read `pve-ctr config`; set `/etc/pve-ctr.conf` before the first apply (the defaults assume
   `10.4.0.0/24` is free).
2. `pve-ctr-setup cluster`, read the plan, `pve-ctr-setup cluster --apply`, then SDN Apply.
3. `pve-ctr-setup node` and `--apply` on each node.
4. `pve-ctr-setup node --host-firewall --apply` on **one node at a time**; confirm before the 10 minutes run out.
5. `pve-ctr-setup status` until every line is `[ok]`; then `pve-ctr create ...` for a first container.

## Checks

- `pve-ctr-setup status` changes nothing and lists each step as `[ok]` or what is missing.
- `pve-ctr check` compares a container's configuration with what the node expects.
- A container's folder: `pve-ctr folders`; its usage against its limit: `pve-ctr quota`. The default limit is `DEFAULT_QUOTA_GIB`
  (32), or `--quota GiB` when creating. The `pve-ctr-quota` timer pages when a folder is nearly full.

## Things to know

- **Full folders are hard failures.** A write past the quota fails (a database may stop with "Quota exceeded"), so watch the quota alert.
- **The mount is `hard`:** when the server or Ceph is unreachable, I/O and shutdown of that container wait instead of failing.
- **Live migration:** a container with an NFS volume has about 63 seconds of paused I/O after a live move, then continues.
- **Isolation:** the storage card sits in a private network namespace of the microVM; the workload cannot see it or route to it.
- Not tested in the project: stopping Ganesha while containers run, a node reboot, or heavy load. The build log
  ([storage-pilot.md](../../../docs/storage-pilot.md)) has the measurements and what was tried.

## There is no undo command

`pve-ctr-setup` only adds. To remove storage, undo each step by hand, newest first, and only after every container using it is gone and
its data is backed up: the host firewall, the Ganesha service and configuration, the storage address, the subvolume group, the CephFS,
the firewall objects, then the VNet and zone. Each of these is a production change.

## Working with an AI assistant

This file is the assistant skill itself, `.claude/skills/pve-ctr-storage/SKILL.md`; `docs/storage.md` is a link to it, so the guide
still reads as a document. The package installs it as `/usr/share/doc/pve-microvm-local/skills/pve-ctr-storage/SKILL.md`, with
`storage.md` beside it as a link. Rules for an assistant working from it:

- Run `pve-ctr-setup status` and the plan (no `--apply`) first, and show the plan before applying anything.
- Ask before `--apply`, before `--host-firewall`, and before anything touching `/etc/pve`, Ceph pools, SDN or `apt` on a production node.
  Do the first apply on one node, and keep a second session open while the firewall revert is pending.
- Never put the Ceph key or any secret in a note, a command line or a committed file. In a clone of the project keep your own node
  names, addresses and networks out of anything committed; use `*.local` names so git ignores them.
- Say plainly which steps were not tested.
