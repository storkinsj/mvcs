#!/usr/bin/python3 -I
"""pve-ctr's cluster-facing logic against a stand-in API: python3 -I test/pve-ctr-checks.py"""
import argparse
import contextlib
import importlib.machinery
import importlib.util
import io
import os
import sys
import tempfile

os.environ["PVE_CTR_LIB"] = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "package", "usr", "lib", "pve-microvm")
os.environ["PVE_CTR_CONF"] = "/nonexistent"  # tests use the built-in defaults
path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "package", "usr", "sbin", "pve-ctr")
loader = importlib.machinery.SourceFileLoader("pve_ctr", path)
ctr = importlib.util.module_from_spec(importlib.util.spec_from_loader("pve_ctr", loader))
sys.dont_write_bytecode = True
loader.exec_module(ctr)


def rule(pos, type_, action, **kw):
    return {"pos": pos, "type": type_, "action": action, "enable": 1, **kw}


def api():
    return {
        "/cluster/sdn/vnets": [{"vnet": "ctrnet", "zone": "z", "tag": 3}, {"vnet": "ctrstor", "zone": "z", "tag": 30}],
        "/cluster/sdn/zones/z": {"nodes": "n1"},
        "/cluster/sdn/vnets/ctrstor/subnets": [{"cidr": "10.30.0.0/24"}],
        "/cluster/firewall/options": {"enable": 1},
        "/nodes/n1/firewall/options": {"enable": 1},
        "/cluster/firewall/ipset": [{"name": "ctr-clients"}, {"name": "empty-set"}],
        "/cluster/firewall/ipset/ctr-clients": [{"cidr": "198.51.100.0/24"}, {"cidr": "fd00:1234:5678:1::/64"}],
        "/cluster/firewall/ipset/empty-set": [],
        "/cluster/firewall/groups": [{"group": "ctr-default"}, {"group": "ctr-nfs"}],
        "/cluster/firewall/groups/ctr-nfs": [rule(0, "out", "ACCEPT", proto="tcp", dport="2049", dest="10.30.0.1")],
        "/cluster/firewall/groups/ctr-default": [rule(0, "out", "DROP", dest="10.0.0.0/8")],
        "/nodes/n1/qemu/100/firewall/options": {"enable": 1, "policy_in": "DROP", "policy_out": "DROP"},
        "/nodes/n1/qemu/100/firewall/rules": [rule(0, "group", "ctr-nfs", iface="net1"),
                                             rule(1, "group", "ctr-default")],
    }



# --- size limit per folder: a stand-in for `ceph fs`
import json
ceph_calls, subvols, used_bytes = [], {"100-db": 32 * 2**30}, {}


def fake_ceph_fs(*a, check=True):
    ceph_calls.append(a)
    out = lambda text="", code=0, err="": argparse.Namespace(returncode=code, stdout=text, stderr=err)
    if a[0] == "subvolumegroup":
        return out()
    name = a[3]
    if a[1] == "info":
        return (out(json.dumps({"bytes_quota": subvols[name], "bytes_used": used_bytes.get(name, 0)}), 0)
                if name in subvols else out("", 2, "Error ENOENT"))
    if a[1] == "create":
        subvols[name] = int(a[a.index("--size") + 1])
        return out()
    if a[1] == "getpath":
        return out(f"/volumes/ctr/{name}/3f2a9c1e-0000-4b7d-9a11-5d1c2e3f4a5b\n")
    if a[1] == "ls":
        return out(json.dumps([{"name": n} for n in subvols]))
    if a[1] == "rm":
        subvols.pop(name, None)
        return out()
    sys.exit("unexpected ceph fs call " + repr(a))



ctr.ceph_fs = fake_ceph_fs
data = api()
real_pvesh_json = ctr.pvesh_json
ctr.pvesh_json = lambda *p, **kw: data[p[0]]


def options(**kw):
    base = dict(nfs="10.30.0.1:/vol", storage_ip="10.30.0.20/24", folder=None, storage_mac=None,
                nfs_version="4.0", volume=["/data"], name="db", vmid=100, quota=None)
    return argparse.Namespace(**{**base, **kw})


def dies(**kw):
    try:
        ctr.storage_config(options(**kw))
    except SystemExit:
        return True
    return False


def expect(what, ok):
    print(("ok: " if ok else "FAIL: ") + what)
    if not ok:
        sys.exit(1)


s = {**ctr.storage_config(options()), "subpath": "100-db/u"}
expect("storage entry: folder from VMID and name, NFS 4.0, a fresh MAC",
       s["folder"] == "100-db" and s["version"] == "4.0" and s["mac"].startswith("BC:24:11:"))
expect("no --nfs means a data disk", ctr.storage_config(options(nfs=None, storage_ip=None)) is None)
for what, bad in [("without a volume", dict(volume=[])), ("without an address", dict(storage_ip=None)),
                  ("without a prefix length", dict(storage_ip="10.30.0.20")),
                  ("server on another network", dict(nfs="10.31.0.1:/vol")),
                  ("address equal to the server", dict(storage_ip="10.30.0.1/24")),
                  ("folder with a slash", dict(folder="a/b")), ("folder ..", dict(folder="..")),
                  ("export with a quote", dict(nfs="10.30.0.1:/v'x")),
                  ("storage address without --nfs", dict(nfs=None))]:
    expect(f"refused: {what}", dies(**bad))

expect("with a storage card the command line names eth0",
       "ip=:::::eth0:dhcp" in ctr.kernel_cmdline(argparse.Namespace(ip="dhcp", name="x", nfs="y"))
       and "ip=dhcp" in ctr.kernel_cmdline(argparse.Namespace(ip="dhcp", name="x", nfs=None)))
expect("storage group is bound to net1 above ctr-default",
       "GROUP ctr-nfs -i net1\nGROUP ctr-default\n" in ctr.firewall_text([], True)
       and "ctr-nfs" not in ctr.firewall_text([]))


def storage():
    return ctr.storage_problems("ctrstor", "n1", "10.30.0.1")


def firewall(nic="net1"):
    return ctr.firewall_problems(100, "n1", nic)


expect("a correct setup passes", not storage() and not firewall())
for what, key, value in [
        ("storage VNet with a gateway", "/cluster/sdn/vnets/ctrstor/subnets", [{"gateway": "10.30.0.254"}]),
        ("group allowing another port", "/cluster/firewall/groups/ctr-nfs",
         [rule(0, "out", "ACCEPT", proto="tcp", dport="22", dest="10.30.0.1")]),
        ("group allowing inbound", "/cluster/firewall/groups/ctr-nfs",
         api()["/cluster/firewall/groups/ctr-nfs"] + [rule(1, "in", "ACCEPT")]),
        ("group naming another server", "/cluster/firewall/groups/ctr-nfs",
         [rule(0, "out", "ACCEPT", proto="tcp", dport="2049", dest="10.30.0.9")])]:
    data = {**api(), key: value}
    expect(f"reported: {what}", storage())
for what, rules in [
        ("storage group on every card", [rule(0, "group", "ctr-nfs"), rule(1, "group", "ctr-default")]),
        ("storage group below ctr-default",
         [rule(0, "group", "ctr-default"), rule(1, "group", "ctr-nfs", iface="net1")]),
        ("storage group missing", [rule(0, "group", "ctr-default")])]:
    data = {**api(), "/nodes/n1/qemu/100/firewall/rules": rules}
    expect(f"reported: {what}", firewall())
data = api()
expect("reported: storage group on a VM without storage", firewall(None))

# check and conflicts, from VM config text
args = ctr.vm_args({"storage": s}, "x")
conf = (f"args: {args}\nnet0: virtio=BC:24:11:00:00:01,bridge=ctrnet,firewall=1\n"
        f"net1: virtio={s['mac']},bridge=ctrstor,firewall=1\n")
ctr.output = lambda *c: conf
ctr.socket.gethostname = lambda: "n1"


def check():
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out):
            ctr.check(argparse.Namespace(vmid=100))
    except SystemExit as e:
        return e.code, out.getvalue()


expect("check passes a VM with a storage card", check()[0] == 0)
conf = conf.replace("bridge=ctrnet", "bridge=ctrstor")
expect("check fails a container card on the storage VNet", "own card is on the storage VNet" in check()[1])
with tempfile.TemporaryDirectory() as d:
    os.makedirs(f"{d}/n2/qemu-server")
    with open(f"{d}/n2/qemu-server/101.conf", "w") as f:
        f.write(f"args: {args}\n")
    ctr.NODE_CONFIGS = d
    expect("a folder and address in use elsewhere in the cluster are refused", len(ctr.storage_conflicts(s)) == 2)
    for spelling in ("/vol/", "//vol", "/./vol", "/other-name"):
        again = ctr.storage_config(options(nfs=f"10.30.0.1:{spelling}", storage_ip="10.30.0.21/24"))
        expect(f"the same folder is refused with the export written {spelling}", ctr.storage_conflicts(again))
    expect("a different folder and address are fine",
           not ctr.storage_conflicts({**s, "folder": "x", "address": "10.30.0.21/24"}))

# a custom storage VNet is recognised as such
data = {**api(), "/cluster/sdn/vnets": api()["/cluster/sdn/vnets"] + [{"vnet": "stor2", "zone": "z", "tag": 31}],
        "/cluster/sdn/vnets/stor2/subnets": []}
conf = (f"args: {args}\nnet0: virtio=BC:24:11:00:00:01,bridge=stor2,firewall=1\n"
        f"net1: virtio={s['mac']},bridge=stor2,firewall=1\n")
expect("check fails a container card on a custom storage VNet", "own card is on the storage VNet" in check()[1])

# check needs none of the image tools
ran = []
ctr.shutil.which = lambda tool: None
real_check, ctr.check = ctr.check, lambda o: ran.append(o) or sys.exit(0)
ctr.os.geteuid, ctr.sys.argv = lambda: 0, ["pve-ctr", "check"]
with contextlib.suppress(SystemExit):
    ctr.main()
ctr.check, ctr.sys.argv = real_check, sys.argv[:1]
expect("check runs without skopeo, umoci and mke2fs", ran)

# each lookup goes to the API once
asked = []
ctr.subprocess.run = lambda cmd, **kw: asked.append(cmd) or argparse.Namespace(returncode=0, stdout="[1]", stderr="")
first, second = real_pvesh_json("/x"), real_pvesh_json("/x")
real_pvesh_json("/x", pending=1)
expect("a repeated lookup is answered from the first", first == second == [1] and len(asked) == 2)

# create, with the node's commands stubbed out
data = api()
calls, written = [], []
with tempfile.TemporaryDirectory() as d:
    ctr.KERNEL = ctr.INITRD = __file__
    ctr.NODE_CONFIGS = ctr.WORK_DIR = d
    ctr.subprocess.run = lambda *a, **kw: argparse.Namespace(returncode=1)
    ctr.pull = lambda ref, vmid: tempfile.mkstemp(dir=d)[1]
    ctr.build = lambda archive, work, o: {"digest": "sha256:x", "data": False,
                                          "config": {"volumes": o.volume, "storage": ctr.storage_config(o)}}
    ctr.run = lambda *c, **kw: calls.append(c)
    ctr.write_firewall = lambda *a: written.append(a)
    real_choose = ctr.choose_node
    ctr.choose_node = lambda o, need: ctr.socket.gethostname()
    ctr.output = lambda *c: "net0: virtio=BC:24:11:00:00:01,bridge=ctrnet,firewall=1\n"
    o = options(image="nginx", group=[], expose=[], sources=[], vnet="ctrnet", storage_vnet="ctrstor", ip="dhcp", cores=1, memory=512,
                storage="s", start=False)
    del subvols["100-db"]  # create must make it
    with contextlib.redirect_stdout(io.StringIO()):
        ctr.create(o)
ctr.choose_node = real_choose
cmd = list(calls[0])
net1 = cmd[cmd.index("--net1") + 1]
blob = ctr.storage_of(cmd[cmd.index("--args") + 1])
expect("create: net1 on ctrstor with the MAC ctr-init is told about",
       net1 == f"virtio={blob['mac']},bridge=ctrstor,firewall=1")
expect("create: no data disk, no deletion protection", "--virtio1" not in cmd and "--protection" not in cmd)
expect("create: the CPU is host unless asked otherwise", cmd[cmd.index("--cpu") + 1] == "host")
expect("create: firewall written with the storage group", written == [(100, [], True, [])])
expect("create: the host made the folder (32 GiB) and the guest is told its real path",
       subvols["100-db"] == 32 * 2**30 and blob["subpath"] == "100-db/3f2a9c1e-0000-4b7d-9a11-5d1c2e3f4a5b")
st = ctr.storage_config(options(name="q1"))
sub, created = ctr.provision_folder(st, None)
expect("a new folder is a subvolume of 32 GiB by default", created and subvols["100-q1"] == 32 * 2**30)
expect("its real path is the subvolume's, in the config blob",
       sub == "100-q1/3f2a9c1e-0000-4b7d-9a11-5d1c2e3f4a5b"
       and ctr.storage_config(options(name="q1", storage_subpath=sub))["subpath"] == sub)
