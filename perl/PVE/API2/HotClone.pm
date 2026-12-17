package PVE::API2::HotClone;

use strict;
use warnings;

use JSON;
use PVE::RESTHandler;
use PVE::RPCEnvironment;
use PVE::Tools qw(run_command);
use PVE::JSONSchema qw(get_standard_option);

use base qw(PVE::RESTHandler);

my $HOTCLONE_BIN = '/usr/local/bin/hotclone';
my $HELPER = '/usr/local/lib/hotclone/start-incoming.pl';
my $VERSION_FILE = '/usr/local/lib/hotclone/VERSION';

sub _version {
    return 'unknown' if !-f $VERSION_FILE;
    open(my $fh, '<', $VERSION_FILE) or return 'unknown';
    my $version = <$fh>;
    close($fh);
    chomp $version if defined $version;
    return $version // 'unknown';
}

sub _run_json {
    my ($cmd) = @_;

    my $out = '';
    my $err = '';
    my $rc = 0;
    eval {
        run_command(
            $cmd,
            outfunc => sub { $out .= shift() . "\n"; },
            errfunc => sub { $err .= shift() . "\n"; },
        );
    };
    if (my $exception = $@) {
        $rc = 1;
        $err .= $exception if !$err;
    }

    my $decoded;
    eval { $decoded = decode_json($out) };
    if (!$decoded) {
        die "hotclone returned invalid JSON (exit $rc): $err\n";
    }
    return ($decoded, $rc, $err);
}

__PACKAGE__->register_method({
    name => 'index',
    path => '',
    method => 'GET',
    permissions => { user => 'all' },
    description => 'HotClone plugin status.',
    parameters => {
        additionalProperties => 0,
        properties => {
            node => get_standard_option('pve-node'),
        },
    },
    returns => {
        type => 'object',
        properties => {
            name => { type => 'string' },
            version => { type => 'string' },
            instant_available => { type => 'boolean' },
            helper => { type => 'string' },
        },
    },
    code => sub {
        return {
            name => 'hotclone',
            version => _version(),
            instant_available => (-f $HELPER && -x $HELPER) ? 1 : 0,
            helper => $HELPER,
        };
    },
});

__PACKAGE__->register_method({
    name => 'check',
    path => 'check',
    method => 'POST',
    permissions => { user => 'all' },
    description => 'Run the HotClone host compatibility check.',
    parameters => {
        additionalProperties => 0,
        properties => {
            node => get_standard_option('pve-node'),
        },
    },
    returns => { type => 'object' },
    code => sub {
        my ($param) = @_;
        my ($result) = _run_json([$HOTCLONE_BIN, 'check', '--json']);
        return $result;
    },
});

__PACKAGE__->register_method({
    name => 'queue',
    path => 'queue',
    method => 'GET',
    permissions => { user => 'all' },
    description => 'List running and waiting HotClone jobs on this node.',
    parameters => {
        additionalProperties => 0,
        properties => {
            node => get_standard_option('pve-node'),
        },
    },
    returns => {
        type => 'array',
        items => {
            type => 'object',
            properties => {
                id => { type => 'string' },
                seq => { type => 'integer' },
                kind => { type => 'string' },
                owner => { type => 'string' },
                task => { type => 'string', optional => 1 },
                sources => { type => 'array', items => { type => 'integer' } },
                targets => { type => 'array', items => { type => 'integer' } },
                state => { type => 'string', enum => ['waiting', 'running'] },
                pid => { type => 'integer' },
                pid_start => { type => 'string' },
                created_at => { type => 'number' },
                started_at => { type => 'number', optional => 1 },
                waiting_on => { type => 'array', items => { type => 'string' } },
            },
        },
    },
    code => sub {
        my ($param) = @_;
        my ($result) = _run_json([$HOTCLONE_BIN, 'queue', '--json']);
        return $result;
    },
});

