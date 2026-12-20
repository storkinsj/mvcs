# MicroVM-backed container system on PVE 9.x — design handoff

Written 2026-11-30 from a claude.ai design session (teleport to CLI failed, so this file is the handoff).
Read alongside your own notes on the cluster's state (version, pager limits, memory warnings).

## Goal

Run OCI container images as QEMU `microvm` guests on the 4-node PVE 9.2 cluster (node1–4, Ceph RBD),
reusing credativ's work (https://github.com/credativ/FrOSCon2026-microvm, MIT), with **minimal maintenance**:
stock Proxmox, normal `apt` upgrades, and as little owned code as possible (~300 lines plus one patch).

Note: there is no PVE "9.4"; the newest release found is 9.2 (kernel 7.0), which the cluster runs.

## Decision: when *not* to use microVMs

PVE 9.1+ natively creates LXC containers from OCI images (pull from a registry, set env in the GUI; tech preview,
no built-in image-update path). If LXC isolation is enough for a workload, use that — zero patches, zero glue.
The microVM path is only for workloads that need their own kernel (untrusted images, kernel features).

## Architecture

```
OCI image (pulled by Proxmox's own OCI pull → vztmpl storage)   ← single source of truth
   │  pve-ctr create <vmid> <image>
   ▼
1. unpack layers (umoci); read image config: Entrypoint, Cmd, Env, WorkingDir, User, Volumes
2. build READ-ONLY root disk (erofs preferred, else ext4)   → virtio0
3. separate data disk for declared volumes                  → virtio1 (survives image updates)
4. container config as a fw_cfg blob (snippets on shared storage, readable on every node)
5. VM conf: machine: microvm, kernel: vmlinuz-slim, initrd: ctr-init, tag: ctr
```

Guest boot:
- `ctr-init` (tiny static init, ships with the kernel, NOT inside the image): mount ro root + tmpfs overlay,
  mount data disk at declared volume paths, network via kernel `ip=dhcp`, read config from
  `/sys/firmware/qemu_fw_cfg` (needs `CONFIG_FW_CFG_SYSFS=y`), exec entrypoint with env/user/workdir,
  power off when it exits.
- Restart policy = HA resource with `state: started`. On a node failure, the VM cold-restarts elsewhere (Ceph is shared).
- Everything else is plain PVE: `qm`, GUI, permissions, firewall, vzdump, HA.

## Components (one Debian package: `pve-microvm-local`)

1. **Backend patch only** — credativ `0001-pve-qemu-server-microvm.patch` (machine type, no PCI bridges,
   virtio-mmio). Skip `0002` (GUI; it targets ExtJS sources, but installed nodes ship one bundled JS file, so it breaks on most updates) and `0003` (docs).
   The README only targets PVE 8.x: rebase against current qemu-server 9.x first.
