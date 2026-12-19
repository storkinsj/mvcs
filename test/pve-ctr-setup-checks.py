#!/usr/bin/python3 -I
"""pve-ctr-setup against a stand-in cluster: python3 -I test/pve-ctr-setup-checks.py"""
import contextlib, importlib.machinery, importlib.util, io, os, sys, tempfile

os.environ["PVE_CTR_LIB"] = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "package", "usr", "lib", "pve-microvm")
os.environ["PVE_CTR_CONF"] = "/nonexistent"  # tests use the built-in defaults
path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "package", "usr", "sbin", "pve-ctr-setup")
loader = importlib.machinery.SourceFileLoader("pve_ctr_setup", path)
m = importlib.util.module_from_spec(importlib.util.spec_from_loader("pve_ctr_setup", loader))
sys.dont_write_bytecode = True
loader.exec_module(m)
bad = []


def expect(what, ok):
    print(("ok: " if ok else "FAIL: ") + what)
    if not ok:
        bad.append(what)


def plan(steps):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        rc = m.run_steps(steps, False)
    return rc, out.getvalue()


# --- an empty cluster of two nodes: everything is missing, in the right order
m.pvesh = lambda *p: [{"node": "n1"}, {"node": "n2"}] if p == ("/nodes",) else None
m.sh = lambda *c, input=None: (1, "")
m.CONF.update(CTR_ZONE="Zone", CTR_VLAN="7", DNS_SERVER="192.0.2.53", CRUSH_RULE="fast_rule")
rc, text = plan(m.cluster_steps())
expect("an empty cluster has everything to do", rc == 1 and "[ok]" not in text)
lines = [l.strip()[2:] for l in text.splitlines() if l.strip().startswith("$ ")]
order = ["--zone ctrlocal", "--vnet ctrstor", "--zone Zone", "--vnet ctrnet", "pool create ctrfs_metadata", "pool create ctrfs_data",
         "fs new ctrfs ctrfs_metadata ctrfs_data", "pveceph mds create", "subvolumegroup create ctrfs ctr", "aliases --name nfs-server", "groups --group ctr-nfs",
         "groups --group ctr-default", "--action DROP --iface ctrstor", "--action ACCEPT --iface ctrstor"]
pos = [next((i for i, l in enumerate(lines) if o in l), -1) for o in order]
expect("the plan has every command, in dependency order", -1 not in pos and pos == sorted(pos))
expect("the zone covers all nodes", any("--zone ctrlocal" in l and "--nodes n1,n2" in l for l in lines))
expect("the pools take the CRUSH rule from the config", any("crush_rule fast_rule" in l and "ctrfs_data" in l for l in lines))
expect("storage firewall: DROP is made before ACCEPT so ACCEPT can sit first",
       next(i for i, l in enumerate(lines) if "DROP --iface" in l) < next(i for i, l in enumerate(lines) if "ACCEPT --iface" in l)
       and "--pos 0" in next(l for l in lines if "ACCEPT --iface" in l))
dns = [l for l in lines if "ctr-default" in l and "--type out" in l]
expect("ctr-default rules are made last-first so DNS ends up first", "--macro DNS" in dns[-1] and "172.16.0.0/12" in dns[0])

# --- the names can be overridden
m.CONF.update(CEPHFS="x", SUBVOLUME_GROUP="g", STORAGE_VNET="sv", CRUSH_RULE="")
rc, text = plan(m.cluster_steps())
expect("overridden names reach the commands", "fs new x x_metadata x_data" in text and "subvolumegroup create x g" in text and "--vnet sv" in text)
m.CONF.update(CEPHFS="ctrfs", SUBVOLUME_GROUP="ctr", STORAGE_VNET="ctrstor", CTR_ZONE="", CTR_VLAN="", DNS_SERVER="")

# --- a finished cluster: nothing to do
present = {"/nodes": [{"node": "n1"}, {"node": "n2"}],
           "/cluster/sdn/zones/ctrlocal": {"type": "simple", "nodes": "n1,n2"},
           "/cluster/sdn/vnets/ctrstor": {"vnet": "ctrstor"},
           "/cluster/firewall/aliases": [{"name": "nfs-server", "cidr": "10.4.0.3"}],
           "/cluster/firewall/ipset": [{"name": "ctr-clients"}],
           "/cluster/firewall/groups": [{"group": "ctr-nfs"}, {"group": "ctr-default"}],
           "/cluster/firewall/groups/ctr-nfs": [{"dest": "dc/nfs-server", "dport": "2049"}],
           "/cluster/firewall/groups/ctr-default": [],
           "/cluster/firewall/rules": [{"type": "in", "action": "ACCEPT", "iface": "ctrstor"}, {"type": "in", "action": "DROP", "iface": "ctrstor"}]}
