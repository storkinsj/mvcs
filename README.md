# pve-microvm-local: OCI containers as microVMs on Proxmox VE

`pve-ctr` runs an OCI image (anything on a container registry) as a small QEMU `microvm` virtual machine on a Proxmox VE 9 cluster.
Each container gets its own kernel, so it is isolated like a VM, and it is managed like a VM: `qm`, the web UI, the firewall and
permissions all work. A container keeps its data in a folder on CephFS, served over NFS by a per-node NFS-Ganesha, with a size
limit the container cannot change.

If Proxmox's own LXC containers from OCI images are isolation enough for your workload, use those: they need no patch and no glue.
This project is for workloads that need their own kernel (untrusted images, kernel features).

## What you get

    pve-ctr create 200 docker.io/library/postgres:19-alpine --name db --volume /var/lib/postgresql \
            --env POSTGRES_PASSWORD=... --expose 5432 --restart on-failure
    pve-ctr ls                       every container: node, status, image, address, exposed ports, restart policy
    pve-ctr logs 200 -f              what it wrote to its console, from every node, merged by time
    pve-ctr update 200               pull the image again and swap the root disk; the data stays (rollback: pve-ctr rollback 200)
    pve-ctr move 200 NODE            stop, move offline, start on another node
    pve-ctr exec 200 -it -- sh       a shell (or any command) inside the running container, from any node; no sshd, no network port
    pve-ctr destroy 200              remove the VM and its folder
    pve-ctr-backup run               back up every container's folder to a Proxmox Backup Server (nightly with the timer),
                                     plus the output of backup tasks you define, run inside it (a database dump, say)

Every command has a manual-page style `--help`; every setting is a command line flag, an environment variable
(`PVE_CTR_<KEY>`) and a line in `/etc/pve-ctr.conf`; `pve-ctr config` shows each value and where it came from.

## How it works, in one paragraph

`pve-ctr create` pulls the image with `skopeo`, unpacks it with `umoci`, and builds a read-only root disk (erofs, else ext4) on
Ceph RBD. The container's settings (command, environment, user, volumes, restart policy) go to the guest as a small JSON blob through
QEMU's `fw_cfg`. The guest boots our own minimal kernel and `ctr-init` (a static Go init in `ctr-init/`), which mounts the root disk
read-only with a RAM overlay, mounts the NFS volumes, and starts the entrypoint with `crun`. When the container exits, the VM powers
off, or starts over if the restart policy says so. The `microvm` machine type needs a small patch to `qemu-server`; the package applies
it and asks again after every `qemu-server` update.

## Requirements

- Proxmox VE 9.x (developed on 9.2) with Ceph (RBD for root disks, a CephFS for container data). A patch exists for each
  `qemu-server` version tested, in `patches/`; see `docs/microvm-patch-status.md`.
- Root on the nodes. The package depends on `python3`, `skopeo`, `umoci`, `e2fsprogs`, `patch`, `perl`.
- A guest kernel and `ctr-init`, built here (`kernel/build.sh`, `ctr-init/build.sh`; Go and a kernel build environment) and carried
  in the package, or copied to `/var/lib/vz/template/qemu/` yourself.
- For backups: a Proxmox Backup Server and an API token that may back up to a datastore.

## Install

    ./build.sh                                  makes dist/pve-microvm-local_<version>_all.deb (needs only dpkg-deb)
    dpkg -i pve-microvm-local_<version>_all.deb on every node
    pve-ctr-setup status                        what exists and what is missing; changes nothing
    pve-ctr-setup cluster --apply               once: SDN VNet, CephFS, firewall groups and rules
    pve-ctr-setup node --apply                  on every node: storage address, NFS-Ganesha, boot files

Without `--apply` the setup scripts only print what they would do, and every step checks first, so running them again is safe. Read
`pve-ctr-setup --help` and `docs/storage-pilot.md` ("Portable setup") first. Then put your site's values (DNS server, client networks,
backup server) in `/etc/pve-ctr.conf`: the file lists every setting, commented out, with its default.

## Limits you should know about

