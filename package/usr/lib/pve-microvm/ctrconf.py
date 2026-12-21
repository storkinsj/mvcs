"""Settings shared by pve-ctr and pve-ctr-setup, and where each value comes from.

Precedence, highest first:
  1. a command line flag          pve-ctr: --cephfs X or --set CEPHFS=X          pve-ctr-setup: --set CEPHFS=X
  2. an environment variable      PVE_CTR_CEPHFS=X
  3. /etc/pve-ctr.conf            CEPHFS=X      (or the file named by PVE_CTR_CONF)
  4. the built-in default
`pve-ctr config` and `pve-ctr-setup config` print every value and which of these it came from.
"""
import argparse
import os
import shlex
import shutil
import subprocess
import sys


class PagedParser(argparse.ArgumentParser):
    """Help opens in a pager, as a man page does, when it is longer than the terminal (PAGER, else `less -R`: arrows and /search work,
    q returns to the shell with nothing left on the screen). Into a pipe or a file, or when it fits, it is plain text."""

    def print_help(self, file=None):
        text = self.format_help()
        if file is None and sys.stdout.isatty() and text.count("\n") + 1 >= shutil.get_terminal_size().lines:
            cmd = shlex.split(os.environ.get("PAGER") or "") or (["less", "-R"] if shutil.which("less") else [])
            if cmd:
                try:
                    pager = subprocess.Popen(cmd, stdin=subprocess.PIPE, text=True)
                except OSError:
                    pager = None
                if pager:
                    try:
                        pager.stdin.write(text)
                        pager.stdin.close()
                    except BrokenPipeError:  # the reader quit early
                        pass
                    pager.wait()
                    return
        super().print_help(file)


def yes_or_no(raw):
    value = str(raw).strip().lower()
    if value in ("yes", "true", "on", "1"):
        return "yes"
    if value in ("no", "false", "off", "0"):
        return "no"
    raise ValueError(raw)


yes_or_no.__name__ = "'yes' or 'no' value"

# key, default, type, pve-ctr flag (None: not a pve-ctr setting), what it is
SETTINGS = [
    ("EXEC", "yes", yes_or_no, "--exec", "yes: new containers can be entered with `pve-ctr exec` (a vsock device and a token); no: they cannot"),
    ("CEPHFS", "ctrfs", str, "--cephfs", "CephFS file system behind the NFS server"),
    ("SUBVOLUME_GROUP", "ctr", str, "--subvolume-group", "its subvolume group; the NFS export is /volumes/<this>"),
    ("STORAGE_VNET", "ctrstor", str, "--storage-vnet", "node-local SDN VNet of a container's storage card"),
    ("DEFAULT_VNET", "ctrnet", str, "--vnet", "SDN VNet containers attach to"),
    ("FW_GROUP", "ctr-default", str, "--fw-group", "security group every container gets"),
    ("STORAGE_GROUP", "ctr-nfs", str, "--storage-group", "security group of the storage card"),
    ("DEFAULT_QUOTA_GIB", 32, int, "--quota", "folder size limit in GiB when none is given"),
    ("CPU_TYPE", "host", str, "--cpu", "CPU model of new containers: `host` (the node's own CPU; the design is to start every container on the node with the oldest CPU, START_NODE, so it can be moved live to any node); a named model only for exceptions"),
    ("VLAN_GUARD_ALLOW", "", str, "--allow", "VM ids (comma separated) that may carry several VLANs on a NIC; vlan-guard only"),
    # no pve-ctr flag: pve-ctr-setup and pve-ctr-networks take --set KEY=value
    ("GUEST_DEFAULT_TAG", 1, int, None, "VLAN a guest NIC on a VLAN-aware bridge is proposed for (1 = the untagged/native network); pve-ctr-networks"),
    ("GUEST_NETWORK_NAMES", "", str, None, "names for VLAN ids in proposals, e.g. 1=Main,3=Containers; pve-ctr-networks"),
    ("START_NODE", "", str, "--start-node", "optional: the node with the least capable CPU. Containers start there (wherever you run pve-ctr) so their `host` CPU is one every other node has and they can move to any node; unset: the node with the most free memory"),
    ("NODE_EXCLUDE", "", str, "--node-exclude", "nodes pve-ctr create never picks by itself (comma separated); --node still overrides"),
    ("CLIENT_IPSET", "ctr-clients", str, "--client-ipset", "datacenter firewall IP set of the networks that may reach a container's exposed ports; the default source of --expose"),
    ("CLIENT_NETWORKS", "", str, None, "networks (comma separated, IPv4 and IPv6) that may reach a container's exposed ports; pve-ctr-setup puts them in the IP set CLIENT_IPSET (adds only, never removes)"),
    ("STORAGE_ZONE", "ctrlocal", str, None, "Simple SDN zone that holds STORAGE_VNET (made on all nodes)"),
    ("STORAGE_ADDRESS", "10.4.0.3/24", str, "--storage-address", "the NFS server's address; the same on every node, on its own bridge; `pve-ctr create` uses it as the default --nfs server"),
    ("STORAGE_NET", "10.4.0.0/24", str, "--storage-net", "who may mount: the containers' storage addresses; `pve-ctr create` picks a free one (from .10) when --storage-ip is not given"),
    ("POOL_PG_METADATA", 16, int, None, "placement groups of the metadata pool"),
    ("POOL_PG_DATA", 32, int, None, "placement groups of the data pool"),
    ("POOL_SIZE", 3, int, None, "replicas of both pools"),
    ("CRUSH_RULE", "", str, None, "CRUSH rule of both pools (empty: the cluster default)"),
    ("CTR_ZONE", "", str, None, "VLAN zone for DEFAULT_VNET (empty: you make it yourself)"),
    ("CTR_BRIDGE", "vmbr0", str, None, "that zone's VLAN-aware bridge"),
    ("CTR_VLAN", "", str, None, "VLAN id of DEFAULT_VNET"),
    ("DNS_SERVER", "", str, None, "what FW_GROUP lets containers reach for DNS (needed to make that group)"),
    ("NFS_ALIAS", "nfs-server", str, None, "datacenter firewall alias for STORAGE_ADDRESS"),
    ("MDS_COUNT", 2, int, None, "metadata servers wanted (one active, the rest standby; never more than nodes)"),
    ("BACKUP_REPOSITORY", "", str, None, "Proxmox Backup Server repository pve-ctr-backup writes to: user@realm!token@server:datastore (empty: backups are off)"),
    ("BACKUP_PASSWORD_FILE", "", str, None, "file that holds the password or API token secret for BACKUP_REPOSITORY (read by root only; pve-ctr-backup)"),
    ("BACKUP_FINGERPRINT", "", str, None, "the certificate fingerprint of the server when it has no certificate your nodes trust (pve-ctr-backup)"),
    ("BACKUP_NAMESPACE", "", str, None, "datastore namespace for the backups (empty: the root namespace; pve-ctr-backup)"),
    ("BACKUP_KEEP_DAILY", 7, int, None, "daily backups of a folder pve-ctr-backup keeps"),
    ("BACKUP_KEEP_WEEKLY", 4, int, None, "weekly backups of a folder pve-ctr-backup keeps"),
    ("BACKUP_TIMEOUT_MIN", 120, int, None, "minutes pve-ctr-backup waits for one folder before it gives up on it"),
    ("BACKUP_TASKS", "auto", str, None, "backup tasks (commands run inside a container with pve-ctr exec, see docs/backups.md): auto (every task whose image matches), none, or task names comma separated (pve-ctr-backup)"),
    ("BACKUP_TASK_DIR", "/etc/pve-ctr-backup.d", str, None, "directory of the backup task files (*.conf); read on the node that runs the backup, so it is per node unless you point this at a shared directory (pve-ctr-backup)"),
    ("BACKUP_TASK_MAP", "", str, None, "give a container a task whatever its image: VMID=task,VMID=task (pve-ctr-backup)"),
    ("BACKUP_DUMP_DIR", "/var/tmp/pve-ctr-backup", str, None, "where pve-ctr-backup writes the output of backup tasks on the node before sending it; needs room for it"),
]
BY_KEY = {s[0]: s for s in SETTINGS}