expect("without a subpath the entry has none (as before)", "subpath" not in ctr.storage_config(options()))
sub2, created2 = ctr.provision_folder(st, 64)
expect("an existing folder is reused and keeps its limit", not created2 and subvols["100-q1"] == 32 * 2**30)
ctr.provision_folder(ctr.storage_config(options(name="q2")), 5)
expect("--quota sets another size", subvols["100-q2"] == 5 * 2**30)
subvols["100-open"] = 0
try:
    ctr.provision_folder(ctr.storage_config(options(name="open")), None)
    expect("an existing folder without a limit is refused", False)
except SystemExit:
    expect("an existing folder without a limit is refused", True)
for bad in (dict(quota=0), dict(quota=-3), dict(nfs=None, storage_ip=None, quota=5)):
    expect(f"bad --quota refused: {bad}", dies(**bad))

# check: the limit must exist
def check_with(storage_entry):
    global conf
    ctr.output = lambda *c: conf
    conf = (f"args: {ctr.vm_args({'storage': storage_entry}, 'x')}\n"
            f"net0: virtio=BC:24:11:00:00:01,bridge=ctrnet,firewall=1\n"
            f"net1: virtio={s['mac']},bridge=ctrstor,firewall=1\n")
    return check()


subvols["100-db"] = 32 * 2**30
expect("check passes with a size limit", check_with({**s, "subpath": "100-db/u"})[0] == 0)
expect("check fails a folder that is not a subvolume", "no size limit" in check_with({k: v for k, v in s.items() if k != "subpath"})[1])
subvols["100-db"] = 0
expect("check fails a subvolume without a limit", "no size limit" in check_with({**s, "subpath": "100-db/u"})[1])
subvols["100-db"] = 32 * 2**30


# --- quota alerts: edge triggered, with a reminder, a recovery notice and a mute file
GiB = 2**30
with tempfile.TemporaryDirectory() as d:
    os.makedirs(f"{d}/nodes/n1/qemu-server")
    with open(f"{d}/nodes/n1/qemu-server/100.conf", "w") as f:
        f.write(f"name: db\nargs: {ctr.vm_args({'storage': {**s, 'subpath': '100-db/u'}}, 'x')}\n")
    with open(f"{d}/nodes/n1/qemu-server/101.conf", "w") as f:
        f.write("name: plain\nargs: -foo\n")  # a VM without a folder is ignored
    ctr.NODE_CONFIGS, ctr.QUOTA_STATE, ctr.QUOTA_MUTE = f"{d}/nodes", f"{d}/state", f"{d}/mute"
    ctr.socket.gethostname = lambda: "n1"
    sent = []
    send = lambda sev, title, body: sent.append((sev, title, body))
    subvols["100-db"] = 32 * GiB

    def at(t, used_gib):
        used_bytes["100-db"] = int(used_gib * GiB)
        before = len(sent)
        lines = ctr.quota_pass(t, 90, send)
        return lines, sent[before:]

    lines, new = at(1000, 20)
    expect("a folder at 62% says nothing and a VM without a folder is ignored", not new and len(lines) == 1 and "62%" in lines[0])
    lines, new = at(1060, 29)
    expect("crossing 90% sends one error", [n[0] for n in new] == ["error"] and "91%" in new[0][1])
    expect("the error says how to raise the limit", "ceph fs subvolume resize ctrfs 100-db 68719476736" in new[0][2]
           and "\\n" not in new[0][2])
    lines, new = at(1120, 30)
    expect("staying above sends nothing", not new)
    lines, new = at(1060 + 30 * 60, 31)
    expect("a reminder (warning) after 30 minutes", [n[0] for n in new] == ["warning"])
    lines, new = at(1060 + 31 * 60, 31)
    expect("the reminder is not repeated at once", not new)
    lines, new = at(1060 + 40 * 60, 28)
    expect("between 85% and 90% it stays quiet and armed", not new)
    lines, new = at(1060 + 50 * 60, 25)
    expect("back under 85% sends one info", [n[0] for n in new] == ["info"])
    lines, new = at(1060 + 51 * 60, 25)
    expect("and nothing more", not new)
    open(ctr.QUOTA_MUTE, "w").close()
    lines, new = at(1060 + 60 * 60, 31)
    expect("the mute file silences it", not new and "muted" in lines[0])
    os.unlink(ctr.QUOTA_MUTE)
    lines, new = at(1060 + 61 * 60, 31)
    expect("after the mute is removed it alerts again", [n[0] for n in new] == ["error"])
    subvols["100-db"] = 0
    lines, new = at(1060 + 62 * 60, 31)
    expect("a folder without a limit gives no reading and no alert", not new and "no reading" in lines[0])
    # the notification itself: Proxmox's way first, mail if that fails
    ctr.TEMPLATE_DIR = f"{d}/tpl"
    ran = []
    ctr.subprocess.run = lambda cmd, **kw: ran.append(cmd) or argparse.Namespace(returncode=0, stdout="", stderr="")
    how = ctr.notify("error", "t", "b")
    expect("notify uses PVE::Notify and writes the templates",
           "PVE::Notify" in how and ran[0][:2] == ["perl", "-MPVE::Notify"] and ran[0][4] == "error"
           and os.path.exists(f"{d}/tpl/ctr-quota-body.txt.hbs"))
    ctr.subprocess.run = lambda cmd, **kw: ran.append(cmd) or argparse.Namespace(returncode=1 if cmd[0] == "perl" else 0, stdout="", stderr="no")
    expect("notify falls back to mail", "sendmail fallback" in ctr.notify("error", "t", "b") and ran[-1] == ["/usr/sbin/sendmail", "root"])


# --- pve-ctr ls
with tempfile.TemporaryDirectory() as d:
    q = ctr.urllib.parse.quote
    note = "#" + q("pve-ctr image: docker.io/library/nginx:alpine") + "\n#" + q("pve-ctr digest: sha256:abc") + "\n"
    web = (note + "name: web\ncores: 2\nmemory: 2048\ncpu: host\nargs: "
           + ctr.vm_args({"hostname": "web"}, "console=ttyS0 ip=192.0.2.50::192.0.2.1:255.255.255.0:web:eth0:off:192.0.2.1 panic=-1"))
    db = "name: db\nmemory: 1024\nargs: " + ctr.vm_args({"hostname": "db", "storage": {"folder": "7-db", "subpath": "7-db/u"}}, "console=ttyS0 ip=dhcp")
    vms = {7: ("n2", db), 5: ("n1", web), 9: ("n1", "name: plain\nargs: -foo\n")}
    with open(f"{d}/5.fw", "w") as f:
        f.write("[OPTIONS]\nenable: 1\n\n[RULES]\nGROUP ctr-nfs -i net1\nGROUP ctr-default\nGROUP svc-postgres\n"
                "IN ACCEPT -source +ctr-clients -p tcp -dport 80 -log nolog " + ctr.EXPOSE_MARK + "\n"
                "IN ACCEPT -source +ctr-clients -p udp -dport 53 -log nolog " + ctr.EXPOSE_MARK + "\n"
                "IN ACCEPT -source +ctr-clients -p tcp -dport 80 -log nolog " + ctr.EXPOSE_MARK + "\n"
                "IN ACCEPT -p tcp -dport 22 -log nolog\n")
    rows = ctr.container_rows(vms, {5: "running", 7: "stopped"}, firewall_dir=d)
    expect("ls: only containers pve-ctr made, in VMID order", [r["vmid"] for r in rows] == [5, 7])
    web_row, db_row = rows
    expect("ls: image, node, status, cores and memory come from the VM", web_row["image"] == "docker.io/library/nginx:alpine"
           and (web_row["node"], web_row["status"], web_row["cores"], web_row["memory_mib"]) == ("n1", "running", "2", 2048))
    expect("ls: a fixed address is shown, DHCP otherwise", web_row["address"] == "192.0.2.50" and db_row["address"] == "dhcp")
    expect("ls: exposed ports (udp marked, no duplicates, no hand-written rules) and extra security groups come from the firewall file",
           web_row["ports"] == ["80", "53/udp"] and web_row["groups"] == ["svc-postgres"] and db_row["ports"] == [] and db_row["groups"] == [])
    expect("ls: a container with a folder names it", db_row["folder"] == "7-db" and web_row["folder"] is None)
    real_vms, real_json = ctr.cluster_vms, ctr.pvesh_json
    ctr.cluster_vms = lambda: vms
    ctr.pvesh_json = lambda *a, **k: [{"vmid": 5, "status": "running"}, {"vmid": 7, "status": "stopped"}]
    def run_ls(**kw):
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out):
                ctr.ls_cmd(argparse.Namespace(**{"node": None, "json": False, **kw}))
        except SystemExit:
            pass
        return out.getvalue()
    table = run_ls().splitlines()
    expect("ls: a table with a header and one line per container", table[0].split()[:4] == ["VMID", "NAME", "NODE", "STATUS"] and len(table) == 3
           and table[1].split()[:4] == ["5", "web", "n1", "running"] and table[2].split()[:4] == ["7", "db", "n2", "stopped"])
    expect("ls --node shows only that node", len(run_ls(node="n2").splitlines()) == 2 and "web" not in run_ls(node="n2"))
    expect("ls --node with nothing there says so", "no containers on n9" in run_ls(node="n9"))
    expect("ls --json is JSON", [r["vmid"] for r in json.loads(run_ls(json=True))] == [5, 7])
    ctr.cluster_vms, ctr.pvesh_json = real_vms, real_json

# --- pve-ctr logs
def log_opts(**kw):
    o = dict(vmid=122, follow=False, lines=None, since=None, until=None, node=None, plain=False); o.update(kw)
    return argparse.Namespace(**o)

here_cmd = ctr.logs_command(log_opts(), "n1", "n1")
expect("logs: the default is the last 100 lines of this container from the journal, as JSON",
       here_cmd[:4] == ["journalctl", "-t", "pve-ctr", "CTR_VMID=122"] and "json" in here_cmd and here_cmd[-2:] == ["-n", "100"])
since_cmd, since_n_cmd = ctr.logs_command(log_opts(since="1 hour ago"), "n1", "n1"), ctr.logs_command(log_opts(since="x", lines=5), "n1", "n1")
expect("logs: --since shows everything since then unless -n says otherwise",
       "-n" not in since_cmd and "1 hour ago" in since_cmd and since_n_cmd[since_n_cmd.index("-n") + 1] == "5")
expect("logs: --until reaches journalctl; following asks for new lines only",
       "--until" in ctr.logs_command(log_opts(until="now"), "n1", "n1") and ctr.logs_command(log_opts(), "n1", "n1", follow=True)[-3:] == ["-n", "0", "-f"])
remote_cmd = ctr.logs_command(log_opts(since="yesterday; rm -rf /"), "n2", "n1")
expect("logs: another node's journal is read over ssh, with the arguments quoted",
       remote_cmd[:3] == ["ssh", "-o", "BatchMode=yes"] and "n2" in remote_cmd and "'yesterday; rm -rf /'" in remote_cmd[-1])

# the merged history of a container that moved: lines on two nodes, one list in time order
def journal(*lines):
    return "\n".join(ctr.json.dumps({"__REALTIME_TIMESTAMP": str(t), "MESSAGE": m}) for t, m in lines) + "\n"

class Proc:
    def __init__(self, out="", err="", rc=0, hang=False):
        self.out, self.err, self.returncode, self.hang, self.stdout = out, err, rc, hang, None
    def communicate(self, timeout=None):
        if self.hang:
            raise ctr.subprocess.TimeoutExpired("x", timeout)
        return self.out, self.err
    def kill(self): pass

answers = {"n1": Proc(journal((3_000_000, "third"), (1_000_000, "first"))), "n2": Proc(journal((2_000_000, "second"), (4_000_000, [102, 111, 117, 114, 116, 104])))}
asked = []
def popen(cmd, **kw):
    node = "n1" if cmd[0] == "journalctl" else cmd[cmd.index("n2")] if "n2" in cmd else cmd[cmd.index("n3")]
    asked.append(node)
    return answers[node]
entries = ctr.read_logs(log_opts(), ["n1", "n2"], "n1", popen=popen)
expect("logs: lines from every node are merged into one history in time order, odd bytes decoded",
       [(e[1], e[2]) for e in entries] == [("n1", "first"), ("n2", "second"), ("n1", "third"), ("n2", "fourth")] and sorted(asked) == ["n1", "n2"])
expect("logs: -n keeps the last N of the merged history", [e[2] for e in ctr.read_logs(log_opts(lines=2), ["n1", "n2"], "n1", popen=popen)] == ["third", "fourth"])
answers["n3"] = Proc(err="ssh: connect to host n3 port 22: No route to host", rc=255)
err = io.StringIO()
with contextlib.redirect_stderr(err):
    entries = ctr.read_logs(log_opts(), ["n1", "n2", "n3"], "n1", popen=popen)
