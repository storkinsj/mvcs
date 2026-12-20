# Design: `pve-ctr exec`

Status: implemented in 0.26.0 (guest side in `ctr-init/exec.go`, node side in `package/usr/lib/pve-microvm/ctrexec.py` and `pve-ctr exec`).
What differs from the first draft, and what was measured, is in "As built" at the end.

## Goal

Run a command inside a running container from the node that hosts it, the way `docker exec` or `kubectl exec` do:

    pve-ctr exec VMID [-i] [-t] [-u USER] [-w DIR] [-e NAME=VALUE]... -- COMMAND [ARGS...]

It must work without installing anything in the image (most images have no `sshd`), without putting a network port on the
container (the workload must not be reachable from the storage network, and a new listener on the guest network is a new attack
surface), and from any node of the cluster.

## What was checked

On a spare 512 MB container with a vsock device added to its QEMU arguments:

- `-device vhost-vsock-device,guest-cid=<VMID>` attaches to a microvm guest and the guest boots normally. The guest kernel already
  has `CONFIG_VSOCKETS` and `CONFIG_VIRTIO_VSOCKETS`; the nodes already load `vhost_vsock`.
- From the node, `connect(AF_VSOCK, (<VMID>, port))` reaches the guest: with no listener the answer is `ECONNRESET`. A CID that
  does not exist answers `ENODEV`. So the transport works end to end and only the guest side is missing.

Live migration works with the device. A 2048 MB `cpu: host` container that started on the start node was live-migrated to another
node and back (8 s and 7 s, 12 ms downtime); after each move the device was present on the new node with the same CID and a vsock
connection from that node reached the guest. Not yet tested: a move while an exec session is open (see "Tests").

## Transport: vsock

vsock is a socket family that connects a guest to its own host only. There is no IP address, no routing and no firewall rule
involved, and a guest cannot reach another guest over it.

- The guest's context ID (CID) is the VMID. A VMID is unique in the cluster, so CIDs are unique on every node, and a CID does not
  change when the guest is migrated. CIDs 0 to 2 are reserved; VMIDs start at 100.
- `pve-ctr create` adds `-device vhost-vsock-device,guest-cid=<VMID>` to the VM's `args`, next to the other devices.
- `ctr-init` (PID 1 in the guest) listens on one fixed vsock port and accepts a connection only from the host's CID (2).

Alternatives that were rejected:

| Alternative | Why not |
|---|---|
| `sshd` in the image | Not in most images; adds keys and a network listener. |
| Serial console | One stream, no separate stderr or exit code, no resize, shared with the boot log. |
| QEMU guest agent | Needs the agent in every guest; its exec has no terminal, no stdin streaming after start. |
| A TCP listener in `ctr-init` | Reachable from the guest network; the network layout is deliberately not part of this. |

## Authentication

Any process on the node can open a vsock connection to any guest on that node, not only root, so the connection alone proves
nothing. Each container gets a random token at create time. It is stored in the container's configuration (the same blob that holds
its environment, readable only by whoever may read the VM configuration) and `pve-ctr exec` reads it from there. `ctr-init` closes
a connection whose first message does not carry the token (constant-time compare) and allows a small fixed number of attempts per
minute and of simultaneous sessions.

Running a command in a container as root is the power of whoever may already change the VM, so exec grants nothing new to them.
Every session is written to the journal with the command, the user and the exit status, which the cluster-wide log collection
already carries.

## Protocol

One vsock connection per exec session. The first message is a JSON line:

    {"token": "...", "argv": ["sh"], "env": ["A=1"], "cwd": "/", "user": "root", "tty": true, "rows": 40, "cols": 120}

After that both sides exchange frames: 1 byte type, 4 bytes length, data. The hello is itself frame type 0.

| Type | Direction | Meaning |
|---|---|---|
| stdin | node to guest | bytes for the process |
| stdin-eof | node to guest | close its stdin |
| stdout, stderr | guest to node | output (with a tty there is only stdout) |
| resize | node to guest | new rows and columns |
| signal | node to guest | forward SIGINT, SIGTERM, SIGHUP and so on |
| exit | guest to node | exit status (128 plus the signal number if killed), then close |

## Guest side (`ctr-init`)

Go standard library only, as today. It has no vsock type, so the socket, bind and accept calls are made with `syscall` and a
hand-built `sockaddr_vm`.

