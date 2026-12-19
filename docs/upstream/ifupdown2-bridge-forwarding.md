<!-- Draft for https://github.com/CumulusNetworks/ifupdown2/issues . Not filed. The title is the first heading.
     Intended order: private report to security@proxmox.com first (https://pve.proxmox.com/wiki/Security_Reporting),
     since the repository offers no private channel; CVE request still to be arranged elsewhere. -->

# `ifreload -a` toggles bridge forwarding on and off when it is configured off; bridges with an address get it on by default

## Summary

1. With `ip-forward off` on a bridge (in the stanza, or as a policy default), successive `ifreload -a` runs
   **toggle** IPv4 forwarding: off, on, off, on. Nothing in the configuration changes between runs.
   `ip6-forward off` does the same to IPv6.
2. Without any `ip-forward` setting, every bridge that has an address gets per-interface forwarding **on**,
   even with `net.ipv4.ip_forward = 0`. The attribute's help text gives its default as `off`.

On a host that is not meant to route (for us, a hypervisor), this lets any machine on one bridged network
reach another network through the host by adding a static route. We confirmed that on real hardware: pings
routed through the host were answered while `net.ipv4.ip_forward` read 0.

## Environment

- Reproduced with `ifupdown2 3.3.0-1+pmx14` (Proxmox build, Debian trixie userland) in a throwaway user and
  network namespace on kernel 6.8. First seen with `3.3.0-1+pmx12` on kernel 7.0.
- Upstream `master` (`ifupdown2/addons/address.py`) contains the same `_set_bridge_forwarding` and the same
  cached comparison in `_sysctl_config`. We read it but did not run upstream 3.9.0.

## Reproduce

Use a disposable VM or network namespace: this rewrites `/etc/network/interfaces`.

```sh
cat > /etc/network/interfaces <<'CFG'
auto lo
iface lo inet loopback

auto br0
iface br0 inet static
    address 192.0.2.1/24
    bridge-ports none
    ip-forward off
CFG
ifup -a
on=0
for n in $(seq 1 100); do
    ifreload -a
    [ "$(cat /proc/sys/net/ipv4/conf/br0/forwarding)" = 1 ] && on=$((on+1))
done
echo "forwarding left on after $on of 100 reloads"
```

## Observed

| Configuration | on after `ifup -a` from scratch | on after `ifreload -a` |
|---|---|---|
| no `ip-forward` setting | 40 of 40 | 100 of 100 |
| `ip-forward off` in the stanza | 0 of 40 | **50 of 100** |
| policy `{"address": {"defaults": {"ip-forward": "off"}}}` | 0 of 40 | **50 of 100** |

The value after each of the first 24 reloads (1 = forwarding on), and the total over 100:

| Stanza | Family | After each reload | on, of 100 |
|---|---|---|---|
| `ip-forward off` | IPv4 | `101010101010101010101010` | 50 |
| `ip6-forward off` | IPv6 | `010101010101010101010101` | 50 |
| both | IPv4 and IPv6, identical | `101000000000000000000010` | 6 |

With one family configured the alternation was exact over all 100 runs. With both configured it was
intermittent, which fits a timing dependence. With only `ip6-forward off`, IPv6 forwarding was also still on
right after the initial `ifup -a`.

With several bridges configured, we also saw some from-scratch `ifup -a` runs leave forwarding on despite the
policy (2 of 15 for one bridge).

`ifreload -a -d`, run that ends with forwarding on (a write of 1 and no correction):

```
info: writing '1
' to file /proc/sys/net/ipv4/conf/br0/forwarding
info: writing '0' to file /proc/sys/net/ipv4/conf/br0/arp_accept
```

Run that ends with forwarding off:

```
info: executing /sbin/sysctl net.mpls.conf.br0.input=0
info: executing /sbin/sysctl net.ipv4.conf.br0.forwarding=0
info: writing '0' to file /proc/sys/net/ipv4/conf/br0/arp_accept
```

## Cause (from reading the code, consistent with the logs)

In `_sysctl_config`:

1. `_set_bridge_forwarding()` runs for every bridge. For a bridge with an address it writes `1` straight to
   `/proc` if the cached value is 0.
2. The configured `ip-forward` value (attribute or policy default) is applied afterwards, but only if it differs
   from `self.cache.get_netconf_forwarding()`.
3. The direct write in step 1 does not update that cache. If the netlink notification has not arrived, the cache
   still says 0, which equals "off", so nothing is written and forwarding stays 1.

The next reload sees 1 in the cache, skips step 1 and does apply "off". So each run leaves the opposite of
what it found: the toggle.

## Suggested fix

Let `_set_bridge_forwarding()` leave a family alone when a value is configured for it:

```diff
--- a/ifupdown2/addons/address.py
+++ b/ifupdown2/addons/address.py
@@ -945,20 +945,25 @@
         ip nor svi """
         ifname = ifaceobj.name
 
+        # leave a family alone when the configuration or policy says what it should be;
+        # _sysctl_config applies that value afterwards
+        ipv4_configured = ifaceobj.get_attr_value_first('ip-forward') or self.ipforward
+        ipv6_configured = ifaceobj.get_attr_value_first('ip6-forward') or self.ip6forward
+
         netconf_ipv4_forwarding = self.cache.get_netconf_forwarding(socket.AF_INET, ifname)
         netconf_ipv6_forwarding = self.cache.get_netconf_forwarding(socket.AF_INET6, ifname)
 
         if ( not ifaceobj.upperifaces and not ifaceobj.get_attr_value('address') and
              ifaceobj.addr_method and "dhcp" not in ifaceobj.addr_method and "auto" not in ifaceobj.addr_method):
 
-            if netconf_ipv4_forwarding:
+            if not ipv4_configured and netconf_ipv4_forwarding:
                 self.sysctl_write_forwarding_value_to_proc(ifname, "ipv4", 0)
-            if netconf_ipv6_forwarding:
+            if not ipv6_configured and netconf_ipv6_forwarding:
                 self.sysctl_write_forwarding_value_to_proc(ifname, "ipv6", 0)
         else:
-            if not netconf_ipv4_forwarding:
+            if not ipv4_configured and not netconf_ipv4_forwarding:
                 self.sysctl_write_forwarding_value_to_proc(ifname, "ipv4", 1)
-            if not netconf_ipv6_forwarding:
+            if not ipv6_configured and not netconf_ipv6_forwarding:
                 self.sysctl_write_forwarding_value_to_proc(ifname, "ipv6", 1)
 
     def sysctl_write_forwarding_value_to_proc(self, ifname, family, value):
```

(The diff is against the Proxmox build; upstream's condition differs slightly.) With it, in the same setup,
every configured family stayed off after `ifup -a` and through 100 reloads (`ip-forward off`, `ip6-forward
off`, and both), and the policy default `ip-forward off` did too. `ip-forward on` still gave 1 after `ifup` and
`ifreload`; changing a running bridge from on to off took one reload. Families with no setting behave as before.

## Caution for any change of IPv6 behaviour

With `accept_ra = 1`, Linux ignores router advertisements on an interface while its IPv6 forwarding is on.
Turning IPv6 forwarding off therefore makes a host start configuring itself from advertisements. When our first
workaround did that, a hypervisor took a global address and a default route within about 15 minutes, with its management
services listening on it. Changing the default for IPv6 should deal with `accept_ra` at the same time.

## Question about the default

Would you consider not enabling forwarding on a bridge merely because it has an address, unless asked for?
If the current default is intentional, documenting it next to the `ip-forward` attribute would help.

## Possibly related

#179 (forwarding disabled on a DHCP bridge on reload), #151 and #101 ("don't change interface forwarding value
if not defined"), #98 ("forwarding behaviour isn't adopted from default").

## Workaround we use (IPv4 only, deliberately)

`/etc/network/if-up.d/zz-no-forwarding`:

```sh
#!/bin/sh
# ifupdown2 turns forwarding on for bridges; turn IPv4 forwarding off unless the config asks for it.
# Leave IPv6 alone: with per-interface forwarding off, Linux starts accepting router advertisements.
case "$IFACE" in ""|lo|--all) exit 0;; esac
[ "$IF_IP_FORWARD" = on ] || { f=/proc/sys/net/ipv4/conf/$IFACE/forwarding; [ ! -w "$f" ] || echo 0 > "$f"; }
exit 0
```
