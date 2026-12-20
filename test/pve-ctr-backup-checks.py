#!/usr/bin/python3 -I
"""pve-ctr-backup against stand-in ceph, mount and backup client: python3 -I test/pve-ctr-backup-checks.py"""
import argparse, contextlib, datetime, glob, importlib.machinery, importlib.util, io, json, os, shutil, subprocess, sys, tempfile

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
    m.restore_cmd(m.Backup(base, st), argparse.Namespace(folder="123-s3", to=dest, snapshot=None, dump=False))
    r = next(c for c in st.calls if c[:2] == ["proxmox-backup-client", "restore"])
    expect("restore takes the latest backup by default and restores into the new directory",
           r[2] == f"host/pve-ctr-123-s3/{when(t2)}" and r[3:5] == ["folder.pxar", dest])
    st = Stand(root, shots=(t2, t1))
    m.restore_cmd(m.Backup(base, st), argparse.Namespace(folder="123-s3", to=root + "/restored2", snapshot=when(t1), dump=False))
    r = next(c for c in st.calls if c[:2] == ["proxmox-backup-client", "restore"])
    expect("--snapshot picks that time", r[2] == f"host/pve-ctr-123-s3/{when(t1)}")
    for what, kw in (("a directory that is not empty", {"to": dest}), ("an unknown time", {"to": root + "/restored3", "snapshot": "2020-01-01T00:00:00Z"})):
        with open(dest + "/file", "w") as f:
            f.write("x")
        try:
            m.restore_cmd(m.Backup(base, Stand(root, shots=(t1,))), argparse.Namespace(folder="123-s3", snapshot=kw.get("snapshot"), to=kw["to"], dump=False))
            expect(f"restore refuses {what}", False)
        except SystemExit:
            expect(f"restore refuses {what}", True)
    try:
        m.restore_cmd(m.Backup(base, Stand(root, shots=())), argparse.Namespace(folder="123-s3", snapshot=None, to=root + "/restored4", dump=False))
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


def fake_run(result=(0, ""), size=4000, log=None):
    def run(vmid, task, dest, timeout):
        if log is not None:
            log.append((vmid, task["name"], dest, timeout))
        with open(dest, "wb") as f:
            f.write(b"x" * size)
        return result
    return run


# --- backup tasks: commands that run inside a container, defined in files
HERE = os.path.dirname(os.path.abspath(__file__))
EXAMPLES = os.path.join(HERE, "..", "docs", "examples", "backup-tasks")
REDIS = open(EXAMPLES + "/redis.conf").read()