expect("logs: a node that cannot be reached is reported and skipped; the others still answer",
       len(entries) == 4 and "warning: n3: could not read its journal (ssh: connect to host n3 port 22: No route to host); skipped" in err.getvalue())
answers["n3"] = Proc(hang=True)
with contextlib.redirect_stderr(err):
    expect("logs: a node that does not answer is skipped after a while", len(ctr.read_logs(log_opts(), ["n1", "n3"], "n1", popen=popen)) == 2)
stamp = ctr.log_line((1_000_000, "n1", "hi"), True, False)
expect("logs: a line is time, node, text; the node is left out for one node; --plain is the text alone",
       stamp.endswith(" n1 hi") and ctr.log_line((1_000_000, "n1", "hi"), False, False).endswith(":01+00:00 hi") is not None
       and ctr.log_line((1_000_000, "n1", "hi"), True, True) == "hi" and ctr.log_entry("not json", "n1") is None)

real_cluster_vms, real_hostname = ctr.cluster_vms, ctr.socket.gethostname
ctr.cluster_vms = lambda: {122: ("n1", "name: pg\nargs: " + ctr.vm_args({"image": "x"}, "x")), 7: ("n1", "name: other\nargs: -foo")}
real_run, real_read, real_glob, real_nodes = ctr.subprocess.run, ctr.read_logs, ctr.glob.glob, ctr.NODE_CONFIGS
with tempfile.TemporaryDirectory() as nd:
    for n in ("n1", "n2"):
        os.makedirs(f"{nd}/{n}")
    ctr.NODE_CONFIGS = nd
    ctr.socket.gethostname = lambda: "n1"
    ran_logs, asked_nodes = [], []
    ctr.subprocess.run = lambda cmd, **kw: ran_logs.append(cmd) or argparse.Namespace(returncode=ctr_active[0])
    ctr_active = [0]
    ctr.read_logs = lambda opts, nodes, here, popen=None: asked_nodes.append(list(nodes)) or [(1_000_000, "n2", "from n2")]
    def logs_try(**kw):
        ran_logs.clear(); asked_nodes.clear()
        out, err = io.StringIO(), io.StringIO()
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                ctr.logs_cmd(log_opts(**kw))
        except SystemExit as e:
            return str(e.code), out.getvalue(), err.getvalue()
        return "ran", out.getvalue(), err.getvalue()
    code, _, _ = logs_try(vmid=7); expect("logs: refuses a VM pve-ctr did not make", "not made by pve-ctr" in code and not asked_nodes)
    code, _, _ = logs_try(vmid=999); expect("logs: refuses an unknown VM", "no VM 999" in code and not asked_nodes)
    code, _, _ = logs_try(node="-oProxyCommand=x"); expect("logs: --node cannot be an ssh option", "not a node name" in code and not asked_nodes)
    code, out, err = logs_try()
    expect("logs: by default every node in the cluster is asked, and the node column is shown", asked_nodes == [["n1", "n2"]] and out.strip().endswith("n2 from n2") and not err)
    code, out, err = logs_try(node="n2", plain=True)
    expect("logs: --node asks only that node", asked_nodes == [["n2"]] and out.strip() == "from n2")
    ctr_active[0] = 3
    code, out, err = logs_try()
    expect("logs: says so when the collector is not running on the container's node, and still shows what the journals have",
           "pve-ctr-logd is not running on n1" in err and "from n2" in out)
    ctr.subprocess.run, ctr.read_logs, ctr.NODE_CONFIGS = real_run, real_read, real_nodes
ctr.cluster_vms, ctr.socket.gethostname = real_cluster_vms, real_hostname

# --- pve-ctr destroy and folders
with tempfile.TemporaryDirectory() as d:
    os.makedirs(f"{d}/nodes/n1/qemu-server"); os.makedirs(f"{d}/nodes/n2/qemu-server")
    def vm(node, vmid, name, args):
        with open(f"{d}/nodes/{node}/qemu-server/{vmid}.conf", "w") as f:
            f.write(f"name: {name}\nargs: {args}\n")
    ours = lambda folder: ctr.vm_args({"storage": {**s, "folder": folder, "subpath": folder + "/u"}}, "x")
    vm("n1", 100, "db", ours("100-db")); vm("n1", 101, "plain", "-foo"); vm("n2", 102, "far", ours("102-far"))
    vm("n1", 103, "twin", ours("100-db"))
    vm("n1", 104, "nofolder", ctr.vm_args({"image": "x"}, "x"))  # made without --nfs: no storage entry at all
    ctr.NODE_CONFIGS, ctr.QUOTA_STATE = f"{d}/nodes", f"{d}/state"
    ctr.socket.gethostname = lambda: "n1"
    ctr.output = lambda *c: "status: running\n"
    ran = []
    runner = lambda *c, **kw: ran.append(c)
    subvols.clear(); subvols.update({"100-db": GiB, "102-far": GiB, "55-gone": GiB}); used_bytes.clear()
    def go(vmid, **kw):
        ran.clear()
        o = dict(vmid=vmid, keep_folder=False, yes=True); o.update(kw)
        try:
            with contextlib.redirect_stdout(io.StringIO()) as out:
                ctr.destroy_cmd(argparse.Namespace(**o), ask=kw.pop("typed", lambda _: ""), runner=runner, interactive=False)
        except SystemExit as e:
            return str(e.code), out.getvalue()
        return "exit", out.getvalue()
    code, _ = go(101); expect("destroy refuses a VM pve-ctr did not make", "not made by pve-ctr" in code and not ran)
    code, out = go(104)
    expect("destroy removes a pve-ctr VM that has no folder, and says so",
           code == "0" and "It has no folder." in out and [c[:2] for c in ran] == [("qm", "shutdown"), ("qm", "destroy")]
           and set(subvols) == {"100-db", "102-far", "55-gone"})
    code, _ = go(999); expect("destroy refuses an unknown VM", "no VM 999" in code and not ran)
    code, _ = go(102); expect("destroy tells you to run it on the VM's node", "run this on n2" in code and not ran)
    code, out = go(100)
    expect("a folder shared with another VM is kept", "100-db" in subvols and "also used by VM 103" in out
           and any(c[:2] == ("qm", "destroy") for c in ran))
    os.unlink(f"{d}/nodes/n1/qemu-server/103.conf")
    code, out = go(100)
    expect("destroy stops a running VM, deletes it, then its folder",
           [c[:2] for c in ran] == [("qm", "shutdown"), ("qm", "destroy")] and "100-db" not in subvols and "removed folder" in out)
    vm("n1", 104, "keep", ours("104-keep")); subvols["104-keep"] = GiB
    code, out = go(104, keep_folder=True)
    expect("--keep-folder keeps the data", "104-keep" in subvols and "stays" in out)
    vm("n1", 105, "ask", ours("105-ask")); subvols["105-ask"] = GiB
    code, _ = go(105, yes=False); expect("without --yes and not at a terminal it stops", "pass --yes" in code and not ran)
    ctr.sys.stdin.isatty = lambda: True
    o = argparse.Namespace(vmid=105, keep_folder=False, yes=False); ran.clear()
    with contextlib.redirect_stdout(io.StringIO()):
        try: ctr.destroy_cmd(o, ask=lambda _: "999", runner=runner, interactive=True)
        except SystemExit as e: wrong = str(e.code)
    expect("a wrong confirmation changes nothing", "not confirmed" in wrong and not ran and "105-ask" in subvols)
    with contextlib.redirect_stdout(io.StringIO()):
        try: ctr.destroy_cmd(o, ask=lambda _: "105", runner=runner, interactive=True)
        except SystemExit: pass
    expect("typing the VM id confirms", "105-ask" not in subvols and any(c[:2] == ("qm", "destroy") for c in ran))
    with contextlib.redirect_stdout(io.StringIO()) as out:
        try: ctr.folders_cmd(argparse.Namespace())
        except SystemExit: pass
    text = out.getvalue()
    expect("folders names the VM and flags an orphan with the command to remove it",
           "102-far: " in text and "VM 102" in text and "55-gone" in text and "ORPHAN" in text
           and "ceph fs subvolume rm ctrfs 55-gone" in text)


# --- orphan watcher
with tempfile.TemporaryDirectory() as d:
    os.makedirs(f"{d}/nodes/n1/qemu-server")
    with open(f"{d}/nodes/n1/qemu-server/100.conf", "w") as f:
        f.write(f"name: db\nargs: {ctr.vm_args({'storage': {**s, 'folder': '100-db', 'subpath': '100-db/u'}}, 'x')}\n")
    ctr.NODE_CONFIGS = f"{d}/nodes"
    subvols.clear(); subvols.update({"100-db": GiB, "55-gone": GiB}); used_bytes.clear(); used_bytes["55-gone"] = 3 * GiB
    sent, state = [], f"{d}/orphans.json"
    send = lambda sev, title, body: sent.append((sev, title, body))
    H = 3600
    lines = ctr.orphan_pass(0, 24, send, state)
    expect("a folder with a VM is not an orphan; a new orphan is noted without a page", len(lines) == 1 and "55-gone" in lines[0] and not sent)
    ctr.orphan_pass(23 * H, 24, send, state)
    expect("still no page inside the grace period", not sent)
    ctr.orphan_pass(25 * H, 24, send, state)
    expect("one warning after the grace period, naming the folder, size and both ways out",
           [x[0] for x in sent] == ["warning"] and "55-gone" in sent[0][1] and "3.0 GiB" in sent[0][1]
           and "--folder 55-gone" in sent[0][2] and "subvolume rm ctrfs 55-gone" in sent[0][2] and "\\n" not in sent[0][2])
    ctr.orphan_pass(26 * H, 24, send, state)
    expect("not repeated the next hour", len(sent) == 1)
    ctr.orphan_pass(25 * H + 7 * 86400, 24, send, state)
    expect("reminded after 7 days", len(sent) == 2)
    subvols.pop("55-gone")
    expect("a removed orphan drops out of the state", ctr.orphan_pass(30 * 86400, 24, send, state) == [] and json.load(open(state)) == {})
    subvols["77-new"] = GiB
    ctr.orphan_pass(40 * 86400, 24, send, state); sent.clear()
    with open(f"{d}/nodes/n1/qemu-server/101.conf", "w") as f:
        f.write(f"name: new\nargs: {ctr.vm_args({'storage': {**s, 'folder': '77-new', 'subpath': '77-new/u'}}, 'x')}\n")
    ctr.orphan_pass(40 * 86400 + 30 * H, 24, send, state)
    expect("a folder that got its VM within the day never pages", not sent and json.load(open(state)) == {})


# --- settings: flag > environment > file > default, and each container remembers its own file system and group
cc = ctr.ctrconf
with tempfile.TemporaryDirectory() as d:
    conf = f"{d}/c.conf"
    open(conf, "w").write("CEPHFS=filefs  # comment\nDEFAULT_QUOTA_GIB=8\nFW_GROUP=\"filegrp\"\n")
    os.environ["PVE_CTR_CONF"] = conf
    v, src = cc.resolve()
    expect("the file beats the default", v["CEPHFS"] == "filefs" and src["CEPHFS"] == "file" and v["DEFAULT_QUOTA_GIB"] == 8
           and v["FW_GROUP"] == "filegrp" and src["SUBVOLUME_GROUP"] == "default")
    os.environ["PVE_CTR_CEPHFS"] = "envfs"
    v, src = cc.resolve()
    expect("the environment beats the file", v["CEPHFS"] == "envfs" and src["CEPHFS"] == "env")
    v, src = cc.resolve({"CEPHFS": "flagfs", "SUBVOLUME_GROUP": None})
    expect("a flag beats the environment, and a flag that was not given changes nothing",
           v["CEPHFS"] == "flagfs" and src["CEPHFS"] == "flag" and src["SUBVOLUME_GROUP"] == "default")
    expect("an integer flag is converted", cc.resolve({"DEFAULT_QUOTA_GIB": 64})[0]["DEFAULT_QUOTA_GIB"] == 64)
    del os.environ["PVE_CTR_CEPHFS"]
    open(conf, "w").write("CEPHF=typo\n")
    try:
        cc.resolve(); raised = ""
    except cc.ConfigError as e:
        raised = str(e)
    expect("a misspelled key in the file is an error, not silently ignored", "unknown setting 'CEPHF'" in raised)
    open(conf, "w").write("DEFAULT_QUOTA_GIB=lots\n")
    try:
        cc.resolve(); raised = ""
    except cc.ConfigError as e:
        raised = str(e)
    expect("a bad value names the setting and the file", "DEFAULT_QUOTA_GIB must be a int" in raised and conf in raised)
    os.environ["PVE_CTR_CONF"] = "/nonexistent"
    text = cc.describe(*cc.resolve({"CEPHFS": "x"}), "pve-ctr")
    expect("config lists every setting with its flag and variable",
           all(k in text for k, *_ in cc.SETTINGS) and "--cephfs" in text and "PVE_CTR_CEPHFS" in text and "flag" in text)
    expect("every setting pve-ctr has a flag for is a setting pve-ctr applies",
           {k for k, _, _, f, _ in cc.SETTINGS if f} == set(ctr.SETTING_KEYS))