m.pvesh = lambda *p: present.get(p[0])
def sh_done(*c, input=None):
    if c[:3] == ("ceph", "fs", "ls"): return 0, '[{"name": "ctrfs"}]'
    if c[:4] == ("ceph", "fs", "subvolumegroup", "ls"): return 0, '[{"name": "ctr"}]'
    if c[:4] == ("ceph", "osd", "pool", "get"): return 0, "size: 3"
    if c[:3] == ("ceph", "mds", "metadata"): return 0, '[{"name": "n1"}, {"name": "n2"}]'
    if c[:3] == ("ceph", "fs", "status"): return 0, '{"mdsmap": [{"state": "active"}]}'
    if c[:3] == ("ceph", "fs", "get"): return 0, '{"mdsmap": {"standby_count_wanted": 1}}'
    return 1, ""
m.sh = sh_done
rc, text = plan(m.cluster_steps())
expect("a finished cluster needs nothing", rc == 0 and "[todo]" not in text)

# --- the IP set of the networks that may reach exposed ports
nets = "198.51.100.0/24, fd00:1234:5678:1::/64"
m.CONF.update(CLIENT_NETWORKS=nets)
m.pvesh = lambda *p: [{"node": "n1"}] if p == ("/nodes",) else None
rc, text = plan(m.cluster_steps())
ipset_lines = [l.strip()[2:] for l in text.splitlines() if l.strip().startswith("$ ") and "firewall/ipset" in l]
expect("CLIENT_NETWORKS: the IP set is made, then every network is added (IPv4 and IPv6)",
       len(ipset_lines) == 3 and "--name ctr-clients" in ipset_lines[0] and "--cidr 198.51.100.0/24" in ipset_lines[1]
       and "--cidr fd00:1234:5678:1::/64" in ipset_lines[2])
present_set = {**present, "/cluster/firewall/ipset": [{"name": "ctr-clients"}],
               "/cluster/firewall/ipset/ctr-clients": [{"cidr": "198.51.100.0/24"}]}
m.pvesh = lambda *p: present_set.get(p[0])
m.sh = sh_done
rc, text = plan(m.cluster_steps())
ipset_lines = [l.strip()[2:] for l in text.splitlines() if l.strip().startswith("$ ") and "firewall/ipset" in l]
expect("an IP set that lacks a network gets only that network",
       len(ipset_lines) == 1 and "ipset/ctr-clients --cidr fd00:1234:5678:1::/64" in ipset_lines[0] and "--name" not in ipset_lines[0])
present_full = {**present_set, "/cluster/firewall/ipset/ctr-clients": [{"cidr": "198.51.100.0/24"}, {"cidr": "fd00:1234:5678:1::/64"},
                                                                       {"cidr": "10.9.9.0/24"}]}
m.pvesh = lambda *p: present_full.get(p[0])
rc, text = plan(m.cluster_steps())
expect("a complete IP set needs nothing, and an extra network in it is left alone", rc == 0 and "[todo]" not in text)
m.CONF.update(CLIENT_NETWORKS="")
m.pvesh = lambda *p: present_full.get(p[0])
rc, text = plan(m.cluster_steps())
expect("without CLIENT_NETWORKS an existing IP set is accepted", rc == 0)
no_set = {k: v for k, v in present.items() if k != "/cluster/firewall/ipset"}
m.pvesh = lambda *p: no_set.get(p[0])
rc, text = plan(m.cluster_steps())
expect("without CLIENT_NETWORKS a missing IP set is reported with how to make it, and nothing is invented",
       rc == 1 and "does not exist" in text and "Datacenter > Firewall > IPSet > Create, name it ctr-clients" in text
       and not any("firewall/ipset" in l for l in text.splitlines() if l.strip().startswith("$ ")))
m.CONF.update(CLIENT_NETWORKS="198.51.100.0/24, nonsense")
try:
    m.cluster_steps(); bad_net = ""
except SystemExit as e:
    bad_net = str(e)
expect("a bad entry in CLIENT_NETWORKS is refused before anything is planned", "'nonsense' is not a network" in bad_net)
m.CONF.update(CLIENT_NETWORKS="")

# --- apply: runs the actions, re-checks, stops at the first failure
state = {"done": False}
step = m.Step("s", lambda: None if state["done"] else "no", lambda: [["a"], ["b"]])
ran = []
def fake_perform(a):
    ran.append(a)
    if a == ["b"]: state["done"] = True
    return 0, ""
real_perform, m.perform = m.perform, fake_perform
with contextlib.redirect_stdout(io.StringIO()):
    rc = m.run_steps([step], True)
expect("apply runs every action, then confirms the check", rc == 0 and ran == [["a"], ["b"]])
m.perform = lambda a: (1, "boom")
ran.clear(); second = m.Step("t", lambda: "no", lambda: [["x"]])
with contextlib.redirect_stdout(io.StringIO()) as o:
    state["done"] = False
    rc = m.run_steps([step, second], True)
