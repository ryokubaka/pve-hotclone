#!/usr/bin/perl
# hotclone-start-incoming.pl - start a Proxmox VM in incoming-migration mode.
#
# The live clone creates a target VM config whose disks are qcow2 overlays on
# the source's frozen disks. This helper starts that target with
# `statefile => 'unix'`, which makes QEMU listen on
# /run/qemu-server/<vmid>.migrate and wait for the source's migration stream.
#
# Usage: hotclone-start-incoming.pl <vmid>
#
# Exit codes: 0 = target is listening, 1 = start failed.

use strict;
use warnings;

use PVE::QemuServer;
use PVE::Storage;

my $vmid = shift @ARGV;
if (!defined($vmid) || $vmid !~ /^\d+$/) {
    print STDERR "usage: $0 <vmid>\n";
    exit 2;
}

my $storecfg = PVE::Storage::config();

my $params = {
    statefile => 'unix',
    skiplock => 1,
};

# Secure migration over the UNIX socket. This is the same mode Proxmox uses
# for intra-cluster live migration and needs no TLS or network listener.
my $migrate_opts = {
    type => 'secure',
};

eval {
    PVE::QemuServer::vm_start($storecfg, $vmid, $params, $migrate_opts);
};
if (my $err = $@) {
    print STDERR "hotclone: could not start VM $vmid in incoming mode: $err";
    exit 1;
}

print "VM $vmid is listening on /run/qemu-server/$vmid.migrate\n";
exit 0;