# a container made on another file system is destroyed and watched there
with tempfile.TemporaryDirectory() as d:
    os.makedirs(f"{d}/nodes/n1/qemu-server")
    other = {**s, "folder": "300-x", "subpath": "300-x/u", "cephfs": "otherfs", "subvolume_group": "othergrp"}
    with open(f"{d}/nodes/n1/qemu-server/300.conf", "w") as f:
        f.write(f"name: x\nargs: {ctr.vm_args({'storage': other}, 'x')}\n")
    ctr.NODE_CONFIGS, ctr.QUOTA_STATE = f"{d}/nodes", f"{d}/state"
    ctr.socket.gethostname = lambda: "n1"
    ctr.output = lambda *c: "status: stopped\n"
    seen = []
    real_fake = ctr.ceph_fs
    def spy(*a, check=True):
        seen.append(a)
        return real_fake(*a, check=check) if a[2] == "otherfs" or a[1] == "ls" else real_fake(*a, check=check)
    ctr.ceph_fs = spy
    subvols.clear(); subvols["300-x"] = GiB
    ran = []
    with contextlib.redirect_stdout(io.StringIO()):
        try: ctr.destroy_cmd(argparse.Namespace(vmid=300, keep_folder=False, yes=True), runner=lambda *c, **k: ran.append(c))
        except SystemExit: pass
    rm = [a for a in seen if a[:2] == ("subvolume", "rm")]
    expect("destroy removes the folder on the container's own file system and group, not today's default",
           rm and rm[0][2] == "otherfs" and "othergrp" in rm[0] and ctr.CEPHFS == "ctrfs" and ctr.SUBVOLUME_GROUP == "ctr")
    # the quota alert's hint names that file system too
    subvols["300-x"] = 10 * GiB; used_bytes["300-x"] = int(9.5 * GiB)
    sent2 = []
    ctr.quota_pass(1000, 90, lambda sev, title, body: sent2.append(body))
    expect("the alert's resize command names the container's file system and group",
           sent2 and "resize otherfs 300-x" in sent2[0] and "--group_name othergrp" in sent2[0])
    # the folder list for today's settings does not count it
    expect("a VM on another file system does not make a same-named folder here look used", ctr.folder_owners(ctr.cluster_vms()) == {})
    ctr.ceph_fs = real_fake
    # new containers record the names they were made with
    ctr.CEPHFS, ctr.SUBVOLUME_GROUP = "newfs", "newgrp"
    o = options(nfs="10.30.0.1:/ctr", storage_ip="10.30.0.5/24", name="n", storage_subpath="n/u", folder=None)
    entry = ctr.storage_config(o)
    expect("a new container records its file system and group", entry["cephfs"] == "newfs" and entry["subvolume_group"] == "newgrp")
    ctr.CEPHFS, ctr.SUBVOLUME_GROUP = "ctrfs", "ctr"


# --- the shipped config file mentions every setting and its flag, so it cannot drift from the code
shipped = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "package", "etc", "pve-ctr.conf")).read()
expect("the shipped config file lists every setting",
       all(f"#{k}=" in shipped for k, *_ in cc.SETTINGS) and all(f in shipped for _, _, _, f, _ in cc.SETTINGS if f))
os.environ["PVE_CTR_CONF"] = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "package", "etc", "pve-ctr.conf")
expect("the shipped file as it is changes nothing (every line is a comment)", all(x == "default" for x in cc.resolve()[1].values()))
os.environ["PVE_CTR_CONF"] = "/nonexistent"


# --- vlan-guard: a guest NIC that can use more than one VLAN
real_run = ctr.subprocess.run
fake_json = json.dumps([
    {"ifname": "tap100i0", "vlans": [{"vlan": 1, "flags": ["PVID", "Egress Untagged"]}]},
    {"ifname": "tap101i0", "vlans": [{"vlan": 1, "flags": ["PVID", "Egress Untagged"]}, {"vlan": 2, "vlanEnd": 4094}]},
    {"ifname": "fwpr101p0", "vlans": [{"vlan": 1}, {"vlan": 2}]},
    {"ifname": "tap102i1", "vlans": [{"vlan": 1}]},
    {"ifname": "vmbr0", "vlans": [{"vlan": 1}, {"vlan": 2, "vlanEnd": 4094}]},
    {"ifname": "enp1s0", "vlans": [{"vlan": 1}, {"vlan": 3}]},
    {"ifname": "fwln101i0", "vlans": [{"vlan": 1}, {"vlan": 5}]},
])
ctr.subprocess.run = lambda cmd, **kw: argparse.Namespace(returncode=0, stdout=fake_json, stderr="")
gp = ctr.guest_ports()
ctr.subprocess.run = real_run
expect("guest_ports counts a range as every VLAN in it and ignores the uplink, the bridge itself and fwln",
       gp == {"tap100i0": 1, "tap101i0": 4094, "fwpr101p0": 2, "tap102i1": 1})
with tempfile.TemporaryDirectory() as d:
    ctr.VLAN_STATE, ctr.VLAN_MUTE, ctr.VLAN_GUARD_ALLOW = f"{d}/state", f"{d}/mute", ""
    ctr.socket.gethostname = lambda: "n1"
    got = []
    send = lambda sev, title, body: got.append((sev, title, body))
    nm = lambda v: {"101": "tahoe"}.get(v, "?")
    H = 3600
    lines = ctr.vlan_pass(0, {"tap100i0": 1, "tap102i1": 1}, send, nm)
    expect("single-VLAN ports say nothing", not lines and not got)
    lines = ctr.vlan_pass(10, gp, send, nm)
    expect("one error for a NIC even when its tap and firewall port both show it",
           [g[0] for g in got] == ["error"] and len(lines) == 1 and "VM 101 net0" in lines[0] and "4094 VLANs" in lines[0])
    expect("the alert names the VM and the fix",
           "tahoe" in got[0][1] and "qm set 101 --net0" in got[0][2] and "bridge vlan del dev tap101i0 vid 2-4094" in got[0][2]
           and "VLAN_GUARD_ALLOW" in got[0][2] and "\\n" not in got[0][2])
    ctr.vlan_pass(20, gp, send, nm)
    expect("it stays quiet while it lasts", len(got) == 1)
    ctr.vlan_pass(10 + 6 * H, gp, send, nm)
    expect("a reminder (warning) after six hours", [g[0] for g in got] == ["error", "warning"])
    ctr.vlan_pass(10 + 6 * H + 60, gp, send, nm)
    expect("not repeated at once", len(got) == 2)
    ctr.vlan_pass(10 + 7 * H, {"tap101i0": 1}, send, nm)
    expect("one info when the NIC is back to one VLAN, and nothing after", [g[0] for g in got] == ["error", "warning", "info"]
           and ctr.vlan_pass(10 + 8 * H, {"tap101i0": 1}, send, nm) == [] and len(got) == 3)
    ctr.VLAN_GUARD_ALLOW = "101, 150"
    got.clear()
    ctr.vlan_pass(100 * H, gp, send, nm)
    expect("a VM in VLAN_GUARD_ALLOW may carry several VLANs", not got)
    ctr.VLAN_GUARD_ALLOW = ""
    open(ctr.VLAN_MUTE, "w").close()
    lines = ctr.vlan_pass(101 * H, gp, send, nm)
    expect("the mute file silences it", not got and "(muted)" in lines[0])
    os.unlink(ctr.VLAN_MUTE)
    ctr.vlan_pass(102 * H, gp, send, nm)
    expect("and it pages again once the mute is removed", [g[0] for g in got] == ["error"])
    ctr.vlan_pass(103 * H, {"veth200i0": 3, "tap101i0": 1}, send, nm)
    expect("a container's veth port counts too", any("VM 200 net0" in g[1] or "VM 200" in g[1] for g in got))

# vlan-guard looks at every NIC of a guest, not just net0
with tempfile.TemporaryDirectory() as d:
    ctr.VLAN_STATE, ctr.VLAN_MUTE, ctr.VLAN_GUARD_ALLOW = f"{d}/state", f"{d}/mute", ""
    got = []
    lines = ctr.vlan_pass(0, {"tap102i0": 1, "tap102i1": 4094, "tap300i12": 4094, "fwpr300p12": 4094},
                          lambda sev, title, body: got.append(title), lambda v: "x")
    expect("vlan-guard catches a trunk on net1 and on net12, one page each, net0 untouched",
           len(got) == 2 and any("VM 102" in t and "net1" in t for t in got) and any("VM 300" in t and "net12" in t for t in got)
           and not any("net0" in t for t in got))


# create: the cluster's NFS server and a free storage address are automatic
with tempfile.TemporaryDirectory() as d:
    ctr.NODE_CONFIGS = d
    os.makedirs(f"{d}/n1/qemu-server")
    for vmid, address in ((300, "10.4.0.10/24"), (301, "10.4.0.11/24"), (302, "10.4.0.13/24")):
        blob = ctr.vm_args({"storage": {"address": address, "server": "10.4.0.3", "folder": f"f{vmid}"}}, "x")
        open(f"{d}/n1/qemu-server/{vmid}.conf", "w").write(f"args: {blob}\n")
    open(f"{d}/n1/qemu-server/303.conf", "w").write("name: no-storage\n")
    auto = lambda **kw: (lambda o: (ctr.autofill_storage(o), o)[1])(options(**{**dict(nfs=None, storage_ip=None, volume=["/data"]), **kw}))
    with contextlib.redirect_stdout(io.StringIO()):
        o = auto()
        expect("--volume alone: the cluster's server and export from the settings", o.nfs == "10.4.0.3:/ctr")
        expect("the first free storage address from .10 up, skipping those in use", o.storage_ip == "10.4.0.12/24")
        expect("an address given is kept (server still automatic)", auto(storage_ip="10.4.0.77/24").storage_ip == "10.4.0.77/24"
               and auto(storage_ip="10.4.0.77/24").nfs == "10.4.0.3:/ctr")
        expect("--nfs given: nothing is changed", auto(nfs="10.9.9.9:/x").storage_ip is None and auto(nfs="10.9.9.9:/x").nfs == "10.9.9.9:/x")
        expect("a data disk asked for: no NFS", auto(data_disk=True).nfs is None)
        expect("no volume: nothing to store", options(nfs=None, storage_ip=None, volume=[]).nfs is None
               and (ctr.autofill_storage(options(nfs=None, storage_ip=None, volume=[])) is None))
        saved = ctr.STORAGE_ADDRESS, ctr.STORAGE_NET, ctr.SUBVOLUME_GROUP
        ctr.STORAGE_ADDRESS, ctr.STORAGE_NET, ctr.SUBVOLUME_GROUP = "10.9.0.1/24", "10.9.0.0/24", "grp"
        o = auto()
        expect("it follows the settings", o.nfs == "10.9.0.1:/grp" and o.storage_ip == "10.9.0.10/24")
        ctr.STORAGE_NET = "10.9.0.0/28"  # hosts .1-.14: nothing from .10 up except .10-.14, take them all
        for i in range(10, 15):
            open(f"{d}/n1/qemu-server/4{i}.conf", "w").write(
                f"args: {ctr.vm_args({'storage': {'address': f'10.9.0.{i}/28', 'server': '10.9.0.1', 'folder': f'g{i}'}}, 'x')}\n")
        try:
            auto(); full = False
        except SystemExit:
            full = True
        expect("a full storage network is refused", full)
        ctr.STORAGE_ADDRESS, ctr.STORAGE_NET, ctr.SUBVOLUME_GROUP = "not-an-address", saved[1], saved[2]
        try:
            auto(); bad = False
        except SystemExit:
            bad = True
        expect("a bad STORAGE_ADDRESS stops with a message", bad)
        ctr.STORAGE_ADDRESS, ctr.STORAGE_NET, ctr.SUBVOLUME_GROUP = saved


# update and rollback, against a small simulated `qm`
import urllib.parse as _up
vm = {}
qm_log = []
disk_n = [10]


def qm_render():
    lines = [f"args: {vm['args']}", "description: " + _up.quote(vm["description"], safe=""), f"virtio0: {vm['virtio0']},ro=1,size=400M",
             "name: pg", "tags: ctr"]
    if vm.get("lock"):
        lines.append(f"lock: {vm['lock']}")
    if vm.get("cpu"):
        lines.append(f"cpu: {vm['cpu']}")
    lines += [f"{k}: {v}" for k, v in sorted(vm["unused"].items())]
    return "\n".join(lines) + "\n"


quiet_sets = []