class ConfigError(Exception):
    pass


def conf_path():
    return os.environ.get("PVE_CTR_CONF", "/etc/pve-ctr.conf")


def read_file(path):
    """{KEY: raw string} from KEY=value lines; unknown keys are an error so a typo does not silently do nothing."""
    try:
        with open(path) as f:
            lines = f.read().splitlines()
    except OSError:
        return {}
    found = {}
    for n, line in enumerate(lines, 1):
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        key, sep, value = line.partition("=")
        key = key.strip()
        if not sep or key not in BY_KEY:
            raise ConfigError(f"{path}:{n}: unknown setting {key!r} (pve-ctr config lists the settings)")
        found[key] = value.strip().strip('"')
    return found


def convert(key, raw, origin):
    try:
        return BY_KEY[key][2](raw)
    except ValueError:
        raise ConfigError(f"{origin}: {key} must be a {BY_KEY[key][2].__name__}, got {raw!r}")


def resolve(flags=None, path=None):
    """(values, sources): every setting's value and where it came from ('default', 'file', 'env', 'flag').
    `flags` is {KEY: value} of the ones given on the command line."""
    path = path or conf_path()
    from_file = read_file(path)
    values, sources = {}, {}
    for key, default, _, _, _ in SETTINGS:
        values[key], sources[key] = default, "default"
        if key in from_file:
            values[key], sources[key] = convert(key, from_file[key], path), "file"
        env = os.environ.get("PVE_CTR_" + key)
        if env is not None:
            values[key], sources[key] = convert(key, env, f"environment PVE_CTR_{key}"), "env"
        if flags and flags.get(key) is not None:
            values[key], sources[key] = convert(key, flags[key], f"flag for {key}"), "flag"
    return values, sources


def describe(values, sources, tool):
    """The table `config` prints. tool: 'pve-ctr' or 'pve-ctr-setup' (they differ in how a flag is spelled)."""
    rows = [("SETTING", "VALUE", "FROM", "FLAG", "ENVIRONMENT", "MEANING")]
    for key, default, _, flag, text in SETTINGS:
        if tool == "pve-ctr":
            how = flag or "(use --set in pve-ctr-setup or pve-ctr-networks)"
        else:
            how = f"--set {key}=..."
        rows.append((key, str(values[key]) or "''", sources[key], how, "PVE_CTR_" + key, text))
    width = [max(len(r[i]) for r in rows) for i in range(5)]
    out = [("  ".join(c.ljust(w) for c, w in zip(r[:5], width)) + "  " + r[5]).rstrip() for r in rows]
    out.append("")
    out.append(f"file: {conf_path()}   precedence: flag, environment, file, default")
    return "\n".join(out)