2. **dpkg file trigger** to survive qemu-server upgrades:
   ```
   # debian/pve-microvm-local.triggers
   interest-noawait /usr/share/perl5/PVE/QemuServer
   # debian/postinst
   case "$1" in configure|triggered) /usr/lib/pve-microvm/reapply ;; esac
   ```
   `reapply`: `patch -R --dry-run` ok → already applied, no-op; `patch --dry-run` ok → apply, restart
   pvedaemon + pveproxy; neither → touch nothing, write `/run/pve-microvm.broken`, **page directly**, exit 0.
   Must never exit non-zero (would leave qemu-server half-configured — cf. findings #2) and must page
   itself (PVE task errors are invisible to the pager — findings #16).
3. **`pve-ctr`** CLI: `create`, `update`, `rollback`.
4. **`pve-ctr-update.timer`** (systemd): for each `ctr`-tagged VM, compare registry digest (`skopeo inspect`)
   with the digest recorded in the VM config; on change: pull via Proxmox's OCI pull, rebuild root disk,
   swap into virtio0, keep the old disk as `unused0` (rollback = one `qm set`), restart. Run on one node only
   (e.g. a pmxcfs lock or a single designated node), not on all four.
5. **Guest kernel + ctr-init** built in CI (GitHub Actions). Bump credativ's 6.1 config to a current LTS
   (6.12+), keep all drivers built in, add FW_CFG_SYSFS, vsock, erofs, overlayfs. Installed to
   `/var/lib/vz/template/qemu/` (or shared storage). Takes effect on each VM's next restart.

Rollout: Ansible playbook `70-microvm.yml` in the kit; install on **all four nodes** (VM configs in /etc/pve
are cluster-wide; an unpatched node cannot start a microvm).

## Known limits

- Live migration works only toward a CPU that has every feature the guest started with, which is why every container starts on `START_NODE`, the node with the least capable CPU (see "CPU model" in `docs/storage-pilot.md`). `pve-ctr move` is offline and works anywhere. Keep microVMs out of HA rules that live-migrate them to a weaker CPU.
- No PCI bus → no passthrough; drives/NICs must be `virtio-blk-device` / `virtio-net-device`.
- vzdump/snapshots: not covered by credativ docs — test backup **and restore** before relying on it.
- Long term: post the backend patch to pve-devel (forum users already asked for PCI-bridge skipping under
  microvm). If upstreamed, components 1–2 disappear.

## Alternatives considered

- **rcarmo/pve-microvm** (Apache-2.0, .deb, OCI import): treats images as small system VMs (installs base
  services), entrypoint/env/volume/update handling undocumented, self-described "highly experimental",
  tested only on PVE 9.1.x. Useful reference, not the base.
- **Kata Containers**: does OCI→microVM well but via containerd/Kubernetes; VMs invisible to PVE = second platform.

## Test plan (node3 first)

1. Build + install package on node3; `qm create` a microvm with the slim kernel; `qm showcmd` has no PCI devices.
2. Simulate an upgrade: `apt reinstall qemu-server` → trigger re-applies; then deliberately break the patch → confirm page + `/run/pve-microvm.broken` + dpkg still clean.
3. `pve-ctr create` with nginx (stateless) and postgres (volume on virtio1); check env, user, restart via HA.
4. Image update: bump tag → timer swaps disk, data persists; `rollback` restores.
5. vzdump + restore of a ctr VM; cold migrate node3 → node2.
6. Then roll out to the other nodes with `70-microvm.yml`.

## Guardrails for an agent working on the cluster

- SSH key allowed on node3 only during testing; API via a `pveum` token scoped to a resource pool + test VMID range.
- The agent's own VM must not be on the node it is changing (put it on node2/node4, test on node3).
- Keep approval prompts on for anything touching `/etc/pve` or apt.
- node1: no large memory operations (no big live migrations) until the ECC DIMM is identified (findings #10).

## Release routine: a new qemu-server version

The patch is per qemu-server version (it edits four Perl files), so each release that changes them needs its own patch in `patches/`.

1. Get the unmodified files of that version (from a node that has it and passes `dpkg -V qemu-server`, or from the .deb).
2. `python3 -I tools/make-patch.py <dir holding PVE/>` stops with the snippet that changed if upstream moved; fix that edit and rerun. `tools/rebase.sh <version>` does the same from a test image.
3. Build a test image of that version (`test/Dockerfile`; when apt cannot resolve the old dependencies, install the newest stack and force the one package: `dpkg -i --force-all qemu-server_<version>.deb`) and run `test/run.sh <image>`.
4. Bump `Version:` in `package/DEBIAN/control`, run `./build.sh`, commit the patch with the package.

Installed nodes: a qemu-server upgrade triggers `pve-microvm apply`, which picks the first packaged patch that applies without fuzz. If none does it pages "no patch applies" and changes nothing, so the packaged patches must be ahead of what the nodes can upgrade to. A first install pages nothing (a person applies next); set `PVE_MICROVM_NO_NOTIFY=1` for a hand-run upgrade of the package itself.