with tempfile.TemporaryDirectory() as root:
    local = root + "/etc-backup.d"
    os.makedirs(local)
    expect("the package ships no backup task for any program", not os.path.exists(os.path.join(HERE, "..", "package", "usr", "lib", "pve-microvm", "backup-tasks"))
           and not glob.glob(os.path.join(HERE, "..", "package", "etc", "pve-ctr-backup.d", "*")) and m.read_tasks(local) == ({}, []))
    shutil.copy(EXAMPLES + "/postgres.conf", local)
    tasks, problems = m.read_tasks(local)
    pg = tasks["postgres"]
    expect("the PostgreSQL example parses: pg_dumpall as the postgres user, compressed", not problems and pg["command"][0] == "pg_dumpall"
           and pg["user"] == "postgres" and pg["compress"] and pg["output"].endswith(".sql") and "{vmid}" in pg["restore"])
    shutil.copy(EXAMPLES + "/redis.conf", local)
    tasks, problems = m.read_tasks(local)
    expect("a second task file adds a second task, with no change to the script", not problems and "redis" in tasks and tasks["redis"]["command"] == ["redis-cli", "--rdb", "-"]
           and tasks["redis"]["compress"] is False and tasks["redis"]["user"] == "" and tasks["redis"]["image"] == ["redis", "bitnami/redis"])
    open(local + "/postgres.conf", "a").write("\nenabled = no\n")
    tasks, _ = m.read_tasks(local)
    expect("enabled = no switches a task off", "postgres" not in tasks and "redis" in tasks)
    shutil.copy(EXAMPLES + "/postgres.conf", local)
    open(local + "/broken.conf", "w").write("[task]\nimage = x\n")
    open(local + "/slash.conf", "w").write("[task]\nimage = x\ncommand = true\noutput = ../x\n")
    tasks, problems = m.read_tasks(local)
    expect("a broken task file is reported and skipped, the others still work", len(problems) == 2 and "postgres" in tasks and "broken" not in tasks and "slash" not in tasks)
    os.unlink(local + "/broken.conf"); os.unlink(local + "/slash.conf")
    tasks, _ = m.read_tasks(local)

    match = lambda name, image: m.task_matches(tasks[name], image)
    expect("image matching ignores registry, tag and digest", match("postgres", "docker.io/library/postgres:19-alpine")
           and match("postgres", "registry.example.org:5000/postgres@sha256:abcd") and match("postgres", "postgres") and match("redis", "docker.io/library/redis:7"))
    expect("image matching does not match look-alikes", not match("postgres", "docker.io/postgis/postgis:16") and not match("postgres", "docker.io/library/postgresql-exporter:1")
           and not match("redis", "docker.io/library/redis-exporter") and match("redis", "docker.io/bitnami/redis:7"))

    CONTAINERS = {"122-pgsql": {"vmid": 122, "image": "docker.io/library/postgres:19-alpine", "folder": "122-pgsql"},
                  "123-s3": {"vmid": 123, "image": "docker.io/chrislusf/seaweedfs:latest", "folder": "123-s3"},
                  "124-pg": {"vmid": 124, "image": "registry.example.org/team/mydb:1", "folder": "124-pg"},
                  "126-cache": {"vmid": 126, "image": "docker.io/library/redis:7", "folder": "126-cache"}}
    m.MOUNT_ROOT = root + "/mnt"
    pw = root + "/pw"
    open(pw, "w").write("s3cr3t\n")
    base, _ = ctrconf.resolve({"BACKUP_REPOSITORY": "u@pbs!t@srv:ds", "BACKUP_PASSWORD_FILE": pw, "BACKUP_NAMESPACE": "",
                               "BACKUP_DUMP_DIR": root + "/dumps"}, path="/nonexistent")
    d = ctrconf.resolve({}, path="/nonexistent")[0]
    expect("the defaults run every task whose image matches, with output kept under /var/tmp", d["BACKUP_TASKS"] == "auto" and d["BACKUP_TASK_MAP"] == ""
           and d["BACKUP_DUMP_DIR"] == "/var/tmp/pve-ctr-backup")
    B = lambda st=None, run=None, **v: m.Backup({**base, **v}, st or Stand(root), task_runner=run or fake_run(), containers=CONTAINERS, tasks=tasks)
    names = lambda folder, **v: [t["name"] for _, t in B(**v).tasks_for(folder)]
    expect("auto: each container gets the tasks whose image matches, and others get none",
           names("122-pgsql") == ["postgres"] and names("126-cache") == ["redis"] and names("123-s3") == [] and names("124-pg") == [] and names("999-none") == [])
    expect("none runs nothing; a list of task names runs only those", names("122-pgsql", BACKUP_TASKS="none") == [] and names("126-cache", BACKUP_TASKS="postgres") == []
           and names("126-cache", BACKUP_TASKS="redis,postgres") == ["redis"])
    expect("BACKUP_TASK_MAP gives a task whatever the image, and combines with auto",
           names("124-pg", BACKUP_TASK_MAP="124=postgres") == ["postgres"] and names("124-pg", BACKUP_TASK_MAP="124=postgres", BACKUP_TASKS="none") == ["postgres"]
           and names("122-pgsql", BACKUP_TASK_MAP="122=redis") == ["postgres", "redis"] and names("124-pg", BACKUP_TASK_MAP="125=postgres, 124=nosuch") == [])


