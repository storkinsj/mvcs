#!/usr/bin/perl
# Print the kvm command PVE would generate for a named test config, one argument per line.
# Runs outside a cluster: the few lookups that need a live node are stubbed.
use strict;
use warnings;

use PVE::QemuServer;
use PVE::QemuServer::Helpers;

{
    no warnings 'redefine';
    *PVE::QemuServer::nodename = sub { 'testnode' };
    *PVE::QemuServer::get_iscsi_initiator_name = sub { undef };
    *PVE::Network::read_bridge_mtu = sub { 1500 };
}

my %base = (
    kvm => 0, # no /dev/kvm needed
    cores => 2,
    memory => 512,
    smbios1 => 'uuid=11111111-2222-3333-4444-555555555555',
    vmgenid => '11111111-2222-3333-4444-555555555555',
    virtio0 => '/tmp/root.img,format=raw',
    net0 => 'virtio=BC:24:11:00:00:01,bridge=vmbr0',
);
my %configs = (
    'i440fx-default' => {%base},
    'i440fx-pinned' => { %base, machine => 'pc-i440fx-10.0' },
    'q35' => { %base, machine => 'q35' },
    'q35-full' => {
        %base,
        machine => 'q35',
        ostype => 'l26',
        agent => 1,
        usb0 => 'spice',
        vga => 'qxl',
        rng0 => 'source=/dev/urandom',
        scsihw => 'virtio-scsi-single',
        scsi0 => '/tmp/data.img,format=raw,iothread=1',
        net0 => 'virtio=BC:24:11:00:00:01,bridge=vmbr0,queues=2',
    },
    'microvm' => {
        %base,
        machine => 'microvm',
        ostype => 'l26',
        virtio1 => '/tmp/data.img,format=raw,iothread=1',
        net0 => 'virtio=BC:24:11:00:00:01,bridge=vmbr0,queues=2',
        serial0 => 'socket',
        vga => 'serial0',
    },
);

my $name = shift // die "usage: $0 <config>\n";
my $conf = $configs{$name} or die "unknown config '$name'\n";
my $defaults = PVE::QemuServer::load_defaults();
my $storecfg = { ids => {} };
my $cmd = PVE::QemuServer::config_to_command($storecfg, 100, $conf, $defaults, {});
print "$_\n" for @$cmd;