`ctr-init` already runs the container with `crun run`; each session runs `crun exec` on that container, which joins its namespaces
and cgroup, applies its capabilities and seccomp, and uses its user and environment unless the request overrides them.

- Without a terminal: pipes for stdin, stdout and stderr.
- With a terminal: `crun exec --tty --console-socket PATH`; `ctr-init` receives the pty master over that unix socket
  (`SCM_RIGHTS`), relays it, and sets its window size on a resize frame. The exact `crun exec` flags are the first thing to confirm
  against the pinned crun version when the spike starts.
- A session ends when the process exits. If the connection drops first, the process gets SIGHUP.
- Exec is refused while the container is not running (stopping, or not started yet).

## Node side (`pve-ctr exec`)

- Runs on the node that hosts the VM. From another node, `pve-ctr exec` finds the host node and re-runs itself there over `ssh`
  with a terminal when `-t` is given (the same node-to-node ssh `pve-ctr move` already uses).
- `-t` puts the local terminal in raw mode and restores it on exit; sends the size at the start and on SIGWINCH.
- Exit status of `pve-ctr exec` is the command's. 125 is for failures of exec itself, as `docker exec` does, with a message that
  says which side failed (no such container, not running, exec not enabled, token refused, guest did not answer).
- No detached mode and no attaching to the container's main process in the first version.

## Settings and existing containers

Per the project rule that every setting is both a flag and a setting:

- `EXEC` in `/etc/pve-ctr.conf` (`yes` or `no`, default `yes`) and `--exec yes|no` on `pve-ctr create`: whether new containers get
  the device and a token.
- `pve-ctr update VMID --exec yes` adds the device and token to an existing container, and `--exec no` removes them. QEMU on a microvm
  does not hot-plug, so either one restarts the container once, like `--restart` does, and warns when the container will start away
  from `START_NODE`.
- `pve-ctr exec` on a container without the device says so and names the command that adds it.

## Tests

- Guest protocol and process handling (frames, exit codes, signals, resize, token refusal, rate limit): Go tests using a unix
  socket pair in place of vsock, so they run in the build container.
- Node client: the existing Python suite style, with a fake transport.
- On a node: a spare container, then in order: non-interactive command and exit code, stdin streaming, `-t` with a shell and a
  resize, a command killed by a signal, a refused token, many sessions at once, a session during `pve-ctr update`, and live
  migration of a container with the device while a session is open.

## Decisions

- Live migration with the device works (tested), so exec does not cost live moves.
- `EXEC` defaults to `yes`. A site that does not want it sets `EXEC=no` or passes `--no-exec`. Containers that existed before get
  it with `pve-ctr update VMID --exec` and one restart; nothing changes for them until then.
- The first version has no detached mode and no attach to the container's main process.

## As built

- The flag is `--exec yes|no`, because every setting flag in `pve-ctr` takes a value. An image update keeps the token and device of
  a container that has them and does not give exec to one that had none. The token is 32 hex characters.
- The guest makes its own `/tmp` (its root is a bare tmpfs); each session keeps its pid file and console socket there.
- `pve-ctr exec` sends the client's `TERM` with `-t`, unless `-e TERM=...` is given.
- Not done: `pve-ctr check` does not yet compare device and token.

Measured on a node (a spare container, QEMU 11.0.3, `crun exec` 1.31):

| Case | Result |
|---|---|
| command output, exit status 42, stderr kept apart | as expected |
| stdin from a pipe with `-i` | arrives, then end of file |
| `-u 1000 -w /tmp -e FOO=bar` | applied |
| a command that does not exist | status 255 and crun's message (crun's own status) |
| 1 MB of output | all of it, in order |
| `-t` with a window of 31 by 97, then `stty size` | `31 97`; the command sees a terminal |
| interactive shell over a pty, `exit 3` | the client returns 3 |
| SIGTERM sent to the client | the command is signalled; the client returns 143 |
| the client killed hard | the command is hung up; nothing is left running |
| command started from a node that does not host the VM | re-run on the hosting node |
| live migration while a session is open | the migration succeeds; the open session ends at the move with "the connection to the container was lost" (status 125) and the command is hung up; a new session on the new node works at once |

An open session cannot survive a live move: vsock connections are reset when the guest changes host. That is a property of the
transport and is the documented behaviour, not something exec works around.
