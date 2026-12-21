---
name: pve-ctr-backups
description: Set up, check or change backups for pve-ctr containers (pve-microvm-local): the Proxmox Backup Server settings, the nightly systemd timer on one node, backup tasks that run a command inside a container (a database dump), and restores. Use when someone asks how to back up or restore a pve-ctr container, add a database dump, move or change the backup timer, or find where backup files live.
---

# Backups

What `pve-ctr-backup` does, how to set it up, how to restore, and how to hook in a backup of your own for a program running inside a
container (a database dump, say). Nothing here is specific to one program: the package ships no backup task for any of them. A
worked PostgreSQL example, which was tested, is at the end.

> **Where your backup tasks go: `/etc/pve-ctr-backup.d/NAME.conf`, on the node that runs the nightly backup** (the node where you
> enabled `pve-ctr-backup.timer`). The package does not create that directory, it is not shared between nodes, and it is outside this
> repository. Do not hunt for it: `pve-ctr-backup add-task FILE` checks a task file and puts it there for you, and
> `pve-ctr-backup tasks` prints the directory and whether this node has the timer. The settings file is `/etc/pve-ctr.conf`;
> everything else is listed in "Where everything lives" in the README.

## What is, and is not, backed up

| Part of a container | Backed up by |
|---|---|
| its data folder (what it keeps across restarts: the volumes you gave with `--volume`) | `pve-ctr-backup`, from a CephFS snapshot, to a Proxmox Backup Server |
| the output of backup tasks you define (a logical dump, an export) | `pve-ctr-backup`, in the same backup |
| its root disk | nothing: it is rebuilt from the image (`pve-ctr update`, `pve-ctr rollback`) |
| its configuration (settings, environment, secrets) | a normal `vzdump` job for the VM; add the container VMs to one |
| the Ceph cluster itself | not covered: the copy on the backup server protects against losing a folder, not the pools |

A running container is copied consistently: a CephFS snapshot of its folder is atomic, instant and free, the backup is read from the
snapshot, and the snapshot is removed afterwards. A database restored from such a copy recovers as it does after a power loss. A
task (below) gives you a second, logical copy.

## Set up

1. On the Proxmox Backup Server, make an API token that may back up to a datastore (the backup right on the datastore is enough to
   back up, prune its own groups and forget its own backups).
2. Put the secret in a file only root can read, for example `/etc/pve-ctr-backup.secret` (mode 600).
3. On every node, in `/etc/pve-ctr.conf` (or with `--set KEY=value`, or `PVE_CTR_KEY` in the environment):

        BACKUP_REPOSITORY=user@realm!token@server:datastore
        BACKUP_PASSWORD_FILE=/etc/pve-ctr-backup.secret
        BACKUP_FINGERPRINT=aa:bb:...        # only when the server's certificate is not one your nodes trust
        BACKUP_KEEP_DAILY=7                 # defaults
        BACKUP_KEEP_WEEKLY=4

   `pve-ctr config` shows every value and where it came from. The password never appears on a command line.
4. `pve-ctr-backup check` says whether the server answers with these settings. It changes nothing.
5. `pve-ctr-backup run --dry-run` says what would be backed up, including which tasks would run. Then `pve-ctr-backup run`.
6. To run it nightly, enable the timer on **one** node (see "The timer" below).

Each folder is one backup group on the server, `host/pve-ctr-<folder>`, deduplicated, so a daily run of a folder that barely changed
sends almost nothing. After a successful backup the group is pruned to the daily and weekly copies you set.

## The timer

Backups are optional and off until you set them up: the package installs a systemd service and timer but does not enable them, and
with `BACKUP_REPOSITORY` empty nothing is backed up. If you do not want backups, do nothing.

The timer is the system's own, `pve-ctr-backup.timer`, which runs `pve-ctr-backup.service` (`pve-ctr-backup run`). Run it on **one**
node only: the folders are in the cluster file system, so any node can back up all of them, and two nodes would do the work twice.

    systemctl enable --now pve-ctr-backup.timer           turn it on (02:00, up to 10 minutes of random delay)
    systemctl list-timers pve-ctr-backup.timer            when it runs next, and when it last ran
    systemctl start pve-ctr-backup.service                run it now, as the timer would
    journalctl -u pve-ctr-backup.service -e               what the last runs said
    systemctl disable --now pve-ctr-backup.timer          turn it off

To change the time without editing the packaged file, `systemctl edit pve-ctr-backup.timer` and put in the override:

    [Timer]
    OnCalendar=
    OnCalendar=*-*-* 03:30

The empty line clears the packaged time; without it both would apply.

A failure exits non-zero, shows in `systemctl --failed` and the journal, and pages through the same notifier as the other `pve-ctr`
alerts.

