#!/usr/bin/python3 -I
"""pve-ctr-backup against stand-in ceph, mount and backup client: python3 -I test/pve-ctr-backup-checks.py"""
import argparse, datetime, importlib.machinery, importlib.util, json, os, shutil, subprocess, sys, tempfile

path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "package", "usr", "sbin", "pve-ctr-backup")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "package", "usr", "lib", "pve-microvm"))
sys.dont_write_bytecode = True
loader = importlib.machinery.SourceFileLoader("pve_ctr_backup", path)
m = importlib.util.module_from_spec(importlib.util.spec_from_loader("pve_ctr_backup", loader))
loader.exec_module(m)
import ctrconf  # noqa: E402

bad = []


def expect(what, ok):
    print(("ok: " if ok else "FAIL: ") + what)
    if not ok:
        bad.append(what)


def done(stdout="", rc=0, stderr=""):
    return argparse.Namespace(returncode=rc, stdout=stdout, stderr=stderr)


class Stand:
    """Stands in for ceph, mount, umount and proxmox-backup-client. `fail` maps the first word that identifies a call to an error."""

    def __init__(self, root, fail=None, shots=()):
        self.root, self.calls, self.fail, self.envs, self.shots = root, [], fail or {}, [], shots

    def __call__(self, cmd, env=None, timeout=None, check=True):
        self.calls.append(list(cmd))
        self.envs.append(env)
        key = " ".join(cmd[:5]) if cmd[0] != "proxmox-backup-client" else "pbc " + cmd[1]
        for name, error in self.fail.items():
            if key.startswith(name) or (name in key):
                if error == "timeout":
                    raise subprocess.TimeoutExpired(cmd, timeout)
                if check:
                    raise subprocess.CalledProcessError(1, cmd, "", error)
                return done(rc=1, stderr=error)
        if cmd[:3] == ["ceph", "fs", "subvolume"] and cmd[3] == "ls":
            return done(json.dumps([{"name": "122-pgsql"}, {"name": "123-s3"}]))
        if cmd[:3] == ["ceph", "mon", "dump"]:
            return done(json.dumps({"mons": [{"public_addrs": {"addrvec": [{"addr": "10.6.0.1:3300"}]}},
                                             {"public_addrs": {"addrvec": [{"addr": "10.6.0.2:3300"}]}}]}))
        if cmd[0] == "umount":
            shutil.rmtree(cmd[1], ignore_errors=True)  # what is mounted there goes away with the mount
        if cmd[0] == "mount":
            snap = next(c for c in self.calls if c[:5] == ["ceph", "fs", "subvolume", "snapshot", "create"])[7]
            os.makedirs(f"{cmd[4]}/.snap/{snap}/52be981b/data", exist_ok=True)
            os.makedirs(f"{cmd[4]}/.snap/{snap}/.meta", exist_ok=True)
        if cmd[:3] == ["proxmox-backup-client", "snapshot", "list"]:
            return done(json.dumps([{"backup-time": t} for t in self.shots]))
        return done()


