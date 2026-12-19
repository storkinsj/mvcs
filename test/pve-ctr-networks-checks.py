#!/usr/bin/python3 -I
"""pve-ctr-networks against stand-in configs: python3 -I test/pve-ctr-networks-checks.py"""
import contextlib, importlib.machinery, importlib.util, io, os, sys, tempfile

root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
os.environ["PVE_CTR_LIB"] = os.path.join(root, "package", "usr", "lib", "pve-microvm")
os.environ["PVE_CTR_CONF"] = "/nonexistent"
sys.dont_write_bytecode = True
loader = importlib.machinery.SourceFileLoader("pn", os.path.join(root, "package", "usr", "sbin", "pve-ctr-networks"))
m = importlib.util.module_from_spec(importlib.util.spec_from_loader("pn", loader))
loader.exec_module(m)
bad = []


def expect(what, ok):
    print(("ok: " if ok else "FAIL: ") + what)
    if not ok:
        bad.append(what)


with tempfile.TemporaryDirectory() as d:
    def vm(node, vmid, body):
        os.makedirs(f"{d}/{node}/qemu-server", exist_ok=True)
        open(f"{d}/{node}/qemu-server/{vmid}.conf", "w").write(body)
    vm("n1", 100, "name: plain\nnet0: virtio=AA:00,bridge=vmbr0,firewall=1\n")
    vm("n1", 101, "name: jump\nnet0: virtio=AA:01,bridge=vmbr0\nnet1: virtio=AA:02,bridge=vmbr2\n")
    vm("n2", 102, "name: tagged\nnet0: virtio=AA:03,bridge=vmbr0,tag=5\n")
    vm("n2", 103, "name: router\nnet0: e1000=AA:04,bridge=vmbr0,trunks=10;20\n")
    vm("n2", 104, "name: old\nnet0: vmxnet3=AA:05,bridge=vmbr0,queues=4\n[snap]\nnet0: virtio=ZZ,bridge=vmbr9\n")
    vm("n1", 105, "name: ctr\nnet0: virtio=AA:06,bridge=ctrnet,firewall=1\nnet1: virtio=AA:07,bridge=ctrstor,firewall=1\n")
    vm("n1", 106, "name: two-nics-two-nets\nnet0: virtio=AA:08,bridge=vmbr0\nnet1: virtio=AA:09,bridge=vmbr0\n")
    m.NODE_CONFIGS = d
    vms = m.read_vms()
    expect("every VM is read, and snapshot sections are ignored", [v[0] for v in vms] == [100, 101, 102, 103, 104, 105, 106]
           and vms[4][3] == {"net0": "vmxnet3=AA:05,bridge=vmbr0,queues=4"})
    aware = {(n, "vmbr0"): True for n in ("n1", "n2")}
    aware.update({(n, "vmbr2"): False for n in ("n1", "n2")})
    running = {100: True, 101: True, 104: True, 106: False}
    rows = m.propose(vms, aware, {"ctrnet", "ctrstor"}, running, {(106, "net1"): "7", (101, "net0"): "keep"}, 1, {1: "MainNet", 7: "Lab"})
    by = {(r["vmid"], r["nic"]): r for r in rows}
    expect("an untagged NIC on a VLAN-aware bridge gets the default tag, named", by[100, "net0"]["action"] == "change"
           and by[100, "net0"]["new"] == "virtio=AA:00,bridge=vmbr0,firewall=1,tag=1" and "MainNet" in by[100, "net0"]["why"])
    expect("a VM with two NICs gets a proposal for each", (106, "net0") in by and (106, "net1") in by and by[106, "net0"]["tag"] == 1)
    expect("the overrides file picks another network for one NIC only", by[106, "net1"]["tag"] == 7 and "overrides" in by[106, "net1"]["why"])
    expect("keep in the overrides file leaves the NIC alone", by[101, "net0"]["action"] == "keep")
    expect("a NIC on a bridge without VLAN support is left alone", by[101, "net1"]["action"] == "keep" and "no VLAN support" in by[101, "net1"]["why"])
    expect("an existing tag is kept and named", by[102, "net0"]["action"] == "keep" and "already on VLAN 5" in by[102, "net0"]["why"])
    expect("an explicit trunk is left for the owner to decide", by[103, "net0"]["action"] == "keep" and "you decide" in by[103, "net0"]["why"])
    expect("SDN VNet NICs are left alone", by[105, "net0"]["action"] == "keep" and by[105, "net1"]["action"] == "keep")
    expect("options such as queues are kept in the new value", by[104, "net0"]["new"] == "vmxnet3=AA:05,bridge=vmbr0,queues=4,tag=1")
    expect("a running VM is flagged as changing at once, whatever the NIC model",
           by[100, "net0"]["when"].startswith("AT ONCE") and by[104, "net0"]["when"].startswith("AT ONCE") and by[104, "net0"]["model"] == "vmxnet3")
    expect("stopped VM: next start", "next start" in by[106, "net0"]["when"])
    text = m.render(rows, {1: "MainNet"})
    expect("the report counts NICs and VMs and lists one command per change",
           "10 NICs in 7 VMs: 4 proposed changes, 6 left as they are." in text and text.count("pvesh set /nodes/") == 4
           and "pvesh set /nodes/n1/qemu/100/config --net0 'virtio=AA:00,bridge=vmbr0,firewall=1,tag=1'" in text)

    # overrides file
    f = f"{d}/ov"
    open(f, "w").write("# comment\n100 net0 5   # lab\n101 net1 keep\n\n")
    expect("the overrides file is read", m.read_overrides(f) == {(100, "net0"): "5", (101, "net1"): "keep"})
    expect("a missing overrides file is fine", m.read_overrides(f + "x") == {})
    open(f, "w").write("100 net0 99999\n")
    try:
        m.read_overrides(f); err = ""
    except SystemExit as e:
        err = str(e)
    expect("a bad overrides line stops with its line number", ":1:" in err and "VMID netN TAG|keep" in err)

    # apply: skips a running virtio NIC unless allowed, writes and verifies the rest
    calls = []
    def fake_set(node, vmid, nic, value):
        calls.append((node, vmid, nic, value))
        body = open(f"{d}/{node}/qemu-server/{vmid}.conf").read().replace(
            [l for l in open(f"{d}/{node}/qemu-server/{vmid}.conf").read().splitlines() if l.startswith(nic + ":")][0], f"{nic}: {value}")
        open(f"{d}/{node}/qemu-server/{vmid}.conf", "w").write(body)
        return 0, ""
    m.pvesh_set = fake_set
    def pj(*p):
        if p[0].endswith("/network"): return [{"iface": "vmbr0", "bridge_vlan_aware": 1}, {"iface": "vmbr2", "bridge_vlan_aware": 0}]
        if p[0] == "/cluster/sdn/vnets": return [{"vnet": "ctrnet"}, {"vnet": "ctrstor"}]
        return [{"vmid": k, "status": "running" if v else "stopped"} for k, v in running.items()]
    m.pvesh_json = pj
    def run(*argv):
        open(f + "2", "w").write("101 net0 keep\n")
        sys.argv = ["pve-ctr-networks", "--overrides", f + "2", *argv]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            try: m.main()
            except SystemExit as e: out.write(f"[exit {e.code}]")
        return out.getvalue()
    out = run()
    expect("without --apply nothing is written", not calls and "Nothing was changed" in out)
    out = run("--apply")
    expect("--apply skips running virtio NICs and changes the others",
           "[skip] VM 100 net0" in out and "[skip] VM 104 net0" in out and "[done] VM 106 net0" in out
           and not [c for c in calls if c[1] in (100, 104)] and "Nothing was restarted" in out)
    expect("the new tag is really in the config afterwards", "tag=1" in open(f"{d}/n1/qemu-server/106.conf").read())
    calls.clear()
    out = run("--apply", "--allow-hotplug", "--only", "100,104")
    expect("--allow-hotplug and --only change just those VMs", sorted(c[1] for c in calls) == [100, 104] and "[done] VM 104 net0" in out)
    calls.clear()
    out = run("--apply")
    expect("running it again proposes nothing more", not calls and "0 proposed changes" in out)
sys.exit(1 if bad else 0)