**Moving the timer to another node:** enable it there, disable it here, and copy the backup task files too, because they are read
on the node that runs the backup (`pve-ctr-backup add-task` on the new node, or copy the directory). The settings in
`/etc/pve-ctr.conf` and the password file must be on that node as well. `pve-ctr-backup tasks` on the new node shows what it would run.

## Look and restore

    pve-ctr-backup list [FOLDER]                     the backups on the server
    pve-ctr-backup restore FOLDER --to DIR [--snapshot TIME]
    pve-ctr-backup restore FOLDER --to DIR --dump    the output of the backup tasks, and how to load it

`--to` must be a new or empty directory. Restore as root so owners and modes are kept. To put a restored folder into a container, make a
container of the same image and volume with a new folder (`pve-ctr create ... --folder NEW`), copy the tree into that folder
(`rsync -a --numeric-ids`), and start it. A restore of a folder is not a restore of a dropped table: for that, use a task.

## Backup tasks: your own commands, run inside a container

A **task** is a command that runs inside a container (through `pve-ctr exec`) and whose output is stored in that container's backup,
as a second archive `dump.pxar`, together with a `manifest.json`. It is a small file, so the same mechanism covers PostgreSQL, Redis,
MariaDB or anything with a command that can write its data to standard output. The script contains no knowledge of any of them.

Requirements: the container has exec on (`pve-ctr update VMID --exec yes`, one restart; new containers have it by default) and the
program's own tool is in the image.

