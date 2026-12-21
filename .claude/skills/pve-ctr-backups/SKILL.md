---
name: pve-ctr-backups
description: Set up, check or change backups for pve-ctr containers (pve-microvm-local): the Proxmox Backup Server settings, the nightly systemd timer on one node, backup tasks that run a command inside a container (a database dump), and restores. Use when someone asks how to back up or restore a pve-ctr container, add a database dump, move or change the backup timer, or find where backup files live.
---

# Backups for pve-ctr containers

Read `docs/backups.md` in the project first; it is the reference and this is the order to work in. Everything is optional: with
`BACKUP_REPOSITORY` empty and the timer not enabled, nothing is backed up and nothing runs. If the person does not want backups, stop.

## Facts to keep straight

- The commands are `pve-ctr-backup` (run as root on a node) and `pve-ctr exec`. The settings file is `/etc/pve-ctr.conf`;
  `pve-ctr config` shows each value and where it came from. Every setting is also a flag (`--set KEY=value`) and an environment
  variable (`PVE_CTR_KEY`).
- Backups run on **one** node. The timer is `pve-ctr-backup.timer`, and the package never enables it.
- **Backup task files live in `/etc/pve-ctr-backup.d/NAME.conf` on that node**, not in the cluster file system and not in the project.
  `pve-ctr-backup add-task FILE` installs one; `pve-ctr-backup tasks` shows what the node would run and whether it has the timer.
- A task runs a command *inside* the container through `pve-ctr exec`; the container needs exec on (`pve-ctr update VMID --exec yes`,
  which restarts it once).
- The project ships no task for any program. Examples are in `docs/examples/backup-tasks/` (PostgreSQL tested, Redis not).

## Steps

1. **Ask what they want**: folder backups only, or also a logical dump of a database or another program's export; and which node
   will run the timer.
2. **Server and settings.** They need a Proxmox Backup Server API token with the backup right on a datastore, its secret in a root-only
   file, and `BACKUP_REPOSITORY`, `BACKUP_PASSWORD_FILE` (and `BACKUP_FINGERPRINT` if the certificate is not trusted) in
   `/etc/pve-ctr.conf` on the backup node. Never put the secret on a command line, in a task file or in a file under version control.
3. `pve-ctr-backup check`, then `pve-ctr-backup run --dry-run`, then one real `pve-ctr-backup run --only VMID`.
4. **Tasks, if wanted.** Try the command by hand first: `pve-ctr exec VMID -u USER -- COMMAND | wc -c` must exit 0 and print a sensible
   size. Write the task file (`image`, `command`, `user`, `output`, `compress`, `restore`; format in `docs/backups.md`), install it with
   `pve-ctr-backup add-task`, check with `pve-ctr-backup tasks`, back up that one container, and do a test restore with
   `pve-ctr-backup restore FOLDER --to /new/empty/dir --dump`. Try the restore note on a spare container.
5. **Timer.** On the one node: `systemctl enable --now pve-ctr-backup.timer`; check with `systemctl list-timers pve-ctr-backup.timer`.
   To change the time use `systemctl edit pve-ctr-backup.timer` with `OnCalendar=` (empty) then the new `OnCalendar=`.
6. **Moving it** to another node: enable the timer there, disable it here, and put the settings, the password file and the task files on
   the new node.

## Guardrails

- Ask before anything that restarts a production container (`pve-ctr update --exec yes`), touches `/etc/pve` or runs `apt` on a node.
- Test on a spare container first; destroy it afterwards, and forget any test backups from the server by their exact names.
- Task files, examples and notes in a clone of the project must hold no secrets and no names of the person's own nodes or
  containers. Name site-specific files `*.local.conf` so git ignores them.
- Report failures as they are: if a restore was not tested, say so.