__PACKAGE__->register_method({
    name => 'clone',
    path => 'clone',
    method => 'POST',
    permissions => { user => 'all' },
    description => 'Clone a set of running VMs from a plan.',
    parameters => {
        additionalProperties => 0,
        properties => {
            node => get_standard_option('pve-node'),
            plan => {
                type => 'string',
                description => 'Clone plan as JSON.',
            },
            mode => {
                type => 'string',
                enum => ['baseline', 'instant'],
                optional => 1,
                description => 'Override the plan mode.',
            },
            dry_run => {
                type => 'boolean',
                optional => 1,
                default => 0,
                description => 'Validate the plan and print results only.',
            },
        },
    },
    returns => { type => 'string' },
    code => sub {
        my ($param) = @_;

        my $plan;
        eval { $plan = decode_json($param->{plan}) };
        die "plan is not valid JSON: $@" if $@;
        die "plan must be a JSON object\n" if ref($plan) ne 'HASH';

        my $rpcenv = PVE::RPCEnvironment::get();
        my $authuser = $rpcenv->get_user();

        my $worker = sub {
            my $upid = shift;

            my $tmp = "/tmp/hotclone-plan-$upid.json";
            PVE::Tools::file_set_contents($tmp, encode_json($plan));

            # A job that shares a VMID with a running or earlier job waits in
            # this task; the task log shows what it is waiting for.
            my $cmd = [
                $HOTCLONE_BIN, 'clone', '--plan', $tmp, '--json',
                '--owner', $authuser, '--task', $upid,
            ];
            push @$cmd, '--mode', $param->{mode} if $param->{mode};
            push @$cmd, '--dry-run' if $param->{dry_run};

            eval {
                run_command(
                    $cmd,
                    outfunc => sub { print shift() . "\n"; },
                    errfunc => sub { print STDERR shift() . "\n"; },
                );
            };
            my $err = $@;
            unlink $tmp;
            die $err if $err;

            return;
        };

        return $rpcenv->fork_worker('hotcloneclone', undef, $authuser, $worker);
    },
});

__PACKAGE__->register_method({
    name => 'cleanup',
    path => 'cleanup/{vmid}',
    method => 'DELETE',
    permissions => { user => 'all' },
    description => 'Stop and destroy a cloned VM.',
    parameters => {
        additionalProperties => 0,
        properties => {
            node => get_standard_option('pve-node'),
            vmid => get_standard_option('pve-vmid'),
            force => {
                type => 'boolean',
                optional => 1,
                default => 0,
                description => 'Continue after errors.',
            },
        },
    },
    returns => { type => 'string' },
    code => sub {
        my ($param) = @_;

        my $rpcenv = PVE::RPCEnvironment::get();
        my $authuser = $rpcenv->get_user();

        my $worker = sub {
            my $upid = shift;

            my $cmd = [
                $HOTCLONE_BIN, 'cleanup', '--vmid', $param->{vmid}, '--json',
                '--owner', $authuser, '--task', $upid,
            ];
            push @$cmd, '--force' if $param->{force};

            run_command(
                $cmd,
                outfunc => sub { print shift() . "\n"; },
                errfunc => sub { print STDERR shift() . "\n"; },
            );

            return;
        };

        return $rpcenv->fork_worker('hotclonecleanup', $param->{vmid}, $authuser, $worker);
    },
});

__PACKAGE__->register_method({
    name => 'normalize',
    path => 'normalize/{vmid}',
    method => 'POST',
    permissions => { user => 'all' },
    description => 'Move a clone left on temporary overlays onto its LVM volumes.',
    parameters => {
        additionalProperties => 0,
        properties => {
            node => get_standard_option('pve-node'),
            vmid => get_standard_option('pve-vmid'),
        },
    },
    returns => { type => 'string' },
    code => sub {
        my ($param) = @_;

        my $rpcenv = PVE::RPCEnvironment::get();
        my $authuser = $rpcenv->get_user();

        my $worker = sub {
            my $upid = shift;

            run_command(
                [
                    $HOTCLONE_BIN, 'normalize', '--vmid', $param->{vmid}, '--json',
                    '--owner', $authuser, '--task', $upid,
                ],
                outfunc => sub { print shift() . "\n"; },
                errfunc => sub { print STDERR shift() . "\n"; },
            );

            return;
        };

        return $rpcenv->fork_worker('hotclonenormalize', $param->{vmid}, $authuser, $worker);
    },
});

1;