- **Name your weakest node as `START_NODE`, and let every container start there.** A `cpu: host` guest keeps using the CPU features
  of the node it started on, and can be live-migrated (the UI's Migrate with "online") only to nodes that have all of them. Starting
  every container on the node with the least capable CPU makes every other node a valid target. `pve-ctr create` does that when
  `START_NODE` is set. A guest that was started on a stronger node (by `--node`, or by a restart there) cannot be moved live to a
  weaker one: the target's QEMU fails to resume it and the guest is lost. A container with an NFS volume stops doing I/O for about a
  minute after a live move while its NFS client recovers (63 s measured), then carries on without losing writes.
  `pve-ctr move` stops the container, moves it offline and starts it on the target, which is safe whatever the CPUs, but the guest
  then has the target's CPU features. `pve-ctr update` and `pve-ctr move` warn when a running container will start away from
  `START_NODE`; they never block. `--cpu` and `CPU_TYPE` can name another CPU model for a container that needs one.
- **A QEMU bug with 2048 MB guests.** QEMU's microvm machine can load the initramfs over the ACPI tables (QEMU issue 3454). The build
  pads `ctr-init.gz` to a whole number of pages to avoid it; if you replace that file, keep its size a multiple of 4096
  (`docs/storage-pilot.md`, "The initramfs is padded").
- **No exec or shell into a container yet**, no health checks, no secrets store, no registry login. Logs are the console; config
  changes after create are limited (`update --restart`, `--ip`, `--expose`, `--image`).
- **Backups cover the data folders.** The VM configuration is a normal `vzdump` job. A logical dump of a database is not built in for any program: you add it as a small *backup task* file (a command run inside the container), and a tested PostgreSQL example is provided.
- Tested on one four-node cluster. A fresh cluster is the real test of `pve-ctr-setup`.

## Backups

`pve-ctr-backup` backs up each container's data folder from a CephFS snapshot to a Proxmox Backup Server, nightly with a timer, and
restores it. For anything inside a container that needs its own backup (a database dump, an export) there is a hook: a **backup task**
is a small file in `/etc/pve-ctr-backup.d/` **on the node that runs the backup**, naming the images it applies to and a command to run
inside the container; `pve-ctr-backup add-task FILE` checks a file and puts it there. No program is built in or shipped; a tested PostgreSQL example and an untested Redis one are in
`docs/examples/backup-tasks/`. The step-by-step guide, including where task files live, how to keep your own out of git and how to
restore, is [docs/backups.md](docs/backups.md). That file is the assistant skill itself (it is a link to
`.claude/skills/pve-ctr-backups/SKILL.md`), and the package installs it on every node under `/usr/share/doc/pve-microvm-local/`.

## Where everything lives

On every node, from the package:

| path | what |
|---|---|
| `/etc/pve-ctr.conf` | **the settings file**: every setting, commented out, with its default; the package keeps your edits on upgrade |
| `/usr/sbin/pve-ctr`, `pve-ctr-setup`, `pve-ctr-networks`, `pve-ctr-logd`, `pve-ctr-backup`, `pve-microvm` | the commands |
| `/usr/lib/pve-microvm/` | their libraries and the alert sender (`notify-pve`) |
| `/usr/lib/systemd/system/pve-ctr-*.service`, `*.timer` | the quota, orphan and VLAN-guard timers (enabled by the package), the log service (enabled), and the backup service and timer (**not** enabled) |
| `/usr/share/doc/pve-microvm-local/INSTALL.md` | the install notes |

Used by it but not installed by the package:

| path | what |
|---|---|
| `/var/lib/vz/template/qemu/vmlinuz-slim`, `ctr-init.gz` | the guest kernel and init every container boots; `pve-ctr-setup node` copies them from the package |
| `/etc/pve-ctr-backup.d/*.conf` | **your backup tasks**, on the node that runs the nightly backup; you create them (`pve-ctr-backup add-task`) |
| `/etc/pve/firewall/<vmid>.fw`, `/etc/pve/ctr-*`, `/etc/pve/notification-templates/default/pve-microvm-alert-*` | state kept in the cluster file system, so every node sees it: each container's firewall rules, the orphan list and mute files, the alert template |
| `/etc/network/interfaces.d/zz-ctrstor-host`, `/etc/ganesha/ganesha.conf` | written by `pve-ctr-setup` for the storage network and the NFS server |
| `/run/pve-ctr-*`, `/var/tmp/pve-ctr-backup` | working files; emptied after each run |

`pve-ctr config` prints every setting, its value and where the value came from (flag, environment, file or default).

## Repository layout

| path | what |
|---|---|
| `package/` | the Debian package: `pve-ctr`, `pve-ctr-setup`, `pve-ctr-networks`, `pve-ctr-logd`, `pve-ctr-backup`, systemd units |
| `ctr-init/` | the guest init (Go) and its tests |
| `kernel/` | the guest kernel's build and config fragment |
| `patches/`, `tools/` | the `qemu-server` patches and the scripts that make them |
| `test/` | `test/run-all.sh` runs every `test/*-checks.py` (each with `python3 -I`), the Go checks in `ctr-init/` and `gitleaks`; it needs no cluster. The same runs on every push and pull request (`.github/workflows/test.yml`). An optional git-ignored `site-patterns.local` (one regular expression per line) makes it also fail when a committed file contains your own node names or addresses |
| `docs/micro-vm-container-design.md` | the design and the decisions behind it |
| `docs/storage.md` | the storage guide, also an assistant skill (`docs/storage.md` is a link to `.claude/skills/pve-ctr-storage/SKILL.md`) |
| `docs/storage-pilot.md` | the build log: what was tried, measured and decided, newest last |

## Licence and credit

MIT, see `LICENSE`. The `qemu-server` patches derive from credativ's FrOSCon 2026 microvm work
(https://github.com/credativ/FrOSCon2026-microvm, also MIT); its notice is in `THIRD-PARTY-NOTICES.md`.