def qm_run(*cmd, **kw):
    qm_log.append(cmd)
    if cmd[:2] == ("qm", "set") and ("--args" in cmd or "--description" in cmd):
        quiet_sets.append(kw.get("stdout") == ctr.subprocess.DEVNULL)
    if cmd[0] == "qm" and cmd[1] == "set":
        it = iter(cmd[3:])
        for flag in it:
            val = next(it)
            if flag == "--virtio0":
                new = val.split(",")[0]
                if "import-from" in val:
                    disk_n[0] += 1
                    new = f"{new.split(':')[0]}:vm-9-disk-{disk_n[0]}"
                else:
                    vm["unused"] = {k: v for k, v in vm["unused"].items() if v != new}
                free = next(f"unused{i}" for i in range(9) if f"unused{i}" not in vm["unused"])
                vm["unused"][free] = vm["virtio0"]
                vm["virtio0"] = new
            elif flag == "--args":
                vm["args"] = val
            elif flag == "--description":
                vm["description"] = val
            elif flag == "--delete":
                vm["unused"].pop(val, None)
    elif cmd[:2] == ("qm", "shutdown"):
        vm["running"] = False
    elif cmd[:2] == ("qm", "start"):
        vm["running"] = True
    return argparse.Namespace(returncode=0, stdout="", stderr="")


def qm_output(*cmd):
    if cmd[:2] == ("qm", "config"):
        return qm_render()
    if cmd[:2] == ("qm", "status"):
        return "status: running\n" if vm["running"] else "status: stopped\n"
    raise AssertionError(cmd)


def new_vm(running=True, **config):
    base = {"args": ["postgres"], "env": ["PATH=/bin", "PG_VERSION=1", "POSTGRES_PASSWORD=secret"], "volumes": ["/var/lib/postgresql"],
            "hostname": "pg", "stop_timeout": 30, "overrides": {"env": ["POSTGRES_PASSWORD=secret"], "cmd": []},
            "storage": {"mac": "BC:24:11:00:00:09", "address": "10.4.0.9/24", "server": "10.4.0.3", "folder": "9-pg", "subpath": "9-pg/u"}}
    base.update(config)
    vm.clear()
    vm.update(running=running, virtio0="slow:vm-9-disk-0", unused={}, args=ctr.vm_args(base, "console=ttyS0 ip=dhcp panic=-1 quiet"),
              description="pve-ctr image: docker.io/library/postgres:19-alpine\npve-ctr digest: sha256:aaa")
    qm_log.clear()


def fake_build(digest, env_extra=()):
    def build(archive, work, o):
        open(f"{work}/root.img", "w").close()
        cfg = {"args": ["postgres"], "env": ["PATH=/bin", f"PG_VERSION={digest[-1]}"] + list(env_extra) + list(o.env), "volumes": o.volume,
               "hostname": o.name, "stop_timeout": o.stop_timeout, "overrides": {"env": list(o.env), "cmd": list(o.cmd or [])}}
        return {"digest": digest, "config": cfg, "data": False}
    return build


def update(vmid=9, image=None, env=(), force=False, cmd=(), ip=None, expose=(), sources=(), restart=None, restart_delay=None, exec_=None):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        try:
            ctr.update_cmd(argparse.Namespace(vmid=vmid, image=image, env=list(env), force=force, cmd=list(cmd), ip=ip,
                                     expose=list(expose), sources=list(sources), restart=restart, restart_delay=restart_delay,
                                     set_EXEC=exec_))
        except SystemExit as e:
            return f"exit: {e}"
    return out.getvalue()


with tempfile.TemporaryDirectory() as d:
    ctr.WORK_DIR = d
    ctr.run, ctr.output, ctr.time.sleep = qm_run, qm_output, lambda s: None
    ctr.shutil.which = lambda t: "/usr/bin/" + t
    ctr.pull = lambda ref, vmid: tempfile.mkstemp(dir=d)[1]
    st = ctr.ctr_state(9) if False else None
    new_vm()
    st = ctr.ctr_state(9)
    expect("ctr_state reads the container config, the notes and the root disk",
           st["config"]["hostname"] == "pg" and st["notes"]["pve-ctr digest"] == "sha256:aaa" and st["disk"] == "slow:vm-9-disk-0")
    vm["args"] = "-kernel x"
    try:
        ctr.ctr_state(9); plain = False
    except SystemExit:
        plain = True
    expect("a VM that is not a container is refused", plain)

    new_vm()
    ctr.build = fake_build("sha256:bbb")
    out = update()
    cmds = [c for c in qm_log if c[1] in ("set", "shutdown", "start")]
    expect("update: stops, swaps the root disk, writes args and notes, starts again",
           [c[1] for c in cmds] == ["shutdown", "set", "set", "start"] and vm["virtio0"].startswith("slow:vm-9-disk-11")
           and vm["running"] and "sha256:aaa" in out and "sha256:bbb" in out)
    after = ctr.ctr_state(9)
    expect("update: the new digest is recorded, the old one and its disk are kept for rollback",
           after["notes"]["pve-ctr digest"] == "sha256:bbb" and after["notes"]["pve-ctr previous digest"] == "sha256:aaa"
           and after["notes"]["pve-ctr previous volume"] == "slow:vm-9-disk-0" and list(after["unused"].values()) == ["slow:vm-9-disk-0"])
    expect("update: the storage card and folder are the VM's own, the image's env is new, the by-hand env is kept",
           after["config"]["storage"]["folder"] == "9-pg" and "PG_VERSION=b" in after["config"]["env"]
           and "POSTGRES_PASSWORD=secret" in after["config"]["env"] and after["config"]["overrides"]["env"] == ["POSTGRES_PASSWORD=secret"])
    expect("update: the kernel command line is the one the VM had", "ip=dhcp panic=-1 quiet" in vm["args"])

    qm_log.clear()
    out = update()
    expect("update with the same digest does nothing", "nothing to do" in out and not [c for c in qm_log if c[1] in ("set", "shutdown")])

    # roll back, then forward again
    qm_log.clear()
    with contextlib.redirect_stdout(io.StringIO()):
        try: ctr.rollback_cmd(argparse.Namespace(vmid=9))
        except SystemExit: pass
    back = ctr.ctr_state(9)
    expect("rollback: the earlier root disk, args and digest are back, and the VM runs",
           back["disk"] == "slow:vm-9-disk-0" and back["notes"]["pve-ctr digest"] == "sha256:aaa" and vm["running"]
           and "PG_VERSION=1" in ctr.base64.b64decode(ctr.re.search(r"string=([A-Za-z0-9+/=]+)", vm["args"])[1]).decode())
    expect("rollback: the newer disk is kept, so going forward is one more rollback",
           back["notes"]["pve-ctr previous digest"] == "sha256:bbb" and list(back["unused"].values()) == ["slow:vm-9-disk-11"])
    with contextlib.redirect_stdout(io.StringIO()):
        try: ctr.rollback_cmd(argparse.Namespace(vmid=9))
        except SystemExit: pass
    expect("rollback twice is forward again", ctr.ctr_state(9)["notes"]["pve-ctr digest"] == "sha256:bbb")

    expect("update and rollback do not echo the container config (it holds the env) to the terminal", quiet_sets and all(quiet_sets))
    # a third image: the disk kept from two updates ago is deleted, one earlier disk stays
    ctr.build = fake_build("sha256:ccc")
    update()
    third = ctr.ctr_state(9)
    expect("update keeps one earlier root disk only", len(third["unused"]) == 1 and third["notes"]["pve-ctr previous digest"] == "sha256:bbb"
           and any(c[:2] == ("qm", "set") and "--delete" in c for c in qm_log))

    # a stopped VM stays stopped; no earlier disk: rollback refuses; locked: refuses
    new_vm(running=False)
    ctr.build = fake_build("sha256:ddd")
    update()
    expect("a stopped VM is updated and left stopped", not vm["running"] and not [c for c in qm_log if c[1] in ("shutdown", "start")]
           and ctr.ctr_state(9)["notes"]["pve-ctr digest"] == "sha256:ddd")
    new_vm()
    try:
        with contextlib.redirect_stdout(io.StringIO()): ctr.rollback_cmd(argparse.Namespace(vmid=9))
        nothing = False
    except SystemExit as e:
        nothing = "no earlier root disk" in str(e)
    expect("rollback without an update before it is refused", nothing)
    vm["lock"] = "backup"
    expect("a locked VM is refused", "locked (backup)" in update() and not [c for c in qm_log if c[1] == "set"])
    del vm["lock"]

    # --env changes a variable and is kept; --image gives a new tag
    new_vm()
    ctr.build = fake_build("sha256:eee")
    update(env=["EXTRA=1"], image="docker.io/library/postgres:19.1-alpine")
    cfg = ctr.ctr_state(9)
    expect("update --env is kept in the overrides and --image is recorded",
           "EXTRA=1" in cfg["config"]["overrides"]["env"] and cfg["notes"]["pve-ctr image"].endswith("19.1-alpine"))

    # a container made before overrides were recorded: worked out from the image it came from
    old_config = {"args": ["postgres", "-c", "x=1"], "env": ["PATH=/bin", "PG_VERSION=1", "POSTGRES_PASSWORD=secret"], "volumes": ["/v"],
                  "hostname": "pg", "stop_timeout": 30}
    new_vm(**{"overrides": None})
    cfg = ctr.ctr_state(9)["config"]; del cfg["overrides"]
    vm["args"] = ctr.vm_args(cfg | old_config, "console=ttyS0 ip=dhcp panic=-1 quiet")
    ctr.output = lambda *c: json.dumps({"config": {"Env": ["PATH=/bin", "PG_VERSION=1"], "Entrypoint": ["postgres"], "Cmd": []}}) \
        if c[0] == "skopeo" else qm_output(*c)
    ov = ctr.overrides_of(old_config, "docker.io/library/postgres:19-alpine", "sha256:aaa")
    expect("an older container's by-hand settings are worked out from its image", ov == {"env": ["POSTGRES_PASSWORD=secret"], "cmd": ["-c", "x=1"]})
    ctr.output = lambda *c: (_ for _ in ()).throw(ctr.subprocess.CalledProcessError(1, c))
    try:
        ctr.overrides_of(old_config, "docker.io/library/postgres:19-alpine", "sha256:aaa"); died = False
    except SystemExit as e:
        died = "cannot read the image" in str(e)
    expect("and when that image cannot be fetched it says so instead of guessing", died)


# node selection
GiB = 2**30
nodes = {n: {"node": n, "status": "online", "maxmem": 64 * GiB, "mem": mem * GiB}
         for n, mem in (("a", 20), ("b", 10), ("c", 10), ("d", 62))}
vms = [{"node": "b", "status": "running", "maxmem": 30 * GiB, "tags": "ctr", "vmid": 1},
       {"node": "c", "status": "running", "maxmem": 8 * GiB, "tags": "ctr;x", "vmid": 2},
       {"node": "c", "status": "stopped", "maxmem": 99 * GiB, "tags": "", "vmid": 3},
       {"node": "a", "status": "running", "maxmem": 4 * GiB, "tags": "", "vmid": 4}]
always = lambda n: None
rows = ctr.rank_nodes(nodes, vms, set(), 1024, always)
expect("the node with the most free memory is first; free memory is after what is promised to running VMs",
       [r[0] for r in rows[:3]] == ["c", "a", "b"] and rows[0][1] == 54 * 1024 and rows[2][1] == 34 * 1024)
expect("a node with too little memory left is out, with the reason", rows[3][0] == "d" and "only 2048 MiB free" in rows[3][3])
nodes["x"] = dict(nodes["c"], node="x"); nodes["y"] = dict(nodes["c"], node="y")
vms += [{"node": "y", "status": "running", "maxmem": 8 * GiB, "tags": "ctr", "vmid": 5}]
same = [r[0] for r in ctr.rank_nodes(nodes, vms, set(), 1024, always) if r[0] in ("x", "y")]
expect("equal free memory: the node with fewer containers first", same == ["x", "y"] or same == ["y", "x"])
rows = ctr.rank_nodes({"a": nodes["a"], "b": nodes["b"], "c": dict(nodes["c"], status="offline")}, vms, {"b"}, 1024,
                      lambda n: "the microvm patch is not applied" if n == "a" else None)
why = {r[0]: r[3] for r in rows}
expect("offline, excluded and not-ready nodes are out with their reasons",
       why == {"a": "the microvm patch is not applied", "b": "excluded (NODE_EXCLUDE)", "c": "offline"})
checked = []
ctr.rank_nodes({"a": nodes["a"], "d": nodes["d"]}, vms, {"a"}, 1024, lambda n: checked.append(n))
expect("a node already ruled out is not asked over ssh", checked == [])

ctr.cluster_state = lambda: ({k: nodes[k] for k in "abc"}, vms)
o = argparse.Namespace(node=None, memory=1024, dry_run=False)
saved_ready, ctr.node_ready = ctr.node_ready, lambda n, storage: None
saved_exclude = ctr.NODE_EXCLUDE
with contextlib.redirect_stdout(io.StringIO()) as out:
    picked = ctr.choose_node(o, True)
