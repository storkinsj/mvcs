# Installing on a Proxmox VE 9 cluster

Needs: a Proxmox VE 9 cluster with Ceph (RBD already used for VM disks), nodes reachable by root ssh among themselves, and a
VLAN-aware bridge for the container network. Nothing here is applied without `--apply`.

1. **Every node:** `apt install ./pve-microvm-local_<version>_all.deb` (pulls python3, skopeo, umoci, e2fsprogs), then
   `pve-microvm apply` (patches qemu-server; asks first, backs the files up). If your qemu-server version has no patch in the package, you
   get a page-style message and nothing changes; see the release routine in the design document.
2. **Names and addresses:** the defaults work if 10.4.0.0/24 is free. To change something, `pve-ctr config` lists every setting with its
   value and where it came from. A value comes from, highest first: a command line flag (`pve-ctr create ... --cephfs X`,
   `pve-ctr-setup --set CEPHFS=X cluster`), an environment variable (`PVE_CTR_CEPHFS=X`), `/etc/pve-ctr.conf` (the same file on
   every node, for what is the same everywhere), or the built-in default. So a single container can differ without touching the file.
3. **Once, on any node:** `pve-ctr-setup cluster` (shows the plan), then `pve-ctr-setup cluster --apply`. It creates the storage
   network zone and VNet, the CephFS and its pools, a metadata server on that node if none is active (the file system serves
   nothing without one), the firewall groups and rules. Then apply SDN (Datacenter > SDN > Apply).
   Set `CTR_ZONE`, `CTR_VLAN` and `DNS_SERVER` first if you want it to make the container VLAN and the default firewall group too.
4. **Every node:** `pve-ctr-setup node` (plan), then `pve-ctr-setup node --apply`. It gives the node the storage address,
   installs NFS-Ganesha without starting it, makes the node's Ceph key and config, starts it, and copies the guest kernel and init.
   It also makes a metadata server on the node while the cluster has fewer than `MDS_COUNT` (default 2: one active, one standby;
   never more than the number of nodes), so nothing has to be remembered. `--mds` forces one here, `--no-mds` never makes one.
5. **Every node, one at a time:** `pve-ctr-setup node --host-firewall --apply`. The host firewall switches itself off again after
   10 minutes; check a new ssh login, port 8006 and quorum, then `pve-ctr-setup confirm-firewall`.
6. `pve-ctr-setup status` shows what is still missing. `pve-ctr create ...` makes a container; `pve-ctr destroy`, `pve-ctr folders`.

The timers `pve-ctr-quota` (folder nearly full), `pve-ctr-orphans` (folder without a VM) and `pve-ctr-vlanguard` (a guest NIC that can use
more than one VLAN; every 5 minutes; `VLAN_GUARD_ALLOW` or `--allow` names VMs that are meant to) are enabled by the package and page
through Proxmox's notification system: add a matcher for them to your own targets.
