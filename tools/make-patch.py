#!/usr/bin/python3
"""Apply the microvm edits to a copy of PVE's Perl files (usage: make-patch.py <dir holding PVE/>).

Each edit names the exact upstream text it replaces. When a release changes that text this stops
with the file and snippet: that is the place to fix, then rerun tools/rebase.sh.
"""
import sys, pathlib
root = pathlib.Path(sys.argv[1]) / "PVE"
def sub(f, old, new):
    p = root / f; s = p.read_text()
    assert s.count(old) == 1, (f, s.count(old), old)
    p.write_text(s.replace(old, new))

M = "QemuServer/Machine.pm"
sub(M, r"virt(?:-\d+(\.\d+)+)?(\+pve\d+)?)',", r"virt(?:-\d+(\.\d+)+)?(\+pve\d+)?|microvm)',")
sub(M, "C<q35> or C<virt>. A value must be", "C<q35>, C<virt> or C<microvm>. A value must be")
sub(M, "    return 'virt' if $machine_type =~ m/^virt/;\n",
       "    return 'virt' if $machine_type =~ m/^virt/;\n    return 'microvm' if $machine_type eq 'microvm';\n")
sub(M, "sub machine_type_is_q35 {\n", """sub machine_type_is_microvm {
    my ($conf) = @_;

    my $machine_conf = parse_machine($conf->{machine});
    return 0 if !$machine_conf || !$machine_conf->{type};
    return $machine_conf->{type} eq 'microvm' ? 1 : 0;
}

sub machine_type_is_q35 {
""")
sub(M, "    virt => {},\n", "    virt => {},\n    microvm => {},\n")
sub(M, "    my ($major, $minor, $pve);\n    ($major, $minor, $pve) = extract_version_parts",
       """    # QEMU has no versioned microvm types, so the version is always the installed one
    $kvmversion //= PVE::QemuServer::Helpers::kvm_user_version()
        if defined($machine_type) && $machine_type eq 'microvm';

    my ($major, $minor, $pve);
    ($major, $minor, $pve) = extract_version_parts""")
sub(M, r"    if ($machine !~ m/\+pve\d+?(?:\.pxe)?$/) {",
       r"    if ($machine ne 'microvm' && $machine !~ m/\+pve\d+?(?:\.pxe)?$/) {")
sub(M, "    if ($machine =~ /^virt/) {\n        return; # virt machines are normally ARM64 ones which have no concept of s3/s4\n",
       "    if ($machine =~ /^(?:virt|microvm)/) {\n        return; # ARM64 virt and x86 microvm machines have no PM device to configure s3/s4 on\n")

Q = "QemuServer.pm"
sub(Q, """    my $device = $net->{model};
    if ($net->{model} eq 'virtio') {
        $device = 'virtio-net-pci';
    }

    my $pciaddr = print_pci_addr("$netid", $arch);
""", """    my $microvm = PVE::QemuServer::Machine::machine_type_is_microvm($conf);
    die "netdev $netid: machine type microvm only supports the virtio model\\n"
        if $microvm && $net->{model} ne 'virtio';

    my $device = $net->{model};
    if ($net->{model} eq 'virtio') {
        $device = $microvm ? 'virtio-net-device' : 'virtio-net-pci';
    }

    my $pciaddr = $microvm ? '' : print_pci_addr("$netid", $arch);
""")
sub(Q, """        $tmpstr .= ",vectors=$vectors,mq=on";
""", """        $tmpstr .= ",vectors=$vectors" if !$microvm; # MSI-X vectors are PCI only
        $tmpstr .= ",mq=on";
""")
sub(Q, """    $kvm //= 1 if is_native_arch($arch);

    $machine_version =~""", """    $kvm //= 1 if is_native_arch($arch);
    my $microvm = $machine_type eq 'microvm'; # no PCI bus, only virtio-mmio devices

    $machine_version =~""")
sub(Q, "    if (my $bridges = get_pci_bridges($conf, $arch, $q35, $max_scsihw, $version_guard)) {\n        push @$devices, $bridges->@*;\n    }\n",
       "    if (!$microvm) {\n        push @$devices, get_pci_bridges($conf, $arch, $q35, $max_scsihw, $version_guard)->@*;\n    }\n")
sub(Q, "    if ($conf->{vmgenid}) {\n        push @$devices, '-device', 'vmgenid", "    if ($conf->{vmgenid} && !$microvm) {\n        push @$devices, '-device', 'vmgenid")
sub(Q, "    if ($tablet) {\n        push", "    $tablet = 0 if $microvm;\n\n    if ($tablet) {\n        push")
sub(Q, """        my $pciaddr = print_pci_addr("balloon0", $arch);
        my $ballooncmd = "virtio-balloon-pci,id=balloon0$pciaddr";
""", """        my $ballooncmd = $microvm
            ? "virtio-balloon-device,id=balloon0"
            : "virtio-balloon-pci,id=balloon0" . print_pci_addr("balloon0", $arch);
""")
if "    if (!$forcemachine) {\n        $machine_type_min" in (root / Q).read_text():
    sub(Q, "    if (!$forcemachine) {\n        $machine_type_min", "    if (!$forcemachine && !$microvm) {\n        $machine_type_min")
else:
    sub(Q, '    $machine_type_min .= "+pve$required_pve_version";\n', '    $machine_type_min .= "+pve$required_pve_version" if !$microvm;\n')

D = "QemuServer/DriveDevice.pm"
sub(D, """        my $pciaddr = print_pci_addr("$drive_id", $arch);
        $device = 'virtio-blk-pci';
""", """        my $microvm = $machine_type && $machine_type eq 'microvm';
        my $pciaddr = $microvm ? '' : print_pci_addr("$drive_id", $arch);
        $device = $microvm ? 'virtio-blk-device' : 'virtio-blk-pci';
""")

U = "QemuServer/USB.pm"
sub(U, """    my $devices = [];
    my $pciaddr = "";
""", """    return if PVE::QemuServer::Machine::machine_type_is_microvm($conf);

    my $devices = [];
    my $pciaddr = "";
""")
import re
sig = re.search(r"sub get_usb_devices \{\n    my \([^)]*\) = @_;\n", (root / U).read_text()).group(0)
sub(U, sig, sig + "\n    return if PVE::QemuServer::Machine::machine_type_is_microvm($conf);\n")