expect("choose_node picks the best node and says why", picked == "c" and "node: c" in out.getvalue() and "MiB free" in out.getvalue())
ctr.NODE_EXCLUDE = "c, b"
with contextlib.redirect_stdout(io.StringIO()):
    expect("NODE_EXCLUDE keeps nodes out of the automatic choice", ctr.choose_node(o, True) == "a")
with contextlib.redirect_stdout(io.StringIO()):
    expect("--node overrides the exclude list", ctr.choose_node(argparse.Namespace(node="c", memory=1024, dry_run=False), True) == "c")
for what, kw in (("an unknown node", dict(node="zz")),):
    try:
        ctr.choose_node(argparse.Namespace(memory=1024, dry_run=False, **kw), True); refused = False
    except SystemExit as e:
        refused = "no node zz" in str(e)
    expect(f"--node with {what} is refused", refused)
ctr.node_ready = lambda n, storage: "the NFS server (nfs-ganesha) is not running" if n == "c" else None
try:
    ctr.choose_node(argparse.Namespace(node="c", memory=1024, dry_run=False), True); refused = False
except SystemExit as e:
    refused = "cannot create on c: the NFS server" in str(e)
expect("--node on a node that is not ready is refused with the reason", refused)
ctr.NODE_EXCLUDE = "a,b,c"
try:
    ctr.choose_node(o, True); none = False
except SystemExit as e:
    none = "no node can take this container" in str(e) and "excluded" in str(e)
expect("when no node fits, it says why for each", none)
ctr.NODE_EXCLUDE = saved_exclude