with tempfile.TemporaryDirectory() as root:
    m.MOUNT_ROOT = root + "/mnt"
    pw = root + "/pw"
    with open(pw, "w") as f:
        f.write("s3cr3t\n")
    base, _ = ctrconf.resolve({"BACKUP_REPOSITORY": "u@pbs!t@srv:ds", "BACKUP_PASSWORD_FILE": pw, "BACKUP_FINGERPRINT": "aa:bb",
                               "BACKUP_NAMESPACE": "", "BACKUP_KEEP_DAILY": "7", "BACKUP_KEEP_WEEKLY": "4"}, path="/nonexistent")

    # --- a good run of one folder
    st = Stand(root)
    ok, message = m.Backup(base, st).backup_folder("122-pgsql")
    names = [" ".join(c[:2] if c[0] != "ceph" else c[:4] + c[4:5]) for c in st.calls]
    i_snap = next(i for i, c in enumerate(st.calls) if c[:5] == ["ceph", "fs", "subvolume", "snapshot", "create"])
    i_back = next(i for i, c in enumerate(st.calls) if c[:2] == ["proxmox-backup-client", "backup"])
    i_prune = next(i for i, c in enumerate(st.calls) if c[:2] == ["proxmox-backup-client", "prune"])
    i_rm = next(i for i, c in enumerate(st.calls) if c[:5] == ["ceph", "fs", "subvolume", "snapshot", "rm"])
    expect("a folder is backed up: snapshot, back up, prune, remove the snapshot, in that order", ok and i_snap < i_back < i_prune < i_rm)
    expect("the backup is read from the snapshot, not the live folder", ".snap/pvectr-bk-" in st.calls[i_back][2] and st.calls[i_back][2].endswith("/52be981b"))
    expect("the group is host/pve-ctr-<folder>", st.calls[i_back][st.calls[i_back].index("--backup-id") + 1] == "pve-ctr-122-pgsql"
           and st.calls[i_back][st.calls[i_back].index("--backup-type") + 1] == "host")
    expect("the prune keeps the configured daily and weekly copies", st.calls[i_prune][2] == "host/pve-ctr-122-pgsql" and "7" in st.calls[i_prune] and "4" in st.calls[i_prune])
    mount = next(c for c in st.calls if c[0] == "mount")
    expect("the mount is read-only, of the folder's directory, with the monitors found from the cluster",
           mount[3].startswith("10.6.0.1,10.6.0.2:/volumes/ctr/122-pgsql") and "ro" in mount[-1] and "fs=ctrfs" in mount[-1])
    expect("the mount is undone and its directory removed", any(c[0] == "umount" for c in st.calls) and not os.path.exists(m.MOUNT_ROOT + "/122-pgsql"))
    be = st.envs[i_back]
    expect("the password and fingerprint go in the environment, never on a command line",
           be["PBS_PASSWORD"] == "s3cr3t" and be["PBS_REPOSITORY"] == "u@pbs!t@srv:ds" and be["PBS_FINGERPRINT"] == "aa:bb"
           and not any("s3cr3t" in " ".join(c) for c in st.calls))

    # --- failures: everything is cleaned up whatever happens
    # (what goes wrong, the stand-in's failure, text in the report, is a snapshot made, is it mounted)
    for what, fail, text, snapshot_made, mount_made in (
            ("the backup client failing", {"pbc backup": "connection refused"}, "connection refused", True, True),
            ("the backup client hanging", {"pbc backup": "timeout"}, "gave up after", True, True),
            ("the mount failing", {"mount -t": "mount error"}, "mount error", True, False),
            ("the snapshot failing", {"ceph fs subvolume snapshot create": "no space"}, "no space", False, False)):
        st = Stand(root, fail=fail)
        ok, message = m.Backup(base, st).backup_folder("123-s3")
        removed = any(c[:5] == ["ceph", "fs", "subvolume", "snapshot", "rm"] for c in st.calls)
        unmounted = any(c[0] == "umount" for c in st.calls)
        expect(f"{what}: reported as a failure with the reason", not ok and text in message)
        expect(f"{what}: what was made is removed and nothing else is attempted", removed == snapshot_made and unmounted == mount_made
               and not os.path.exists(m.MOUNT_ROOT + "/123-s3"))
    st = Stand(root, fail={"pbc prune": "not allowed"})
    ok, message = m.Backup(base, st).backup_folder("123-s3")
    expect("a prune that fails is reported although the backup itself was made", not ok and "pruning failed" in message and "backed up" in message)

    # --- which folders
    b = m.Backup(base, Stand(root))
    expect("with no --only every folder is backed up", b.pick([]) == ["122-pgsql", "123-s3"])
    expect("--only takes a VM id or a folder name", b.pick(["123"]) == ["123-s3"] and b.pick(["122-pgsql"]) == ["122-pgsql"])
    try:
        b.pick(["999"])
        expect("--only with an unknown folder is refused", False)
    except SystemExit:
        expect("--only with an unknown folder is refused", True)

    # --- run: exit status and alerts
    sent = []
    m.alert = sent.append
    st = Stand(root, fail={"pbc backup": "boom"})
    code = m.run_cmd(m.Backup(base, st), argparse.Namespace(only=None, dry_run=False))
    expect("a run where folders failed exits non-zero and sends one alert naming them", code == 1 and len(sent) == 1 and "122-pgsql" in sent[0] and "123-s3" in sent[0])
    sent.clear()
    code = m.run_cmd(m.Backup(base, Stand(root)), argparse.Namespace(only=None, dry_run=False))
    expect("a clean run exits 0 and sends nothing", code == 0 and not sent)
    st = Stand(root)
    code = m.run_cmd(m.Backup(base, st), argparse.Namespace(only=None, dry_run=True))
    expect("--dry-run changes nothing", code == 0 and not any(c[:2] == ["proxmox-backup-client", "backup"] or c[0] == "mount" for c in st.calls)
           and not any(c[:5] == ["ceph", "fs", "subvolume", "snapshot", "create"] for c in st.calls))

    # --- restore
    t1, t2 = 1766112123, 1766198523
    when = lambda t: datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    st = Stand(root, shots=(t2, t1))
    dest = root + "/restored"
    m.restore_cmd(m.Backup(base, st), argparse.Namespace(folder="123-s3", to=dest, snapshot=None))
    r = next(c for c in st.calls if c[:2] == ["proxmox-backup-client", "restore"])
    expect("restore takes the latest backup by default and restores into the new directory",
           r[2] == f"host/pve-ctr-123-s3/{when(t2)}" and r[3:5] == ["folder.pxar", dest])
    st = Stand(root, shots=(t2, t1))
    m.restore_cmd(m.Backup(base, st), argparse.Namespace(folder="123-s3", to=root + "/restored2", snapshot=when(t1)))
    r = next(c for c in st.calls if c[:2] == ["proxmox-backup-client", "restore"])
    expect("--snapshot picks that time", r[2] == f"host/pve-ctr-123-s3/{when(t1)}")
    for what, kw in (("a directory that is not empty", {"to": dest}), ("an unknown time", {"to": root + "/restored3", "snapshot": "2020-01-01T00:00:00Z"})):
        with open(dest + "/file", "w") as f:
            f.write("x")
        try:
            m.restore_cmd(m.Backup(base, Stand(root, shots=(t1,))), argparse.Namespace(folder="123-s3", snapshot=kw.get("snapshot"), to=kw["to"]))
            expect(f"restore refuses {what}", False)
        except SystemExit:
            expect(f"restore refuses {what}", True)
    try:
        m.restore_cmd(m.Backup(base, Stand(root, shots=())), argparse.Namespace(folder="123-s3", snapshot=None, to=root + "/restored4"))
        expect("restore with no backups says so", False)
    except SystemExit:
        expect("restore with no backups says so", True)

    # --- settings
    off, _ = ctrconf.resolve({}, path="/nonexistent")
    try:
        m.Backup(off, Stand(root)).env()
        expect("without BACKUP_REPOSITORY nothing runs and the message says how to set it", False)
    except SystemExit:
        expect("without BACKUP_REPOSITORY nothing runs and the message says how to set it", True)
    expect("the defaults keep 7 daily and 4 weekly", off["BACKUP_KEEP_DAILY"] == 7 and off["BACKUP_KEEP_WEEKLY"] == 4 and off["BACKUP_REPOSITORY"] == "")
    st = Stand(root)
    m.Backup({**base, "BACKUP_NAMESPACE": "ctr"}, st).client("list")
    expect("a namespace is passed to the client", st.calls[-1][-2:] == ["--ns", "ctr"])

sys.exit(1 if bad else 0)