### A task file

    [task]
    image    = postgres                          which containers: image repositories, comma separated, * and ? allowed
    command  = pg_dumpall --clean --if-exists    run without a shell inside the container; its standard output is the backup
    user     = postgres                          who runs it (a name from the container's own /etc/passwd, or a number); optional
    output   = pg_dumpall.sql                    the file name in the backup; ".gz" is added with compress = yes (the default)
    compress = yes
    restore  = gunzip -c {file} | pve-ctr exec {vmid} -i -u postgres -- psql -U postgres
    enabled  = yes                               "no" switches the task off

- `image` is compared with the container's image without registry, tag and digest: `postgres` matches
  `docker.io/library/postgres:19-alpine` and `registry.example.org/postgres@sha256:...`, but not `postgis/postgis`.
- `restore` is a note for the person restoring, not something that runs. `{vmid}` and `{file}` are filled in.
- The command gets no shell, so pipes and redirections do not work in it; the output is whatever it writes to standard output.

### Where task files live, and how to put one there

- **On the node that runs the backup**, in `/etc/pve-ctr-backup.d/NAME.conf`, where `NAME` is the task's name. The package creates
  neither the directory nor any file in it, and an upgrade or removal never touches them.
- The easy way: `pve-ctr-backup add-task FILE` (on that node). It checks the file, creates the directory if needed, installs the file as
  `NAME.conf` (the file's name without `.conf` or `.local.conf`, or `--name`), refuses to replace one unless you add `--force`, and tells
  you when this node does not have the timer, so you know to run it on the node that does.
- That directory belongs to one node; it is not in the cluster file system. Only the node with the timer reads it. **If you move the
  timer to another node, put the task files there too**, or the dumps stop without any error (`pve-ctr-backup tasks` shows what a node
  would run).
- To keep them somewhere else, for example a directory you share between nodes, set `BACKUP_TASK_DIR`.
- Keep your own copy somewhere you already keep configuration: your configuration management, or a private repository. The copy is
  what restores your backup setup after reinstalling the node.

### Keeping your own task files out of the project's git

If you work in a clone of this project, name your task files `*.local.conf` (or `*.local`), or keep them in a directory called
`local/`, and git ignores them. The patterns are globs, so they catch any name that ends that way, not one fixed file name
(`.gitignore` has them, and `test/repo-checks.py` checks that they work and that the examples are not hidden by them). The examples in
`docs/examples/backup-tasks/` are the only task files the project tracks.

**A task file must not hold a secret.** The command runs inside the container, so it sees the container's own environment and files:
let the program read its password from there, as it does for the container itself. A password written into `command` would be in the
file, in the process list and in the manifest of every backup.

### Write and test one

1. Find a command that writes your data to standard output. Try it by hand, as the user you will name:

        pve-ctr exec 123 -u postgres -- pg_dumpall --clean --if-exists | gzip | wc -c

   It must exit 0 and print something sensible.
2. Write the file anywhere and install it with `pve-ctr-backup add-task FILE` (which also checks it).
3. `pve-ctr-backup tasks` lists the tasks and, for each container, the ones it gets. A file with a mistake is reported there.
4. `pve-ctr-backup run --only 123` backs up one container. Check `pve-ctr-backup list`, then restore into a scratch directory:
   `pve-ctr-backup restore FOLDER --to /root/scratch --dump`. It prints each file's restore note. Try the note on a spare container
   before you need it.

### Which containers get which task

- `BACKUP_TASKS`: `auto` (the default: every task whose `image` matches), `none`, or task names, comma separated.
- `BACKUP_TASK_MAP`: `VMID=task,VMID=task` gives a container a task whatever its image, for a database in a custom image.
- `BACKUP_TASK_DIR` (default `/etc/pve-ctr-backup.d`): where the task files are read from.
- `BACKUP_DUMP_DIR` (default `/var/tmp/pve-ctr-backup`): where the output is written on the node before it is sent. It needs room for the
  largest output and is emptied afterwards.
- `BACKUP_TIMEOUT_MIN` (default 120) bounds each task and each folder.

### When something is wrong

- A container made without exec is skipped, with a note saying how to turn exec on. It is not a failure, so the nightly run does not
  page for it. You will see the note in `pve-ctr-backup run`.
- A task that fails, times out or writes nothing makes the run a failure and pages, but the folder is still backed up, and so are the
  other tasks' files.
- A task file with an error makes the run a failure too, so a backup does not quietly lack its dump.

## Worked example: PostgreSQL (tested)

This is `examples/backup-tasks/postgres.conf`. It was tested on a real node against a real backup server with the official
`postgres` image: a container with a table of 500 rows was backed up, the dump restored from the server, the table dropped, the dump
loaded with the restore note's own command, and 500 rows counted.

1. The container needs exec: `pve-ctr update VMID --exec yes` (a restart, so choose the moment), unless it was made after exec existed.
2. On the node that runs the timer (the package installs the example files next to this guide):

        pve-ctr-backup add-task /usr/share/doc/pve-microvm-local/examples/backup-tasks/postgres.conf

3. `pve-ctr-backup tasks` shows `postgres` and that your container gets it. `pve-ctr-backup run --only VMID` makes one backup.
4. The backup of the folder then holds two archives: `folder.pxar` (the files) and `dump.pxar` (`pg_dumpall.sql.gz` and the manifest).
5. To restore the dump: `pve-ctr-backup restore FOLDER --to /root/scratch --dump`, then run the command it prints. Loading into a server
   that already has the roles prints two harmless errors (the `postgres` role cannot be dropped, and already exists).

The official image trusts local connections of its own `postgres` user, which is why the task needs no password. If your image does
not, make the program find its password the way the container does, in its environment or a file it reads.

`pg_dumpall` dumps every database and the roles. For a single database use `command = pg_dump --clean --if-exists -Fc DBNAME`, a
different `output` and a different `restore` note (`pg_restore`).

## Other examples

Example task files are in [examples/backup-tasks/](../../../docs/examples/backup-tasks/): `docs/examples/backup-tasks/` in the project, and
`/usr/share/doc/pve-microvm-local/examples/backup-tasks/` on a node where the package is installed. They are documentation: nothing
runs until you install one with `pve-ctr-backup add-task`.

- `redis.conf`: `redis-cli --rdb -`. **Not tested.** It relies on that command writing the snapshot to standard output; check it with
  step 1 of "Write and test one" before you rely on it.

Copy the one you need to `/etc/pve-ctr-backup.d/` and adjust it. If you test another program, a pull request that adds an example
(with the words "tested on ...") is welcome.

## Working with an AI assistant

This file is the assistant skill itself, `.claude/skills/pve-ctr-backups/SKILL.md`, so Claude Code started in a clone of the project
has it; `docs/backups.md` is a link to it, so the guide still reads as a document. The package installs it as `/usr/share/doc/pve-microvm-local/skills/pve-ctr-backups/SKILL.md`; to make it available on a node for your own user:

    mkdir -p ~/.claude/skills && ln -s /usr/share/doc/pve-microvm-local/skills/pve-ctr-backups ~/.claude/skills/pve-ctr-backups

If you give this to an assistant, these are the rules it should work by:

- Backups are optional. Ask what the person wants first (folder backups only, or also a dump) and which node runs the timer.
- Try each command by hand before writing it into a task; do the first run with `--dry-run` or `--only` for one container; do a test
  restore, and tell the person plainly which steps were not tested.
- Ask before anything that restarts a production container (`pve-ctr update VMID --exec yes`), touches `/etc/pve`, or runs `apt`.
- Test on a spare container, destroy it afterwards, and forget any test backups from the server by their exact names.
- Never put a secret in a task file, on a command line, in a note, or in a file under version control. In a clone of the project, name
  site-specific files `*.local.conf` so git ignores them, and keep your own node and container names out of anything committed.