# the readiness check: local runs a shell, others go over ssh
seen = []
ctr.node_ready = saved_ready
ctr.subprocess.run = lambda cmd, **kw: seen.append(cmd) or argparse.Namespace(returncode=1, stdout="the microvm patch is not applied\n", stderr="")
expect("a failing check returns its message", ctr.node_ready("elsewhere", True) == "the microvm patch is not applied"
       and seen[0][:5] == ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5"] and "nfs-ganesha" in seen[0][-1])
ctr.node_ready(ctr.socket.gethostname(), False)
expect("the local node is checked without ssh, and without the NFS check when no storage is asked for",
       seen[1][:2] == ["sh", "-c"] and "nfs-ganesha" not in seen[1][2])


# update --ip: only the address changes
with tempfile.TemporaryDirectory() as d:
    ctr.WORK_DIR = d
    ctr.run, ctr.output, ctr.time.sleep = qm_run, qm_output, lambda s: None
    ctr.pull = lambda ref, vmid: tempfile.mkstemp(dir=d)[1]
    new_vm()
    ctr.build = fake_build("sha256:bbb")
    update()  # an update first, so there is an earlier root disk and earlier args
    ctr.pull = lambda *a: (_ for _ in ()).throw(AssertionError("an address change must not pull an image"))
    qm_log.clear()
    disk_before, mac_cfg = vm["virtio0"], ctr.ctr_state(9)["config"]["storage"]["mac"]
    out = update(ip="192.0.2.188/24,192.0.2.1,192.0.2.1")
    now = ctr.ctr_state(9)
    expect("update --ip stops, rewrites only the args and starts again; no image is pulled, no disk swapped",
           [c[1] for c in qm_log if c[1] in ("shutdown", "set", "start")] == ["shutdown", "set", "start"]
           and now["disk"] == disk_before and vm["running"] and not any("--virtio0" in c for c in qm_log))
    expect("the kernel command line has the fixed address, gateway, mask, name and DNS",
           "ip=192.0.2.188::192.0.2.1:255.255.255.0:pg:eth0:off:192.0.2.1" in vm["args"] and "ip=dhcp" not in vm["args"])
    expect("the container config, MAC and storage card are untouched",
           now["config"] == ctr.ctr_state(9)["config"] and now["config"]["storage"]["mac"] == mac_cfg and now["notes"]["pve-ctr digest"] == "sha256:bbb")
    prev = ctr.base64.b64decode(now["notes"]["pve-ctr previous args"]).decode()
    expect("the earlier args kept for rollback get the same address, so a rollback does not undo it",
           "ip=192.0.2.188::192.0.2.1" in prev and now["notes"]["pve-ctr previous digest"] == "sha256:aaa")
    qm_log.clear()
    expect("the same address again does nothing", "nothing to do" in update(ip="192.0.2.188/24,192.0.2.1,192.0.2.1")
           and not [c for c in qm_log if c[1] in ("set", "shutdown")])
    out = update(ip="dhcp")
    expect("--ip dhcp goes back", "ip=:::::eth0:dhcp" in vm["args"])
    qm_log.clear()
    refused = update(ip="not-an-address")
    expect("a bad --ip is refused before anything is stopped", "--ip is" in refused and not [c for c in qm_log if c[1] in ("shutdown", "set")])

    # --restart: what the VM does when the container stops by itself
    qm_log.clear()
    disk_before = vm["virtio0"]
    out = update(restart="on-failure", restart_delay=10)
    now = ctr.ctr_state(9)
    expect("update --restart stops, rewrites only the args and starts again; no image is pulled, no disk swapped",
           [c[1] for c in qm_log if c[1] in ("shutdown", "set", "start")] == ["shutdown", "set", "start"]
           and now["disk"] == disk_before and vm["running"] and "restart policy on-failure, 10s apart" in out)
    expect("the policy and delay are in the container config; everything else in it is as it was",
           now["config"]["restart"] == "on-failure" and now["config"]["restart_delay"] == 10 and now["config"]["storage"]["mac"] == mac_cfg
           and "ip=192.0.2.188" not in vm["args"] and now["config"]["hostname"] == "pg")
    prev_cfg = ctr.json.loads(ctr.base64.b64decode(ctr.re.search(r"string=([A-Za-z0-9+/=]+)", ctr.base64.b64decode(now["notes"]["pve-ctr previous args"]).decode())[1]))
    expect("the earlier args kept for rollback get the same policy, so a rollback does not undo it", prev_cfg["restart"] == "on-failure")
    qm_log.clear()
    expect("the same policy again does nothing", "nothing to do" in update(restart="on-failure", restart_delay=10) and not [c for c in qm_log if c[1] in ("set", "shutdown")])
    update(restart="no")
    expect("--restart no goes back and forgets the delay", ctr.ctr_state(9)["config"]["restart"] == "no" and "restart_delay" not in ctr.ctr_state(9)["config"])
    # the warning for a container that restarts away from START_NODE: a warning only, never a block
    w = ctr.off_start_node_warning
    expect("no START_NODE, or already on it, or a named CPU model: nothing to warn about",
           w("", "n1", "host") is None and w("n1", "n1", "host") is None and w("n0", "n1", "x86-64-v2-AES") is None and w("n0", "n1", "") is None)
    expect("a host CPU away from START_NODE is warned about, naming both nodes and saying nothing is blocked",
           "n1" in w("n0", "n1", "host") and "n0" in w("n0", "n1", "host") and "Nothing is blocked" in w("n0", "n1", "host")
           and w("n0", "n1", "host,flags=+aes") is not None)
    real_start = ctr.START_NODE
    ctr.START_NODE = "n0"
    vm["cpu"] = "host"
    qm_log.clear()
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        out = update(restart="on-failure")
    expect("update --restart on a node that is not START_NODE warns on stderr and still does the update",
           "START_NODE n0" in err.getvalue() and "restart policy on-failure" in out and vm["running"]
           and ctr.ctr_state(9)["config"]["restart"] == "on-failure")
    vm["running"] = False
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        update(restart="always")
    expect("a stopped container that stays stopped is not warned about", err.getvalue() == "")
    vm["running"] = True
    vm["cpu"] = "x86-64-v2-AES"
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        update(restart="no")
    expect("a container with a named CPU model is not warned about", err.getvalue() == "")
    vm.pop("cpu"); ctr.START_NODE = real_start
    update(restart="always")
    ctr.build = fake_build("sha256:ccc")
    ctr.pull = lambda ref, vmid: tempfile.mkstemp(dir=d)[1]
    update(force=True)
    expect("an image update keeps the restart policy", ctr.ctr_state(9)["config"]["restart"] == "always")
    for what, kw in (("with an image change", dict(restart="always", image="x")), ("with --ip", dict(restart="always", ip="dhcp")),
                     ("with --env", dict(restart="always", env=["A=b"])), ("a delay alone", dict(restart_delay=5))):
        qm_log.clear()
        expect(f"--restart {what} is refused before anything is stopped", update(**kw).startswith("exit:") and not [c for c in qm_log if c[1] in ("shutdown", "set")])
    # --exec: a token in the container's configuration and a vsock device whose address is the VMID
    dev = "-device vhost-vsock-device,guest-cid=9"
    expect("a container made before exec has neither a token nor the device", "exec_token" not in ctr.ctr_state(9)["config"] and dev not in vm["args"])
    update(force=True)
    expect("an image update does not give such a container exec", "exec_token" not in ctr.ctr_state(9)["config"] and dev not in vm["args"])
    qm_log.clear()
    out = update(exec_="yes")
    tok = ctr.ctr_state(9)["config"].get("exec_token")
    expect("update --exec yes adds a 32-character token and the device, restarts once and changes nothing else",
           tok and len(tok) == 32 and vm["args"].endswith(" " + dev) and "exec on" in out and vm["running"]
           and ctr.ctr_state(9)["config"]["restart"] == "always" and [c[1] for c in qm_log if c[1] in ("shutdown", "start")] == ["shutdown", "start"])
    qm_log.clear()
    expect("exec already on is left alone", "nothing to do" in update(exec_="yes") and not [c for c in qm_log if c[1] in ("set", "shutdown")]
           and ctr.ctr_state(9)["config"]["exec_token"] == tok)
    update(force=True)
    expect("an image update keeps the token and the device", ctr.ctr_state(9)["config"].get("exec_token") == tok and vm["args"].count(dev) == 1)
    update(exec_="no")
    expect("update --exec no removes both", "exec_token" not in ctr.ctr_state(9)["config"] and dev not in vm["args"])
    update(exec_="yes")
    expect("exec on again makes a new token", ctr.ctr_state(9)["config"].get("exec_token") not in (None, tok))
    for what, kw in (("an image change", dict(exec_="yes", image="x")), ("--ip", dict(exec_="no", ip="dhcp")), ("--env", dict(exec_="no", env=["A=b"]))):
        qm_log.clear()
        expect(f"--exec with {what} is refused before anything is stopped", update(**kw).startswith("exit:") and not [c for c in qm_log if c[1] in ("shutdown", "set")])
    try:
        ctr.ctrconf.yes_or_no("maybe")
        maybe_refused = False
    except ValueError:
        maybe_refused = True
    expect("--exec takes yes or no", ctr.ctrconf.yes_or_no("on") == "yes" and ctr.ctrconf.yes_or_no("No") == "no" and maybe_refused)
    ctr.pull = lambda *a: (_ for _ in ()).throw(AssertionError("no pull expected"))

image = {"config": {"Entrypoint": ["x"], "Cmd": []}}
mk = lambda **kw: ctr.container_config(image, argparse.Namespace(volume=[], env=[], cmd=[], name="x", stop_timeout=30, nfs=None, storage_ip=None,
                                                                 folder=None, quota=None, data_size=1, keep_data=True, **kw))
expect("a new container's config says restart no unless asked", mk()["restart"] == "no" and "restart_delay" not in mk())
real_exec = ctr.EXEC
ctr.EXEC = "yes"
expect("with EXEC=yes (the default) a new container gets a random token, a different one each time",
       len(mk()["exec_token"]) == 32 and mk()["exec_token"] != mk()["exec_token"])
expect("the vsock device is added with the VMID as its address, only when there is a token",
       ctr.vm_args(mk(), "c", 123).endswith(" -device vhost-vsock-device,guest-cid=123")
       and "vhost-vsock" not in ctr.vm_args(mk(), "c") and "vhost-vsock" not in ctr.vm_args({**mk(), "exec_token": ""}, "c", 123))
ctr.EXEC = "no"
expect("EXEC=no makes containers without a token", "exec_token" not in mk())
ctr.EXEC = real_exec
expect("create --restart and --restart-delay reach the container config",
       mk(restart="always", restart_delay=9)["restart"] == "always" and mk(restart="always", restart_delay=9)["restart_delay"] == 9)


# --expose and --from: who may reach which port
def refused(fn, *a):
    try:
        fn(*a)
    except SystemExit as e:
        return str(e)
    return ""


expect("--expose opens a TCP port to the default IP set",
       ctr.expose_rules(["8333"], []) == ["IN ACCEPT -source +ctr-clients -p tcp -dport 8333 -log nolog # pve-ctr expose"])
expect("--expose takes udp, several ports and several sources (a network is written normalised, an IP set with +)",
       ctr.expose_rules(["53/udp", "5432"], ["10.0.0.7/24", "my-set"])
       == ["IN ACCEPT -source 10.0.0.0/24 -p udp -dport 53 -log nolog # pve-ctr expose",
           "IN ACCEPT -source +my-set -p udp -dport 53 -log nolog # pve-ctr expose",
           "IN ACCEPT -source 10.0.0.0/24 -p tcp -dport 5432 -log nolog # pve-ctr expose",
           "IN ACCEPT -source +my-set -p tcp -dport 5432 -log nolog # pve-ctr expose"])
expect("an IPv6 network is a network, not a set name", "-source fd00:1234:5678:1::/64 " in ctr.expose_rules(["80"], ["fd00:1234:5678:1::/64"])[0])
for bad in ("0", "65536", "http", "80/icmp", "80-90", ""):
    expect(f"--expose {bad!r} is refused", "--expose is PORT" in refused(ctr.expose_rules, [bad], []))
for bad in ("1", "bad name", "x;y", "-x"):
    expect(f"--from {bad!r} is refused", "--from is the name" in refused(ctr.expose_rules, ["80"], [bad]))

expect("the VM firewall file carries the exposed rules after the groups and nothing else inbound",
       ctr.firewall_text(["svc-x"], False, ["IN ACCEPT -source +s -p tcp -dport 80 -log nolog # pve-ctr expose"]).endswith(
           "GROUP ctr-default\nGROUP svc-x\nIN ACCEPT -source +s -p tcp -dport 80 -log nolog # pve-ctr expose\n"))
base = ctr.firewall_text([], True)
r1, r2 = ["IN ACCEPT -source +a -p tcp -dport 1 -log nolog # pve-ctr expose"], ["IN ACCEPT -source +b -p tcp -dport 2 -log nolog # pve-ctr expose"]
once = ctr.replace_expose(base, r1)
expect("replace_expose adds rules at the end of [RULES]", once == base + r1[0] + "\n")
expect("replace_expose replaces only its own rules", ctr.replace_expose(once, r2) == base + r2[0] + "\n"
       and ctr.replace_expose(once, []) == base)
hand = base + "IN ACCEPT -p tcp -dport 22 -log nolog # by hand\n\n[IPSET x]\n\n10.0.0.1\n"
both = ctr.replace_expose(hand, r1)
expect("rules written by hand and other sections are kept, new rules stay inside [RULES]",
       "# by hand\n" + r1[0] + "\n\n[IPSET x]\n\n10.0.0.1\n" in both and ctr.replace_expose(both, []) == hand)

expect("an IP set that exists and has networks is fine", ctr.expose_problems([]) == [] and ctr.expose_problems(["10.0.0.0/8"]) == [])
miss = ctr.expose_problems(["nothere"])
expect("a missing IP set says where to create it", len(miss) == 1 and "'nothere' does not exist" in miss[0]
       and "Datacenter > Firewall > IPSet > Create" in miss[0])
empty = ctr.expose_problems(["empty-set"])
expect("an empty IP set says to add networks", len(empty) == 1 and "has no networks" in empty[0] and "Add each network" in empty[0])

data = {**api(), "/cluster/firewall/options": {"enable": 0}}
expect("a disabled datacenter firewall says where to turn it on",
       any("Datacenter > Firewall > Options > Firewall: Yes" in p for p in ctr.network_problems("ctrnet", "n1")))
data = {**api(), "/nodes/n1/firewall/options": {}}
expect("a node with its firewall off is reported, with where to turn it on",
       any("firewall of node n1 is off" in p and "Node n1 > Firewall > Options" in p for p in ctr.network_problems("ctrnet", "n1")))
data = {**api(), "/cluster/firewall/groups": [{"group": "ctr-default"}]}
expect("a missing security group says how to create it",
       any("Security Group > Create, name it svc-x" in p for p in ctr.network_problems("ctrnet", "n1", ("svc-x",))))
data = {**api(), "/nodes/n1/qemu/100/firewall/rules": api()["/nodes/n1/qemu/100/firewall/rules"]
        + [rule(2, "in", "ACCEPT", source="+gone", proto="tcp", dport="80")]}
expect("check reports an inbound rule that names a missing IP set", any("'gone' does not exist" in p for p in firewall()))
data = api()
expect("check accepts an inbound rule with an existing IP set",
       not firewall() and not any(firewall() for _ in [0]))
data = {**api(), "/nodes/n1/qemu/100/firewall/rules": api()["/nodes/n1/qemu/100/firewall/rules"]
        + [rule(2, "in", "ACCEPT", source="+ctr-clients", proto="tcp", dport="80")]}
expect("check accepts an inbound rule that uses an IP set that exists", firewall() == [])
data = api()

# create --expose: refused without --expose for --from; the rules reach the firewall file; checked before anything is made
with tempfile.TemporaryDirectory() as d:
    ctr.KERNEL = ctr.INITRD = __file__
    ctr.NODE_CONFIGS = ctr.WORK_DIR = d
    ctr.choose_node = lambda o, need: ctr.socket.gethostname()
    ctr.subprocess.run = lambda *a, **kw: argparse.Namespace(returncode=1)
    ctr.pull = lambda ref, vmid: tempfile.mkstemp(dir=d)[1]
    ctr.build = lambda archive, work, o: {"digest": "sha256:x", "data": False,
                                          "config": {"volumes": o.volume, "storage": ctr.storage_config(o)}}
    ctr.run = lambda *c, **kw: calls.append(c)
    ctr.output = lambda *c: "net0: virtio=BC:24:11:00:00:01,bridge=ctrnet,firewall=1\n"
    base_opts = dict(image="nginx", group=[], vnet="ctrnet", storage_vnet="ctrstor", ip="dhcp", cores=1, memory=512, storage="s", start=False)
    expect("create: --from without --expose is refused",
           "--from says who" in refused(ctr.create, options(expose=[], sources=["10.0.0.0/8"], **base_opts)))
    subvols.pop("100-db", None)
    written.clear(); calls.clear()
    with contextlib.redirect_stdout(io.StringIO()) as out:
        ctr.create(options(expose=["5432"], sources=[], **base_opts))
    expect("create --expose writes the rule into the VM firewall", written == [(100, [], True, [
        "IN ACCEPT -source +ctr-clients -p tcp -dport 5432 -log nolog # pve-ctr expose"])] and "open to: +ctr-clients" in out.getvalue())
    data = {**api(), "/cluster/firewall/ipset": []}
    written.clear(); calls.clear(); subvols.pop("100-db", None)
    problem = refused(ctr.create, options(expose=["5432"], sources=[], **base_opts))
    expect("create --expose with a missing IP set refuses before making anything",
           "IP set 'ctr-clients' does not exist" in problem and not calls and not written)
    data = api()
    subvols.pop("100-db", None); calls.clear(); written.clear()
    with contextlib.redirect_stdout(io.StringIO()) as out:
        ctr.create(options(expose=["80"], sources=["10.0.0.0/8"], dry_run=True, **base_opts))
    expect("create --dry-run shows who it would open to and changes nothing",
           not calls and not written and "10.0.0.0/8" in out.getvalue() and "nothing was changed" in out.getvalue())

# update --expose: only the firewall file changes
with tempfile.TemporaryDirectory() as d:
    ctr.run, ctr.output = qm_run, qm_output
    new_vm()
    fw = os.path.join(d, "9.fw")
    real_open = open
    def open_in_d(path, *a, **kw):
        return real_open(fw if str(path) == "/etc/pve/firewall/9.fw" else path, *a, **kw)
    import builtins
    builtins.open = open_in_d
    try:
        qm_log.clear()
        with real_open(fw, "w") as f:
            f.write(ctr.firewall_text([], False))
        msg = update(expose=["5432"])
        expect("update --expose adds the rule and touches nothing else", "accepts: +ctr-clients" in msg and not qm_log
               and "-dport 5432" in real_open(fw).read())
        expect("the same again does nothing", "nothing to do" in update(expose=["5432"]))
        update(expose=["80"], sources=["198.51.100.0/24"])
        text = real_open(fw).read()
        expect("update --expose replaces the earlier rules", "-dport 5432" not in text and "-source 198.51.100.0/24 -p tcp -dport 80" in text)
        update(expose=["none"])
        expect("--expose none closes them all", real_open(fw).read() == ctr.firewall_text([], False))
        expect("--expose with another change is refused", "only the firewall" in update(expose=["80"], ip="dhcp"))
        expect("--from alone is refused", "--from says who" in update(sources=["10.0.0.0/8"]))
        data = {**api(), "/cluster/firewall/ipset": []}
        expect("update --expose with a missing IP set refuses and writes nothing",
               "does not exist" in update(expose=["80"]) and real_open(fw).read() == ctr.firewall_text([], False))
        data = api()
    finally:
        builtins.open = real_open


# move: stop cleanly, migrate offline, start on the target; refuse what would end badly
with tempfile.TemporaryDirectory() as d:
    nodes_ = {n: {"node": n, "status": "online", "maxmem": 2**36, "mem": 0} for n in ("n1", "n2", "n3")}
    nodes_["n3"]["status"] = "offline"
    vms_ = [{"vmid": 9, "node": "n1", "status": "running"}, {"vmid": 8, "node": "n2", "status": "running"}]
    ctr.cluster_state = lambda: (nodes_, vms_)
    ctr.socket.gethostname = lambda: "n1"
    ready = {"n2": None}
    ctr.node_ready = lambda n, need: ready.get(n, "did not answer in time")
    ctr.time.sleep = lambda s: None
    ha = []
    net_bad = []
    data = {**api(), "/cluster/ha/resources": ha}
    ctr.pvesh_json = lambda *p, **kw: data[p[0]]
    where = {"on": "n1"}

    def mv_run(*cmd, **kw):
        qm_log.append(cmd)
        if cmd[:2] == ("qm", "shutdown"):
            vm["running"] = False
        elif cmd[:2] == ("qm", "migrate"):
            if where.get("fail"):
                raise ctr.subprocess.CalledProcessError(255, cmd)
            where["on"] = cmd[3]
        elif cmd[:2] == ("qm", "start") or cmd[:6] == ("ssh", "-o", "BatchMode=yes", "n2", "qm", "start"):
            vm["running"] = True
        return argparse.Namespace(returncode=0, stdout="", stderr="")

    def mv_output(*cmd):
        if cmd[:3] == ("qm", "config", "9"):
            return qm_render() + "net0: virtio=BC:24:11:00:00:01,bridge=ctrnet,firewall=1\nnet1: virtio=BC:24:11:00:00:02,bridge=ctrstor,firewall=1\n"
        if cmd[0] == "ssh":
            return "status: running\n" if vm["running"] and where["on"] == "n2" else "status: stopped\n"
        return qm_output(*cmd)

    ctr.run, ctr.output = mv_run, mv_output
    ctr.network_problems = lambda b, n, g=(): [f"{b} is not available"] if net_bad else []

    def move(vmid=9, node="n2", dry=False):
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                ctr.move_cmd(argparse.Namespace(vmid=vmid, node=node, dry_run=dry))
        except SystemExit as e:
            return str(e) + buf.getvalue()
        return buf.getvalue()

    real_start = ctr.START_NODE
    ctr.START_NODE = "n1"  # the weakest node; this container is on it and is being moved to a stronger one
    new_vm(); vm["cpu"] = "host"; qm_log.clear(); where.clear(); where["on"] = "n1"
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        out = move()
    expect("moving a host-CPU container away from START_NODE warns about the target and still moves it",
           "will start on n2, not on START_NODE n1" in err.getvalue() and where["on"] == "n2" and "running on n2" in out)
    new_vm(); vm["cpu"] = "host"; qm_log.clear(); where["on"] = "n1"
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        move(dry=True)
    expect("a dry run warns too and changes nothing", "START_NODE n1" in err.getvalue() and where["on"] == "n1"
           and not [c for c in qm_log if c[0] == "qm" and c[1] in ("shutdown", "migrate")])
    new_vm(running=False); vm["cpu"] = "host"; where["on"] = "n1"
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        move()
    expect("a stopped container that is moved and stays stopped is not warned about", err.getvalue() == "")
    ctr.START_NODE = real_start
    new_vm(); qm_log.clear(); where.clear(); where["on"] = "n1"
    out = move()
    names = [(c[1] if c[0] == "qm" else c[4] + " " + c[5]) for c in qm_log if c[0] in ("qm", "ssh") and c[1] != "status"]
    expect("move shuts the container down, migrates it offline, then starts it on the target",
           names == ["shutdown", "migrate", "qm start"] and where["on"] == "n2" and vm["running"]
           and all("--online" not in c for c in qm_log) and "running on n2" in out)
    new_vm(); qm_log.clear(); where["on"] = "n1"
    out = move(dry=True)
    expect("--dry-run changes nothing", not [c for c in qm_log if c[1] in ("shutdown", "migrate", "start")] and "nothing was changed" in out)
    new_vm(running=False); qm_log.clear(); where["on"] = "n1"
    out = move()
    expect("a stopped container is moved and stays stopped", where["on"] == "n2" and not vm["running"]
           and not [c for c in qm_log if c[:2] == ("qm", "shutdown") or "start" in c] and "stays stopped" not in out)
    for what, kw, want in [("a VM on another node", dict(vmid=8), "is on n2"), ("the node it is on", dict(node="n1"), "already on n1"),
                           ("an unknown node", dict(node="zz"), "no node zz"), ("an offline node", dict(node="n3"), "n3 is offline"),
                           ("a VM that does not exist", dict(vmid=7), "no VM 7")]:
        new_vm(); qm_log.clear(); where["on"] = "n1"
        expect(f"move refuses {what}", want in move(**kw) and not [c for c in qm_log if c[1] in ("shutdown", "migrate")])
    ready["n2"] = "the NFS server (nfs-ganesha) is not running"
    new_vm(); qm_log.clear()
    expect("move refuses a target that is not ready, saying why", "nfs-ganesha" in move() and vm["running"])
    ready["n2"] = None
    net_bad.append(1)
    expect("move refuses a target without the container's networks", "ctrnet is not available" in move() and vm["running"])
    net_bad.clear()
    ha.append({"sid": "vm:9"})
    expect("move refuses an HA-managed container and names the HA command", "ha-manager crm-command relocate vm:9 n2" in move() and vm["running"])
    ha.clear()
    where["fail"] = True; new_vm(); qm_log.clear(); where["on"] = "n1"
    out = move()
    expect("when the migration fails the container is started again where it was",
           "could not be moved" in out and "running again on n1" in out and vm["running"] and where["on"] == "n1")


# the CPU model of a new container
expect("the default CPU is host", ctr.cpu_type(argparse.Namespace()) == "host" and ctr.cpu_type(argparse.Namespace(cpu=None)) == "host")
expect("--cpu overrides it with a named baseline", ctr.cpu_type(argparse.Namespace(cpu="x86-64-v3")) == "x86-64-v3"
       and ctr.cpu_type(argparse.Namespace(cpu="x86-64-v2-AES")) == "x86-64-v2-AES")
for bad in ("a b", "host,flags=+aes;rm", "-x"):
    expect(f"a bad --cpu is refused: {bad!r}", "--cpu is a CPU model" in refused(ctr.cpu_type, argparse.Namespace(cpu=bad)))

# START_NODE: one optional node, the least capable CPU, where containers start
gi = 2**30
nd = {n: {"node": n, "status": "online", "maxmem": 64 * gi, "mem": m * gi} for n, m in (("a", 40), ("b", 10), ("c", 30), ("d", 5))}
ctr.choose_node = real_choose  # earlier tests replaced it
ctr.cluster_state = lambda: (nd, [])
ctr.node_ready = lambda n, storage: None
saved = ctr.START_NODE, ctr.NODE_EXCLUDE


def choose(**kw):
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            return ctr.choose_node(argparse.Namespace(**{"node": None, "memory": 1024, "dry_run": False, "cpu": None, **kw}), True), buf.getvalue()
    except SystemExit as e:
        return str(e), buf.getvalue()


ctr.START_NODE = ""
picked, out = choose()
expect("without START_NODE the node with the most free memory is picked", picked == "d" and "most free memory" in out)
ctr.START_NODE = "a"
picked, out = choose()
expect("START_NODE wins even when it has the least free memory, and says so", picked == "a" and "START_NODE" in out)
picked, out = choose(dry_run=True)
expect("--dry-run with START_NODE still lists every node", picked == "a" and "d:" in out and "b:" in out)
expect("--node overrides START_NODE", choose(node="c")[0] == "c")
nd["a"]["mem"] = 63 * gi
picked, out = choose()
expect("a START_NODE without room falls back to the most free memory and warns about a host CPU",
       picked == "d" and "warning: START_NODE a cannot take this container (only" in out and "`host` CPU" in out)
picked, out = choose(cpu="x86-64-v3")
expect("the host-CPU warning is not given for a named baseline", picked == "d" and "warning: START_NODE a" in out and "`host`" not in out)
ctr.START_NODE = "zz"
picked, out = choose()
expect("a START_NODE that is not in the cluster is a warning, not a failure", picked == "d" and "no such node" in out)
ctr.START_NODE, ctr.NODE_EXCLUDE = "b", "b"
picked, out = choose()
expect("a START_NODE in NODE_EXCLUDE is not used", picked != "b" and "excluded" in out)
ctr.START_NODE, ctr.NODE_EXCLUDE = saved


# help goes through a pager when it is longer than the terminal, and is plain otherwise
with tempfile.TemporaryDirectory() as d:
    out_file = os.path.join(d, "paged.txt")
    parser = ctr.PagedParser(prog="x", description="long description")
    parser.add_argument("--flag", help="a flag")
    plain = io.StringIO()
    with contextlib.redirect_stdout(plain):
        parser.print_help()
    expect("help into a pipe or file is plain text", "--flag" in plain.getvalue() and not os.path.exists(out_file))

    class Tty(io.StringIO):
        def isatty(self):
            return True

    def on_terminal(lines):
        saved_pager, saved_out, saved_size = os.environ.get("PAGER"), sys.stdout, ctr.ctrconf.shutil.get_terminal_size
        os.environ["PAGER"] = f"tee {out_file}"
        sys.stdout = Tty()
        ctr.ctrconf.shutil.get_terminal_size = lambda *a: os.terminal_size((80, lines))
        try:
            parser.print_help()
            return sys.stdout.getvalue()
        finally:
            sys.stdout = saved_out
            ctr.ctrconf.shutil.get_terminal_size = saved_size
            os.environ.pop("PAGER")
            if saved_pager is not None:
                os.environ["PAGER"] = saved_pager

    shown = on_terminal(3)
    expect("help longer than the terminal goes through the pager", os.path.exists(out_file) and "--flag" in open(out_file).read() and not shown)
    os.unlink(out_file)
    shown = on_terminal(200)
    expect("help that fits the terminal is printed plainly, no pager", "--flag" in shown and not os.path.exists(out_file))
for tool in ("pve-ctr-setup", "pve-ctr-networks"):
    src = open(os.path.join(os.path.dirname(path), tool)).read()
    expect(f"{tool} uses the paging parser", "ctrconf.PagedParser(prog=" in src)

# every setting pve-ctr reads is a command line parameter, by name and as --set KEY=value
def run_main(*argv):
    saved_argv, out = ctr.sys.argv, io.StringIO()
    ctr.sys.argv = ["pve-ctr", *argv]
    try:
        with contextlib.redirect_stdout(out):
            ctr.main()
    except SystemExit as e:
        if e.code not in (0, None):
            return str(e)
    finally:
        ctr.sys.argv = saved_argv
    return out.getvalue()


# a command that has finished must not fall through into the code that builds a root disk (move once crashed on opts.name)
for action in ("move", "rollback"):
    saved = getattr(ctr, action + "_cmd")
    setattr(ctr, action + "_cmd", lambda opts: None)
    saved_geteuid, ctr.os.geteuid = ctr.os.geteuid, lambda: 0
    try:
        out = run_main(action, "9999", *(["n2"] if action == "move" else []))
    finally:
        setattr(ctr, action + "_cmd", saved)
        ctr.os.geteuid = saved_geteuid
    expect(f"pve-ctr {action} ends after its own work, without falling into the create code", out == "")


def config_with(*argv):
    return run_main("config", *argv)


text = config_with("--start-node", "n9", "--node-exclude", "n1,n2", "--client-ipset", "my-set", "--storage-address", "10.9.0.3/24", "--storage-net", "10.9.0.0/24")
row = lambda key: next(l for l in text.splitlines() if l.startswith(key))
expect("the five settings that had no flag have one, and the value comes from the flag",
       all(" flag " in row(k) or "flag" in row(k).split() for k in ("START_NODE", "NODE_EXCLUDE", "CLIENT_IPSET", "STORAGE_ADDRESS", "STORAGE_NET"))
       and "n9" in row("START_NODE") and "n1,n2" in row("NODE_EXCLUDE") and "my-set" in row("CLIENT_IPSET"))
text = config_with("--set", "START_NODE=n8", "--set", "DEFAULT_QUOTA_GIB=64")
expect("--set KEY=value sets any setting pve-ctr reads", "n8" in row("START_NODE") and "64" in row("DEFAULT_QUOTA_GIB"))
expect("--set with an unknown name is refused and lists the names", "expected KEY=value" in config_with("--set", "NOPE=1") and "START_NODE" in config_with("--set", "NOPE=1"))
expect("--set without a value is refused", "expected KEY=value" in config_with("--set", "START_NODE"))
for sc in ("update", "rollback", "move"):
    expect(f"pve-ctr {sc} takes the setting flags too", "--set KEY=value" in run_main(sc, "--help"))


# pve-ctr exec: what the command decides before and after the protocol (the protocol itself is in pve-ctr-exec-checks.py)
class Sock:
    def __enter__(self): return self
    def __exit__(self, *a): return False


def exec_run(vmid=9, command=("true",), tty=False, interactive=False, where="n1", token="tok", running=True, env=(), session=lambda *a, **k: 0,
             connect=lambda cid: Sock(), argv=("pve-ctr", "exec", "9")):
    saved = (ctr.cluster_vms, ctr.config_of, ctr.ctr_state, ctr.output, ctr.subprocess.run, ctr.ctrexec.connect, ctr.ctrexec.session,
             ctr.socket.gethostname, ctr.sys.argv, ctr.sys.stdin.isatty)
    calls = {}
    ctr.cluster_vms = lambda: {9: (where, "text")}
    ctr.config_of = lambda text: {"restart": "no"}
    ctr.ctr_state = lambda v: {"config": ({"exec_token": token} if token else {})}
    ctr.output = lambda *c: "status: running\n" if running else "status: stopped\n"
    ctr.subprocess.run = lambda cmd, **k: (calls.setdefault("ssh", cmd), argparse.Namespace(returncode=5))[1]
    ctr.ctrexec.connect = connect
    ctr.ctrexec.session = lambda sock, req, **k: (calls.update(request=req, session=k), session(sock, req, **k))[1]
    ctr.socket.gethostname = lambda: "n1"
    ctr.sys.argv = list(argv)
    ctr.sys.stdin.isatty = lambda: True
    err = io.StringIO()
    code = None
    try:
        with contextlib.redirect_stderr(err):
            ctr.exec_cmd(argparse.Namespace(vmid=vmid, cmd=list(command), tty=tty, interactive=interactive, env=list(env), workdir="/w", user="u"))
    except SystemExit as e:
        code = e.code
    finally:
        (ctr.cluster_vms, ctr.config_of, ctr.ctr_state, ctr.output, ctr.subprocess.run, ctr.ctrexec.connect, ctr.ctrexec.session,
         ctr.socket.gethostname, ctr.sys.argv, ctr.sys.stdin.isatty) = saved
    return code, err.getvalue(), calls


code, err, calls = exec_run(command=())
expect("exec without a command says to give one after --", "no command" in str(code))
code, err, calls = exec_run(token=None)
expect("exec on a container made without exec says how to turn it on", "update 9 --exec yes" in str(code))
code, err, calls = exec_run(running=False)
expect("exec on a stopped container says so", "not running" in str(code))
code, err, calls = exec_run(session=lambda *a, **k: 42)
expect("the command's own exit status is pve-ctr's", code == 42 and calls["request"]["token"] == "tok" and calls["request"]["argv"] == ["true"]
       and calls["request"]["cwd"] == "/w" and calls["request"]["user"] == "u")
code, err, calls = exec_run(interactive=False)
expect("without -i no standard input is sent; with -i it is", calls["session"]["stdin_fd"] is None
       and exec_run(interactive=True)[2]["session"]["stdin_fd"] == 0)
os.environ["TERM"] = "xterm-test"
req = exec_run(tty=True)[2]["request"]
expect("with -t the client's TERM goes along, unless -e sets one", "TERM=xterm-test" in req["env"] and req["tty"] is True
       and exec_run(tty=True, env=["TERM=vt100"])[2]["request"]["env"] == ["TERM=vt100"] and "env" in exec_run()[2]["request"] and exec_run()[2]["request"]["env"] == [])
code, err, calls = exec_run(session=lambda *a, **k: (_ for _ in ()).throw(ctr.ctrexec.ExecError("token refused")))
expect("a failure of the exec itself is status 125 with the reason on stderr", code == 125 and "token refused" in err)
code, err, calls = exec_run(connect=lambda cid: (_ for _ in ()).throw(ctr.ctrexec.ExecError("no vsock device")))
expect("a container that cannot be reached is status 125 too", code == 125 and "no vsock device" in err)
code, err, calls = exec_run(where="n2", argv=("pve-ctr", "exec", "9", "--", "ls", "a b"))
expect("a container on another node is run there over ssh, with the same arguments and no terminal unless asked",
       code == 5 and calls["ssh"][:4] == ["ssh", "-o", "BatchMode=yes", "-T"] and calls["ssh"][4] == "n2" and calls["ssh"][5] == "pve-ctr exec 9 -- ls 'a b'")
expect("-t over ssh asks for a terminal", exec_run(where="n2", tty=True)[2]["ssh"][3] == "-t")
