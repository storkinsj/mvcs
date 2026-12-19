# qemu-server microvm patch: status (2026-12-01)

## Patches
`patches/qemu-server-9.2.11.patch` (node3's version) and `patches/qemu-server-9.2.24.patch`
(newest in pve-no-subscription). `test/run.sh <image>` passes for both; see `test/Dockerfile`.

Not yet tested: booting a guest (no kernel or ctr-init yet), `qm start` on a node, HA, vzdump,
snapshots. Only the version check those paths use was tested.

## Which patch applies to which release (no fuzz; "applies" is not "works")
| qemu-server | released | patch |
|---|---|---|
| 9.2.11, 9.2.12 | Oct 9, 16 | 9.2.11 |
| 9.2.13 – 9.2.15 | Oct 20 – Nov 5 | **neither** |
| 9.2.16 – 9.2.24 | Nov 16 – 24 | 9.2.24 |

13 releases in 46 days; the patch context changed twice (at 9.2.13 and 9.2.16).
`reapply` therefore needs to try several patches, and every break needs a hand rebase.

## Differences from the upstream credativ patch
Upstream (written for 8.x) does not apply to 9.2.11, and its README's `patch -p1 -d .../PVE` is the
wrong strip level. Reworked: tolerate VMs with no `machine:` line; keep the machine type as plain
`microvm` (QEMU has no versioned types); skip USB, tablet, vmgenid and PCI bridges; make version
checks work on a running microvm.

## Corrections to the design doc
- PVE has no `kernel:` / `initrd:` VM options. They go in `args:`, which only root can set, so
  `pve-ctr create`/`update` cannot run through a scoped API token.
- A microvm config needs `vga: serial0` and `serial0: socket`. Guest agent, rng, non-virtio disks
  and non-virtio NICs are not supported by the patch.

## Using the package
Build with `./build.sh`, install the .deb from `dist/`. It never patches without a yes: after any
`qemu-server` update the dpkg trigger prompts at a terminal; unattended it changes nothing, writes
`/run/pve-microvm.pending` and notifies. If no patch applies it writes `/run/pve-microvm.broken`.
Until patched, microVMs cannot start (including HA restarts) on that node.

    pve-microvm status | apply [--yes] | revert | restore <backup id>

Every change first saves the current files, the patch used and `/var/lib/vz/template/qemu` to
`/var/lib/pve-microvm/backups/<time>-<version>-<reason>/`. `revert` reverses the patch;
`restore` copies saved files back, only onto the same `qemu-server` version. Last resort:
`apt reinstall qemu-server`, then answer no. Backups are never pruned.

Paging: `/usr/lib/pve-microvm/notify-pve` calls Proxmox's notification system (`PVE::Notify`, severity `error`, so a matcher on severity routes it) with its own template, `pve-microvm-alert`, written on first use to `/etc/pve/notification-templates/default` and never overwritten; it falls back to mail.
Override with an executable at `/etc/pve-microvm/notify` (message in `$1`). A real page from it
has not been sent yet.

## When no patch applies
1. `tools/rebase.sh <version>`. If upstream text changed, it names the file and snippet.
2. Fix that edit in `tools/make-patch.py`, rerun, then `test/run.sh` against that version.
3. Ship it: rebuild the package, or copy the patch to `/etc/pve-microvm/patches/` on the node
   and run `pve-microvm apply`.

Tests: `test/run.sh <image>` (patch) and `test/package-in-container.sh` (package, 9.2.11 image).

## Guest kernel
`kernel/build.sh` builds 6.18.66 LTS (`x86_64_defconfig` + `kernel/microvm.fragment`) to
`kernel/output/vmlinuz-slim`; `test/boot-kernel.sh` boots it on QEMU microvm (TCG). Verified there:
fw_cfg readable, `virtio0`/`virtio1` appear as `vda`/`vdb`, NIC present, erofs/overlay/ext4, and
`system_powerdown` reaches the guest as an input event.

Verified on node3 with KVM (2026-12-01): VM 9000 boots, DHCP on vmbr0, fw_cfg readable, and
`qm shutdown` stops it cleanly in 1 s.

## Test VM
VMID 9000 `microvm-test` on node3 (1G disk on slow-storage), booting the test initramfs
`ctr-test-initrd.gz` via `args:`. Test plan step 1 passed. Step 2 (upgrade simulation) not run yet.

## First real workload: Home Assistant
`ghcr.io/home-assistant/home-assistant:stable` (2026.11.3, 674 MB compressed): Entrypoint `/init`
(s6-overlay), WorkingDir `/config`, no User, **no declared Volumes**.
- `ctr-init` must run the entrypoint as PID 1 (s6-overlay requires it) yet still power off on exit:
  start it in a new PID namespace.
- `pve-ctr create` needs an explicit volume option (`/config`), or data is lost on image update.
- On the power button event `ctr-init` must signal the entrypoint so `qm shutdown` is clean.
- `ctr-init` must write `/etc/resolv.conf`; kernel `ip=dhcp` does not.
- No USB in a microvm: Zigbee/Z-Wave sticks cannot be attached.

## Containers: ctr-init and pve-ctr (create only)
`ctr-init/build.sh` builds the initramfs; copy it and `vmlinuz-slim` to
`/var/lib/vz/template/qemu/` on each node. `pve-ctr create <vmid> <image> [--volume P] [--env K=V]`
needs `umoci`. `test/ctr-in-container.sh` (run in the 9.2.24 test image, with network) checks the
path from OCI archive to a booted microVM under TCG. **`create` works on node3** (2026-12-01): VM 9001
`postgres:alpine` with `--volume /var/lib/postgresql`; a row written over the LAN survived
`qm shutdown` (clean, 2 s) and `qm start`; `qm destroy` was refused by protection. 9001 and the
earlier test VM 9000 are left stopped; 9001's password is in `/root/ctr-9001.pgpass` on node3.
**vzdump/restore tested** (PBS, 2026-12-01): backups of 9001 running and stopped
succeed with both disks. The running-VM backup restored as a new VMID kept args, `ro=1` and
protection, and held every row (postgres ran crash recovery: no guest agent, so no fs freeze).
Existing backup jobs list VMIDs explicitly, so **new container VMs are not backed up until added**.
Not yet tested: cold migration, HA, upgrade simulation on the node (test plan steps 2, 4, 6).

### Persistence (decided 2026-12-01)
The microVM is the container host. Nothing a container writes survives a restart except `--volume`
paths. Root is a tmpfs overlay over a disk attached with `ro=1`; image-declared volumes are **not**
persisted unless named (create prints a note with the paths).
- `--volume /path` (repeatable, `--data-size` GiB): one data disk per VM on `slow-storage`, filled
  from the image the first time. The disk size is the hard storage limit; no storage credentials
  or storage network reach the guest.
- Such VMs get `protection: 1`, because `qm destroy` deletes the data with the VM.
- Rejected: sharing hypervisor directories into guests (virtiofs). CephFS/NFS only if containers
  ever need to share files.

One unexplained boot failure under TCG in the container tests (console stopped after the BIOS);
30 repeat boots and later full runs passed. Watch for it on real hardware.
Seen again 2026-12-04 (first nginx boot of a full run); the immediate rerun passed all 18 checks.

Differences from the design:
- Container config is base64 in the VM's `args` (`-fw_cfg ... string=`), not a snippets file: the
  cluster has no shared snippets storage. Env values, including passwords, are therefore readable
  in the VM config and the host process list.
- Root disk is ext4 unless `erofs-utils` is installed.

Known limits:
- Kernel `ip=dhcp` **never renews its lease**. Use a DHCP reservation or `--ip` for anything
  long-running.
- Container output goes only to the serial console (`qm terminal`); nothing is stored.
- Written in 0.15.0: `update`, `rollback` (see docs/storage-pilot.md). Not written yet: the update timer, HA setup.