with tempfile.TemporaryDirectory() as root:
    m.MOUNT_ROOT = root + "/mnt"
    open(root + "/pw", "w").write("s3cr3t\n")
    base, _ = ctrconf.resolve({"BACKUP_REPOSITORY": "u@pbs!t@srv:ds", "BACKUP_PASSWORD_FILE": root + "/pw", "BACKUP_NAMESPACE": "",
                               "BACKUP_DUMP_DIR": root + "/dumps"}, path="/nonexistent")
    tasks, _ = m.read_tasks(EXAMPLES)
    tasks["redis"] = dict(name="redis", image=["redis"], command=["redis-cli", "--rdb", "-"], user="", output="dump.rdb", compress=False, restore="copy {file}")
    B = lambda st, run=None, **v: m.Backup({**base, **v}, st, task_runner=run or fake_run(), containers=CONTAINERS, tasks=tasks)

    # the task output goes in the same backup as a second archive, with a manifest, and is gone from the node afterwards
    log, st = [], Stand(root)
    ok, message = B(st, fake_run(log=log)).backup_folder("122-pgsql")
    back = next(c for c in st.calls if c[:2] == ["proxmox-backup-client", "backup"])
    expect("a container with a task is backed up with a second archive, dump.pxar, in the same snapshot",
           ok and back[2].startswith("folder.pxar:") and back[3] == f"dump.pxar:{root}/dumps/122-pgsql" and "postgres 3 KiB" in message)
    expect("the task runs for the right VM, into <output>.gz, with the folder timeout",
           log[0][:2] == (122, "postgres") and log[0][2].endswith("/pg_dumpall.sql.gz") and log[0][3] == 120 * 60)
    expect("the output directory is removed once the backup is sent", not os.path.exists(root + "/dumps/122-pgsql"))
    seen = {}
    def keep(st):
        orig = st.__call__
    class Keeping(Stand):
        def __call__(self, cmd, env=None, timeout=None, check=True):
            if cmd[:2] == ["proxmox-backup-client", "backup"]:
                seen["files"] = sorted(os.listdir(cmd[3].split(":", 1)[1]))
                seen["manifest"] = json.load(open(cmd[3].split(":", 1)[1] + "/manifest.json"))
            return super().__call__(cmd, env, timeout, check)
    B(Keeping(root)).backup_folder("126-cache")
    expect("the archive holds the file (without .gz when the task does not compress) and a manifest with the restore note",
           seen["files"] == ["dump.rdb", "manifest.json"] and seen["manifest"][0]["task"] == "redis" and seen["manifest"][0]["restore"] == "copy dump.rdb"
           and seen["manifest"][0]["vmid"] == 126 and seen["manifest"][0]["command"] == ["redis-cli", "--rdb", "-"])
    st = Stand(root)
    ok, message = B(st).backup_folder("123-s3")
    expect("a container with no task has no dump archive", ok and not any(a.startswith("dump.pxar") for c in st.calls for a in c))

    # a container without exec is skipped with a note, and is not a failure
    st = Stand(root)
    ok, message = B(st, fake_run(result=(1, "pve-ctr: VM 7 was made without exec; turn it on"))).backup_folder("122-pgsql")
    back = next(c for c in st.calls if c[:2] == ["proxmox-backup-client", "backup"])
    expect("without exec the folder is still backed up, with a note saying how to turn exec on, and it is not a failure",
           ok and "update 122 --exec yes" in message and not any(a.startswith("dump.pxar") for a in back))

    # a task that fails after exec is on: the folder is still backed up, and the run counts as failed
    for what, result, size, words in (("a failing command", (1, "pg_dumpall: error: connection failed"), 4000, "connection failed"),
                                      ("an empty output", (0, ""), 20, "produced nothing"),
                                      ("a task that timed out", (124, "gave up after 120 minutes"), 4000, "gave up")):
        st = Stand(root)
        ok, message = B(st, fake_run(result=result, size=size)).backup_folder("122-pgsql")
        back = next((c for c in st.calls if c[:2] == ["proxmox-backup-client", "backup"]), None)
        expect(f"{what}: the folder is still backed up, the run is a failure and says which task and why",
               not ok and words in message and "postgres" in message and back is not None and not any(a.startswith("dump.pxar") for a in back)
               and not os.path.exists(root + "/dumps/122-pgsql"))

    # two tasks on one container: one fails, the other's output is still kept
    calls = {"n": 0}
    def one_fails(vmid, task, dest, timeout):
        calls["n"] += 1
        open(dest, "wb").write(b"x" * 4000)
        return (1, "boom") if task["name"] == "postgres" else (0, "")
    st = Stand(root)
    ok, message = B(st, one_fails, BACKUP_TASK_MAP="122=redis").backup_folder("122-pgsql")
    back = next(c for c in st.calls if c[:2] == ["proxmox-backup-client", "backup"])
    expect("with two tasks, a failure of one does not lose the other", not ok and "postgres failed" in message and "redis" in message and f"dump.pxar:{root}/dumps/122-pgsql" in back and calls["n"] == 2)

    st = Stand(root, fail={"pbc backup": "connection refused"})
    ok, message = B(st).backup_folder("122-pgsql")
    expect("a backup that fails leaves no task output on the node", not ok and not os.path.exists(root + "/dumps/122-pgsql"))

    # restore --dump prints the restore notes from the manifest
    t1 = int(datetime.datetime(2026, 12, 19, 2, 42, 3, tzinfo=datetime.timezone.utc).timestamp())
    class Restoring(Stand):
        def __call__(self, cmd, env=None, timeout=None, check=True):
            if cmd[:2] == ["proxmox-backup-client", "restore"] and cmd[3] == "dump.pxar":
                os.makedirs(cmd[4], exist_ok=True)
                json.dump([dict(task="postgres", file="pg_dumpall.sql.gz", vmid=122, restore="gunzip -c pg_dumpall.sql.gz | psql")], open(cmd[4] + "/manifest.json", "w"))
            return super().__call__(cmd, env, timeout, check)
    st = Restoring(root, shots=(t1,))
    buf = io.StringIO()
    import contextlib
    with contextlib.redirect_stdout(buf):
        m.restore_cmd(B(st), argparse.Namespace(folder="122-pgsql", snapshot=None, to=root + "/rd", dump=True))
    rc = next(c for c in st.calls if c[:3] == ["proxmox-backup-client", "restore", "host/pve-ctr-122-pgsql/2026-12-19T02:42:03Z"])
    expect("restore --dump restores the task archive and shows each file's restore note", rc[3] == "dump.pxar" and "gunzip -c pg_dumpall.sql.gz | psql" in buf.getvalue()
           and "postgres" in buf.getvalue())

    # `tasks` shows what is defined and who gets what; a dry run says which tasks it would run; a broken file fails the run
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = m.tasks_cmd(B(Stand(root)), argparse.Namespace())
    out = buf.getvalue()
    expect("`tasks` lists each task with its images and command, and what each container would get",
           code == 0 and "postgres: images postgres; runs `pg_dumpall --clean --if-exists` as postgres" in out and "122-pgsql (docker.io/library/postgres:19-alpine): postgres" in out and ": postgres" in out
           and "123-s3 (docker.io/chrislusf/seaweedfs:latest): no task" in out and "126-cache (docker.io/library/redis:7): redis" in out)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        m.run_cmd(B(Stand(root)), argparse.Namespace(only="122,123", dry_run=True))
    expect("a dry run says which tasks it would run, and changes nothing", "122-pgsql: and run the task postgres" in buf.getvalue() and "123-s3:" not in buf.getvalue().split("\n", 1)[1])
    empty = m.Backup(base, Stand(root), containers=CONTAINERS, tasks={})
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        m.tasks_cmd(empty, argparse.Namespace())
    expect("with no tasks `tasks` says none are defined and points at the docs", "no tasks defined" in buf.getvalue() and "docs/backups.md" in buf.getvalue())
    st = Stand(root)
    broken = m.Backup(base, st, task_runner=fake_run(), containers=CONTAINERS, tasks=tasks)
    broken.task_problems = ["/etc/pve-ctr-backup.d/x.conf: image, command and output are needed"]
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = m.run_cmd(broken, argparse.Namespace(only="123", dry_run=False))
    expect("a broken task file makes the run a failure, so a backup does not quietly lack its dump", code == 1 and "FAIL task file" in buf.getvalue())

    # the real runner: stream, compress, report the status and stderr; the command and user come from the task
    stub = root + "/stub"
    os.makedirs(stub)
    with open(stub + "/pve-ctr", "w") as f:
        f.write("#!/bin/sh\necho \"$@\" >&2\nseq 1 1000\nexit ${STUB_STATUS:-0}\n")
    os.chmod(stub + "/pve-ctr", 0o755)
    os.environ["PATH"] = stub + ":" + os.environ["PATH"]
    import gzip
    dest = root + "/real.sql.gz"
    status, text = m.run_task(122, tasks["postgres"], dest, 60)
    lines = gzip.open(dest, "rt").read().split()
    expect("the runner compresses what the command wrote and runs it as the task's user through pve-ctr exec",
           status == 0 and lines[0] == "1" and lines[-1] == "1000" and "exec 122 -u postgres -- pg_dumpall --clean --if-exists" in open(dest + ".err").read())
    dest = root + "/real.rdb"
    status, _ = m.run_task(126, tasks["redis"], dest, 60)
    expect("a task without a user and without compression runs as the container's user and stores the bytes as they are",
           status == 0 and open(dest).read().split()[-1] == "1000" and "exec 126 -- redis-cli --rdb -" in open(dest + ".err").read())
    os.environ["STUB_STATUS"] = "3"
    status, text = m.run_task(122, tasks["postgres"], root + "/f.gz", 60)
    expect("a failing command's status and its stderr are returned", status == 3 and "pg_dumpall" in text)

sys.exit(1 if bad else 0)