expect("a failing command stops the run with an error", rc == 1 and "FAIL" in o.getvalue())
m.perform = real_perform

# --- metadata servers: forgetting a flag must not leave a cluster without one
def with_mds(nodes, daemons, active=True):
    m.pvesh = lambda *p: [{"node": n} for n in nodes] if p == ("/nodes",) else None
    def sh_mds(*c, input=None):
        if c[:3] == ("ceph", "mds", "metadata"): return 0, '[' + ",".join('{"name": "%s"}' % d for d in daemons) + ']'
        if c[:3] == ("ceph", "fs", "status"): return 0, '{"mdsmap": [{"state": "%s"}]}' % ("active" if active else "standby")
        if c[:3] == ("ceph", "fs", "get"): return 0, '{"mdsmap": {"standby_count_wanted": 1}}'
        return 1, ""
    m.sh = sh_mds
m.socket.gethostname = lambda: "n1"
with_mds(["n1"], [], active=False)
c_rc, c_text = plan(m.cluster_steps())
expect("cluster: with no metadata server it makes one on this node and waits for it", "pveceph mds create" in c_text and "wait until a metadata server is active" in c_text)
with_mds(["n1"], ["n1"])
expect("cluster: one metadata server, standby wanted lowered to 0 so Ceph does not warn forever",
       "ceph fs set ctrfs standby_count_wanted 0" in plan(m.cluster_steps())[1])
with_mds(["n1", "n2"], ["n1", "n2"])
expect("cluster: two metadata servers keep one standby", "standby_count_wanted" not in plan(m.cluster_steps())[1])
with_mds(["n1"], [])
rc, text = plan(m.node_steps("auto", False))
expect("node on a one-node cluster makes a metadata server without any flag", "pveceph mds create" in text and "1 wanted in the cluster, 0 exist" in text)
with_mds(["n1", "n2", "n3"], [])
expect("node on a three-node cluster with none makes one", "pveceph mds create" in plan(m.node_steps("auto", False))[1])
with_mds(["n1", "n2", "n3"], ["n2", "n3"])
expect("node: enough exist elsewhere, none is made here", "pveceph mds create" not in plan(m.node_steps("auto", False))[1])
expect("node --mds makes one here anyway", "pveceph mds create" in plan(m.node_steps("yes", False))[1])
expect("node --no-mds never does", "metadata server" not in plan(m.node_steps("no", False))[1])
with_mds(["n1", "n2", "n3"], ["n1"])
expect("node: this node already has one", "[ok]   metadata server" in plan(m.node_steps("yes", False))[1])

# --- a daemon that shows up a few seconds after it was started is not a failure
slept = []
m.time.sleep = lambda n: slept.append(n)
calls = {"n": 0}
def slow_check():
    calls["n"] += 1
    return None if calls["n"] >= 4 else "not yet"
expect("settle waits for a check that passes on the fourth look", m.settle(slow_check) is None and len(slept) == 3)
slept.clear()
expect("settle gives up after the time is over and returns the reason", m.settle(lambda: "never") == "never" and len(slept) == m.SETTLE_SECONDS // 3 + 1)
state = {"n": 0}
def late(): state["n"] += 1; return None if state["n"] > 2 else "starting"
ran = []; real_perform, m.perform = m.perform, lambda a: (ran.append(a), (0, ""))[1]
with contextlib.redirect_stdout(io.StringIO()) as o:
    rc = m.run_steps([m.Step("daemon", lambda: "stopped" if not ran else late(), lambda: [["start"]])], True)
m.perform = real_perform
expect("apply: a step whose result appears late ends as done, not FAIL", rc == 0 and "[done] daemon" in o.getvalue())

# --- the Ganesha config is the one that works on the nodes
conf = m.ganesha_conf("n1", "KEY")
expect("ganesha config: bound to the storage address, NFS 4.0 over TCP, one export",
       "Bind_addr = 10.4.0.3;" in conf and "Minor_Versions = 0" in conf and 'Path = "/volumes/ctr"' in conf
       and "Transports = TCP" in conf and 'Clients = 10.4.0.0/24' in conf and 'User_Id = "ganesha-n1"' in conf
       and 'Secret_Access_Key = "KEY"' in conf and "Protocols = 4" in conf and "Enable_NLM = false" in conf)

# --- listeners are read from ss
m.sh = lambda *c, input=None: (0, "State Recv-Q Send-Q Local Address:Port Peer Address:Port\nLISTEN 0 4096 [::ffff:10.4.0.3]:2049 *:*\nLISTEN 0 4096 0.0.0.0:2049 0.0.0.0:*")
expect("listeners reports every address", m.listeners() == ["0.0.0.0", "10.4.0.3"])
sys.exit(1 if bad else 0)
