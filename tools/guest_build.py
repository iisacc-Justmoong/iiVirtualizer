#!/usr/bin/env python3
"""Boot an owned build VM, validate native build events, and recover artifacts."""
import argparse
import base64
import codecs
from contextlib import ExitStack
import ctypes
from datetime import datetime,timezone
import hashlib
import json
import os
from pathlib import Path,PurePosixPath,PureWindowsPath
import re
import socket
import struct
import subprocess
import sys
import time
from prepare_os_guests import generated_path
from stream_writeback import WritebackState, create_writeback_policy, record_write, finish_writes
from test_isolation import (TestInterrupted, install_interrupt_handlers,
                            protect_cleanup_from_interrupts, require_test_container)
from windows_native_proof import pe_architecture

ROOT=Path(__file__).resolve().parents[1]
MAX_BUILD_LOG_BYTES=32*1024*1024

def artifact_path(root,name):
    path=PurePosixPath(name)
    if path.is_absolute() or not path.parts or any(x in ['..','.'] for x in path.parts) or '\\' in name or ':' in name:
        raise ValueError('Unsafe artifact path')
    destination=root.joinpath(*path.parts)
    if root.resolve() not in destination.resolve().parents:raise ValueError('Artifact escaped output')
    return destination

def verify_elf(path, architecture):
    """Check a recovered Linux executable's ELF64 header and target machine.

    The caller owns the artifact and its lifetime. Only the header is read;
    this does not execute the file or prove its complete contents are valid.
    Unsupported architectures, truncated input, and inconsistent header fields
    fail explicitly before a success result can be produced.
    """
    machine = {'aarch64': 183, 'x86_64': 62}.get(architecture)
    if machine is None:
        raise ValueError('Unsupported Linux ELF architecture')
    with Path(path).open('rb') as artifact:
        header = artifact.read(64)
    if len(header) != 64 or header[:7] != b'\x7fELF\x02\x01\x01':
        raise ValueError('Expected a 64-bit little-endian ELF artifact')
    kind, actual_machine, version = struct.unpack_from('<HHI', header, 16)
    header_size = struct.unpack_from('<H', header, 52)[0]
    if kind not in (2, 3) or actual_machine != machine or version != 1 or header_size != 64:
        raise ValueError('Unexpected ELF executable header or machine')

def verify_pe(path):
    """Check a recovered x86-64 PE without loading its body into memory.

    The caller owns the artifact. The shared PE reader checks bounded headers
    and rejects truncated input; this does not execute or fully validate it.
    """
    if pe_architecture(path) != 'x86_64':
        raise ValueError('Unexpected PE machine')

def validate_windows_reuse(vm, *, require_direct_io=False):
    """Reject reused VMs that do not match the isolated Windows build profile."""
    if (vm.get('state')!='stopped' or vm.get('architecture')!='x86_64' or
            vm.get('boot_mode')!='disk' or vm.get('guest_channel')!='serial' or
            vm.get('network') is not False or not vm.get('payload_iso')):
        raise ValueError('Reused Windows VM does not match the isolated build profile')
    if vm.get('boot_iso') and not vm.get('boot_disk_first'):
        raise ValueError('Reused Windows installer VMs must prefer the installed disk')
    if require_direct_io and not vm.get('direct_io'):
        raise ValueError('Reused Windows VM must retain direct I/O')
    # Check the saved VM itself: CLI defaults do not constrain a reused VM.
    check_windows_resources(vm.get('cpus'),vm.get('memory_mib'),vm.get('disk_mib'))


def validate_shutdown_environment(environment):
    """Validate an explicit, bounded child environment without reading the host."""
    if not isinstance(environment,dict) or len(environment)>32:
        raise ValueError('Invalid shutdown environment')
    seen=set()
    for name,value in environment.items():
        if (not isinstance(name,str) or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,127}',name) or
                name.lower() in seen or not isinstance(value,str) or '\0' in value or
                len(value.encode('utf-8'))>4096):
            raise ValueError('Invalid shutdown environment entry')
        seen.add(name.lower())
    return dict(environment)


def validate_windows_shutdown(job, vm):
    """Check opt-in guest shutdown authority against the caller's VM snapshot.

    The job and VM are supplied data; this function executes no command. A
    malformed request or a UUID mismatch fails before the VM can be started.
    """
    if 'shutdown' not in job:
        return False
    spec=job['shutdown']
    if not isinstance(spec,dict) or not {'uuid','argv'}<=set(spec) or set(spec)-{'uuid','argv','environment'}:
        raise ValueError('Invalid Windows shutdown fields')
    if 'environment' in spec:validate_shutdown_environment(spec['environment'])
    identity=spec['uuid']
    arguments=spec['argv']
    if (not isinstance(identity,str) or not re.fullmatch(r'[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}',identity) or
            identity!=vm.get('uuid') or not isinstance(arguments,list) or not 1<=len(arguments)<=16 or
            any(not isinstance(value,str) or not value or len(value)>4096 or '\0' in value for value in arguments) or
            not PureWindowsPath(arguments[0]).is_absolute()):
        raise ValueError('Invalid or foreign Windows shutdown authority')
    return True


def request_windows_shutdown(vm, timeout, expected_job=None):
    """Request a UUID-bound shutdown and require its exact bounded reply.

    The caller owns the VM and subsequently verifies its stopped state. The
    acknowledgement only confirms the guest accepted the request; it does not
    establish that the operating system actually powered off.
    """
    identity=vm['uuid']
    with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as channel:
        channel.settimeout(timeout)
        channel.connect(str(Path(vm['directory'])/'agent.sock'))
        channel.sendall(('IIV1 '+identity+' shutdown\n').encode('ascii'))
        response=bytearray();received=0;events=0
        expected=('IIV1 '+identity+' STOPPING').encode('ascii')
        while True:
            chunk=channel.recv(4096)
            if not chunk:raise RuntimeError('Guest shutdown channel closed before acknowledgement')
            response.extend(chunk);received+=len(chunk)
            if received>32768:raise ValueError('Guest shutdown acknowledgement exceeds bound')
            while b'\n' in response:
                line,_,tail=response.partition(b'\n');response=bytearray(tail)
                if line==expected:return
                # A failed step can send its final event after the event reader
                # closes. It belongs to this job but does not grant authority.
                if expected_job and line.startswith(b'IIVB1 '):
                    try:event=json.loads(line[6:])
                    except (ValueError,UnicodeDecodeError) as error:
                        raise ValueError('Invalid pending guest build event') from error
                    if not isinstance(event,dict) or event.get('job')!=expected_job or event.get('kind') not in ('failed','error'):
                        raise ValueError('Foreign or unexpected pending guest build event')
                    events+=1
                    if events>16:raise ValueError('Too many pending guest build events')
                    continue
                raise ValueError('Guest shutdown acknowledgement or UUID mismatch; record prefix hex: '+bytes(line[:48]).hex())


def wait_for_guest_shutdown(describe, identity, timeout, monotonic, sleep):
    """Observe the same VM without sending another power request.

    The caller injects the owned runtime and clock. A matching stopped snapshot
    proves observation only; timeout returns None and a changed identity fails.
    """
    deadline=monotonic()+timeout
    while True:
        try:vm=describe('describe')
        except RuntimeError:vm=None  # QMP may close before its owner exits.
        if vm is not None:
            if vm.get('uuid')!=identity:raise ValueError('VM identity changed during shutdown observation')
            if vm.get('state')=='stopped':return vm
            if vm.get('state') not in ('running','paused'):
                raise ValueError('Unexpected VM state during shutdown observation')
        remaining=deadline-monotonic()
        if remaining<=0:return None
        sleep(min(1,remaining))


def validate_reuse_resources(vm, *, cpus=None, memory_mib=None, disk_mib=None):
    """Require each explicit resource to match the caller-owned VM snapshot.

    A reused instance is not resized by this operation. Missing, non-integer,
    or different stored values fail before payload replacement or VM start.
    Omitted requirements retain the existing compatibility behavior.
    """
    for key, expected in (('cpus',cpus),('memory_mib',memory_mib),('disk_mib',disk_mib)):
        if expected is not None and (type(expected) is not int or expected<1 or
                                     type(vm.get(key)) is not int or vm[key]!=expected):
            raise ValueError('Reused VM resource does not match requested '+key)


def validate_resource_plan(plan, *, cpus=None, memory_mib=None):
    """Require explicit vCPU and memory settings in one QEMU plan snapshot.

    The caller owns the plan. Missing, duplicate, or changed options fail;
    this point-in-time check does not lock a later VM lifecycle operation.
    """
    if not isinstance(plan,list) or any(not isinstance(item,str) for item in plan):
        raise ValueError('Invalid VM resource plan')
    for option, expected in (('-smp',cpus),('-m',memory_mib)):
        if expected is None: continue
        if (type(expected) is not int or expected<1 or plan.count(option)!=1 or
                plan.index(option)+1>=len(plan) or plan[plan.index(option)+1]!=str(expected)):
            raise ValueError('VM resource plan does not match requested '+option)


def validate_free_page_reporting(plan, requested):
    """Require the requested reporting device exactly once in a QEMU plan.

    The caller owns the plan and this function performs no I/O. An unrequested
    or differently configured balloon is rejected rather than silently changing
    the guest's memory-device policy.
    """
    if (type(requested) is not bool or not isinstance(plan,list) or
            any(not isinstance(item,str) for item in plan)):
        raise ValueError('Invalid free-page reporting plan')
    devices=[plan[index+1] for index,item in enumerate(plan)
             if item=='-device' and index+1<len(plan) and
             plan[index+1].split(',',1)[0]=='virtio-balloon-pci']
    expected=['virtio-balloon-pci,free-page-reporting=on'] if requested else []
    if devices!=expected:raise ValueError('QEMU plan does not match the free-page reporting policy')


def verify_offline_plan(plan, *, free_page_reporting=False):
    """Require a QEMU plan with no default or separately configured guest NIC.

    The caller supplies the plan immediately before execution. Reject missing,
    ambiguous or network-enabled options instead of inferring offline status
    merely from the enclosing container's network namespace.
    """
    if (not isinstance(plan,list) or any(not isinstance(item,str) for item in plan) or
            plan.count('-nodefaults')!=1 or
            plan.count('-nic')!=1 or plan.index('-nic')+1>=len(plan) or
            plan[plan.index('-nic')+1]!='none' or any(
                item in ('-net','-netdev') or item.startswith(('-net=','-netdev=','-nic=','-device=')) for item in plan)):
        raise ValueError('Offline guest network plan must disable all NIC backends')
    # These are exactly the non-network device models emitted by the current
    # iiVirtualizer QEMU adapter. An unknown device is rejected so a future
    # adapter change cannot silently introduce a NIC into an offline guest.
    allowed={'tpm-tis-device','tpm-tis','virtio-serial-pci','virtserialport','virtio-balloon-pci',
             'ide-hd','nvme','virtio-blk-pci','qemu-xhci','usb-kbd',
             'usb-tablet','usb-storage','ide-cd','virtio-gpu-pci','VGA','ramfb'}
    for index,item in enumerate(plan):
        if item=='-device' and (index+1>=len(plan) or plan[index+1].split(',',1)[0] not in allowed):
            raise ValueError('Offline guest network plan contains an unrecognized device')
    validate_free_page_reporting(plan,free_page_reporting)


def check_container_memory(guest_mib, meminfo, cgroup_limit, *, max_container_mib=None, swap_limit=None):
    """Check guest headroom and, when explicitly requested, bounded zero-swap cgroup memory.

    The caller supplies snapshots of cgroup files and host memory; no ambient
    resource is read here. A finite cgroup limit must leave 512 MiB beyond the
    guest and cannot exceed the caller's selected cap. This does not establish
    network, mount, CPU or I/O isolation, or independently monitor the host.
    """
    match=re.search(r'^MemTotal:\s+(\d+)\s+kB\s*$',meminfo,re.MULTILINE)
    required=(guest_mib+512)*1024**2
    if not match or int(match.group(1))*1024<required:
        raise ValueError('The container host must leave at least 512 MiB beyond guest memory')
    if cgroup_limit!='max' and (not isinstance(cgroup_limit,str) or not cgroup_limit.isdecimal() or int(cgroup_limit)<required):
        raise ValueError('The test container must leave at least 512 MiB beyond guest memory')
    if max_container_mib is not None:
        if (type(max_container_mib) is not int or not 1<=max_container_mib<=12288 or
                not isinstance(cgroup_limit,str) or not cgroup_limit.isascii() or
                not cgroup_limit.isdecimal() or int(cgroup_limit)>max_container_mib*1024**2 or
                swap_limit!='0'):
            raise ValueError('The test container requires bounded memory and disabled swap')

def check_windows_resources(cpus, memory_mib, disk_mib):
    """Enforce the isolated test range; OS and workloads may require more."""
    if (any(isinstance(value,bool) or not isinstance(value,int) for value in (cpus,memory_mib,disk_mib)) or
            not 1<=cpus<=4 or not 1024<=memory_mib<=8192 or not 32768<=disk_mib<=98304):
        raise ValueError('VM resource limits are outside the test profile')

def validate_expected_io(vm, requested):
    """Require an explicit I/O policy to match the persisted VM setting.

    No request keeps the legacy behavior. The caller owns the VM description;
    malformed or absent stored values never satisfy an explicit requirement.
    """
    if requested is None:
        return
    if requested not in ('direct', 'buffered'):
        raise ValueError('Invalid expected disk I/O mode')
    expected = requested == 'direct'
    if vm.get('direct_io') is not expected:
        raise ValueError('Stored VM disk I/O mode does not match the requested mode')

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--guest',choices=['linux','windows'],required=True)
    parser.add_argument('--runtime',type=Path,default=ROOT/'build/iivirtualizer')
    parser.add_argument('--qemu',type=Path,required=True)
    parser.add_argument('--root',type=Path,default=ROOT/'resources/gb')
    parser.add_argument('--id',required=True)
    parser.add_argument('--job',type=Path,required=True)
    parser.add_argument('--image',type=Path)
    parser.add_argument('--boot-iso',type=Path)
    parser.add_argument('--payload-iso',type=Path)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--timeout',type=int,default=5400)
    parser.add_argument('--startup-timeout',type=int,default=30)
    parser.add_argument('--control-timeout',type=int,default=5)
    parser.add_argument('--reuse',action='store_true')
    parser.add_argument('--clone-base',action='store_true')
    parser.add_argument('--offline-guest',action='store_true',
                        help='Require the guest VM itself to have no network device')
    parser.add_argument('--cpus',type=int,help='Guest vCPU count; on reuse require the stored value')
    parser.add_argument('--memory-mib',type=int,help='Guest memory in MiB; on reuse require the stored value')
    parser.add_argument('--disk-mib',type=int,help='Guest disk in MiB; on reuse require the stored value')
    parser.add_argument('--require-resource-match',action='store_true',
                        help='Require reuse and an explicit guest-memory match; older runners reject this flag')
    parser.add_argument('--media-copy-rate',type=int,default=4)
    parser.add_argument('--container-memory-limit-mib',type=int,
                        help='Require a cgroup v2 memory cap no greater than this value and disabled swap')
    io_mode=parser.add_mutually_exclusive_group()
    io_mode.add_argument('--direct-io',action='store_true',help='Require direct QEMU host file I/O for VM media')
    io_mode.add_argument('--buffered-io',action='store_true',help='Require buffered QEMU host file I/O for VM media')
    parser.add_argument('--no-force-stop',action='store_true',
                        help='Leave the owned VM running if graceful stop is not confirmed')
    parser.add_argument('--guest-shutdown-grace-seconds',type=int,default=0,
                        help='Observe an acknowledged Windows shutdown before sending a virtual power button')
    parser.add_argument('--tcg-cache-mib',type=int,default=0,help='Limit the TCG translation cache in MiB; 0 uses the QEMU default')
    parser.add_argument('--free-page-reporting',action='store_true',
                        help='Request guest reporting of unused pages on supported Linux guests')
    parser.add_argument('--stream-writeback',action='store_true',
                        help='Request writeback and advisory cache release for completed output ranges on Linux')
    parser.add_argument('--event-journal',choices=['full','indexed'],default='full',
                        help='Keep full event JSON or index events in the preserved raw stream')
    parser.add_argument('--expect-output',help='Require this text in the guest job output')
    parser.add_argument('--verify-pe',help='Require this declared artifact to be x86-64 PE')
    parser.add_argument('--verify-elf',help='Require this declared Linux artifact to have an ELF64 header for the guest architecture')
    args=parser.parse_args()
    # Older deployments that retain full journals do not need the optional
    # index helper. An indexed request fails before acquiring VM authority if
    # the helper was not deployed alongside this runner.
    if args.event_journal=='indexed':
        from build_event_journal import indexed_record
    # Only the selected Windows serial policy needs the newer helper API.
    # Reject a partial deployment before acquiring authority over a guest.
    if args.stream_writeback and args.guest=='windows':
        from stream_writeback import (open_external_log, observe_external_log,
                                      finish_external_log, close_external_log)
    require_test_container('tcg')
    writeback=(create_writeback_policy(sys.platform,os.sysconf,getattr(os,'posix_fadvise',None),
               getattr(os,'POSIX_FADV_DONTNEED',None),ctypes.CDLL,ctypes.get_errno,os.strerror)
               if args.stream_writeback else None)
    if args.free_page_reporting and args.guest!='linux':
        raise ValueError('Free-page reporting is currently supported only for Linux build guests')
    if args.require_resource_match and (not args.reuse or args.memory_mib is None):
        raise ValueError('Resource matching requires reuse and an explicit guest memory')
    # Preserve the historical per-OS creation profiles while allowing each
    # explicitly supplied resource to reach the actual VM create operation.
    defaults=(2,4096,49152) if args.guest=='windows' else (3,3072,16384)
    cpus=args.cpus if args.cpus is not None else defaults[0]
    memory_mib=args.memory_mib if args.memory_mib is not None else defaults[1]
    disk_mib=args.disk_mib if args.disk_mib is not None else defaults[2]
    install_interrupt_handlers()
    if sorted(Path('/sys/class/net').iterdir(),key=lambda p:p.name)!=[Path('/sys/class/net/lo')]:
        raise RuntimeError('The VM test container must have no network')
    if args.guest=='windows':check_windows_resources(cpus,memory_mib,disk_mib)
    if not 1<=args.media_copy_rate<=16:raise ValueError('Test media copy rate must be 1..16 MiB/s')
    if not 0<=args.tcg_cache_mib<=1024:raise ValueError('TCG cache must be 0..1024 MiB')
    if not 0<=args.guest_shutdown_grace_seconds<=300:raise ValueError('Guest shutdown observation must be 0..300 seconds')
    if args.container_memory_limit_mib is not None and not 1<=args.container_memory_limit_mib<=12288:
        raise ValueError('Container memory cap must be 1..12288 MiB')
    output=generated_path(args.output);root=generated_path(args.root)
    if output.exists():
        raise ValueError('Choose a fresh evidence directory beneath resources/')
    output.mkdir(parents=True);(output/'artifacts').mkdir();job=json.loads(args.job.read_text())
    if args.verify_pe and args.verify_pe not in job['artifacts']:
        raise ValueError('The PE artifact must be declared by the job')
    if args.verify_elf and (args.guest != 'linux' or args.verify_elf not in job['artifacts']):
        raise ValueError('The ELF artifact must be declared by a Linux job')
    commands=[]
    architecture='x86_64' if args.guest=='windows' else json.loads(args.image.read_text())['architecture']
    def run(command,*options):
        argv=[str(args.runtime.resolve()),command,args.id,'--root',str(root),
              '--qemu-'+architecture,str(args.qemu.resolve()),'--startup-timeout',str(args.startup_timeout),
              '--control-timeout',str(args.control_timeout),
              *(['--tcg-cache-mib',str(args.tcg_cache_mib)] if args.tcg_cache_mib else []),*map(str,options)]
        if args.free_page_reporting:argv.append('--free-page-reporting')
        done=subprocess.run(argv,capture_output=True,text=True,timeout=7200 if command=='create' else 3600)
        commands.append({'argv':argv,'returncode':done.returncode,'stdout':done.stdout,'stderr':done.stderr})
        (output/'commands.json').write_text(json.dumps(commands,indent=2)+'\n')
        if done.returncode:raise RuntimeError(done.stderr)
        return json.loads(done.stdout)
    if args.reuse:
        vm=run('describe')
        if vm['state']!='stopped':raise ValueError('Only a stopped VM can be reused')
        validate_reuse_resources(vm,cpus=args.cpus,memory_mib=args.memory_mib,disk_mib=args.disk_mib)
        if args.guest=='windows':validate_windows_reuse(vm,require_direct_io=args.direct_io)
        elif args.direct_io and not vm.get('direct_io'):
            raise ValueError('Reused VM must retain direct I/O')
        if args.offline_guest and vm.get('network') is not False:
            raise ValueError('Offline guest requires a VM without network')
    elif args.guest=='windows':
        if not args.boot_iso or not args.payload_iso:
            raise ValueError('A new Windows VM requires installer and payload ISOs')
        vm=run('create','--arch','x86_64','--accel','tcg','--boot','disk','--boot-iso',args.boot_iso.resolve(),
               '--payload-iso',args.payload_iso.resolve(),'--disk-bus','sata','--guest-channel','serial',
               '--graphics','vga','--allow-reboot','--boot-disk-first','--cpus',str(cpus),
               '--memory',str(memory_mib),'--disk',str(disk_mib),
               '--media-copy-rate',str(args.media_copy_rate),*(['--direct-io'] if args.direct_io else []))
    else:
        image=json.loads(args.image.read_text())
        vm=run('create','--arch',architecture,'--accel','tcg','--kernel',image['kernel'],'--initramfs',image['initramfs'],
               '--base-disk',image['base_disk'],'--kernel-args',image['kernel_command_line'],
               '--cpus',str(cpus),'--memory',str(memory_mib),'--disk',str(disk_mib),
               *([] if args.offline_guest else ['--network']),
               *(['--payload-iso',str(args.payload_iso.resolve()),'--media-copy-rate',str(args.media_copy_rate)] if args.payload_iso else []),
               *(['--direct-io'] if args.direct_io else []),*(['--clone-base'] if args.clone_base else []))
    if not args.reuse:
        validate_reuse_resources(vm,cpus=cpus,memory_mib=memory_mib,disk_mib=disk_mib)
    expected_io='direct' if args.direct_io else 'buffered' if args.buffered_io else None
    validate_expected_io(vm,expected_io)
    windows_shutdown=validate_windows_shutdown(job,vm) if args.guest=='windows' else False
    if args.guest_shutdown_grace_seconds and not windows_shutdown:
        raise ValueError('Guest shutdown observation requires explicit Windows shutdown authority')
    memory_limit=Path('/sys/fs/cgroup/memory.max')
    swap_limit=Path('/sys/fs/cgroup/memory.swap.max')
    check_container_memory(vm['memory_mib'],Path('/proc/meminfo').read_text(),
                           memory_limit.read_text().strip() if memory_limit.exists() else 'max',
                           max_container_mib=args.container_memory_limit_mib,
                           swap_limit=swap_limit.read_text().strip() if args.container_memory_limit_mib is not None and swap_limit.exists() else None)
    plan=run('plan');(output/'plan.json').write_text(json.dumps(plan,indent=2)+'\n')
    selected_accelerator=plan[plan.index('-accel')+1]
    expected_accelerator='tcg'+(f',tb-size={args.tcg_cache_mib}' if args.tcg_cache_mib else '')
    if selected_accelerator!=expected_accelerator:raise ValueError('Test VM must select the requested TCG configuration')
    validate_resource_plan(plan,cpus=args.cpus if args.reuse else cpus,
                           memory_mib=args.memory_mib if args.reuse else memory_mib)
    selected_accelerator='tcg'
    if args.guest=='windows' or args.offline_guest:
        verify_offline_plan(plan,free_page_reporting=args.free_page_reporting)
    else:
        validate_free_page_reporting(plan,args.free_page_reporting)
    if args.reuse and args.payload_iso:
        vm=run('set-payload','--payload-iso',args.payload_iso.resolve())
        validate_reuse_resources(vm,cpus=args.cpus,memory_mib=args.memory_mib,disk_mib=args.disk_mib)
        validate_expected_io(vm,expected_io)
        if windows_shutdown:validate_windows_shutdown(job,vm)
        if args.offline_guest and vm.get('network') is not False:
            raise ValueError('Offline guest network changed while replacing its payload')
    began=time.monotonic();completed=False;started=False;forced=False;vm_started=False;exits={};files={};artifacts={}
    serial_writeback_evidence=None
    log_size=0;expected_seen=False;expected_tail=''
    decoder=codecs.getincrementaldecoder('utf-8')(errors='replace') if args.expect_output else None
    # The journal belongs to this job, not the VM. Line buffering preserves
    # each event before the next receive without retaining all transferred
    # artifact bytes in the controller's memory.
    journal_name='events.index.jsonl' if args.event_journal=='indexed' else 'events.jsonl'
    events=(output/journal_name).open('w',encoding='utf-8',buffering=1)
    events_writeback=WritebackState() if writeback else None
    log_writeback=WritebackState() if writeback else None
    try:
        build_log=(output/'build.log').open('wb')
    except BaseException:
        events.close()
        raise
    try:
        vm=run('start');vm_started=True
        if windows_shutdown:validate_windows_shutdown(job,vm)
        with ExitStack() as resources:
            # QEMU serial logging and the runner's raw stream are distinct
            # files. Borrow only the verified log in this owned VM directory;
            # closing these observer descriptors never closes QEMU's writer.
            serial_log=None
            if writeback and args.guest=='windows' and vm.get('guest_channel')=='serial':
                serial_log=open_external_log(vm['directory'])
                resources.callback(close_external_log,serial_log)
            channel=resources.enter_context(socket.socket(socket.AF_UNIX,socket.SOCK_STREAM))
            stream=resources.enter_context((output/'stream.bin').open('wb'))
            stream_writeback=WritebackState() if writeback else None
            channel.settimeout(2)
            channel.connect(str(Path(vm['directory'])/'agent.sock'))
            buffer=bytearray();buffer_offset=0;last_progress=0
            console_received=0;last_console_observation=time.monotonic()
            while time.monotonic()-began<args.timeout and not completed:
                try:
                    chunk=channel.recv(65536)
                    if not chunk:raise RuntimeError('Build channel closed before completion')
                    accepted=stream.write(chunk)
                    if accepted!=len(chunk):raise OSError('Incomplete raw build stream write')
                    stream.flush()
                    record_write(stream_writeback,stream,writeback,accepted);buffer.extend(chunk)
                    console_received+=len(chunk)
                except socket.timeout:
                    if serial_log is not None:
                        observe_external_log(serial_log,writeback)
                        last_console_observation=time.monotonic();console_received=0
                    continue
                if serial_log is not None and (console_received>=1024*1024 or
                                               time.monotonic()-last_console_observation>=1):
                    observe_external_log(serial_log,writeback)
                    last_console_observation=time.monotonic();console_received=0
                while b'\n' in buffer:
                    line,_,remaining=buffer.partition(b'\n');buffer=bytearray(remaining)
                    line_offset=buffer_offset;buffer_offset+=len(line)+1
                    at=line.find(b'IIVB1 ')
                    if at<0:continue
                    if len(line)-at>32768:raise ValueError('Oversized build event')
                    event=json.loads(line[at+6:])
                    row=(indexed_record(bytes(line[at:]),line_offset+at) if args.event_journal=='indexed'
                         else json.dumps(event)+'\n')
                    accepted=events.write(row)
                    if accepted!=len(row):raise OSError('Incomplete event journal write')
                    record_write(events_writeback,events,writeback,len(row[:accepted].encode('utf-8')))
                    if event.get('job')!=job['job']:raise ValueError('Build job identity mismatch')
                    kind=event['kind']
                    if kind=='started':
                        if started:raise ValueError('Guest restarted the build job')
                        if event['os'].lower()!=args.guest or event['architecture']!=architecture:raise ValueError('Guest OS/architecture mismatch')
                        started=True
                    elif not started:raise ValueError('Build events arrived before guest identity')
                    elif kind=='log':
                        data=base64.b64decode(event['data'],validate=True)
                        accepted=build_log.write(data);record_write(log_writeback,build_log,writeback,accepted);log_size+=len(data)
                        if log_size>MAX_BUILD_LOG_BYTES:raise ValueError('Guest build log exceeds 32 MiB')
                        if decoder and not expected_seen:
                            # The decoder preserves split UTF-8 characters;
                            # only a possible marker prefix crosses events.
                            text=expected_tail+decoder.decode(data)
                            expected_seen=args.expect_output in text
                            expected_tail=text[-(len(args.expect_output)-1):] if not expected_seen and len(args.expect_output)>1 else ''
                    elif kind=='exit':
                        index=event['index']
                        if index in exits or event['code']!=0 or event['reason']!=0:raise ValueError('Guest build step failed')
                        exits[index]=True
                    elif kind in ['failed','error']:raise RuntimeError('Guest build failed: '+str(event))
                    elif kind=='artifact':
                        name=event['path']
                        if name not in job['artifacts'] or name in files or not 0<=event['size']<=32*1024*1024:raise ValueError('Invalid artifact declaration')
                        path=artifact_path(output/'artifacts',name);path.parent.mkdir(parents=True,exist_ok=True)
                        files[name]={'stream':path.open('xb'),'size':event['size'],'offset':0,'sha256':hashlib.sha256(),
                                     'writeback':WritebackState() if writeback else None}
                    elif kind=='chunk':
                        state=files[event['path']];data=base64.b64decode(event['data'],validate=True)
                        if event['offset']!=state['offset'] or len(data)>8192 or state['offset']+len(data)>state['size']:raise ValueError('Artifact chunk bounds mismatch')
                        accepted=state['stream'].write(data)
                        record_write(state['writeback'],state['stream'],writeback,accepted)
                        state['sha256'].update(data);state['offset']+=len(data)
                    elif kind=='artifact-end':
                        name=event['path'];state=files[name]
                        if state['offset']!=state['size'] or event['size']!=state['size']:raise ValueError('Truncated artifact')
                        finish_writes(state['writeback'],state['stream'],writeback)
                        state['stream'].close();artifacts[name]={'size':state['size'],'sha256':state['sha256'].hexdigest()}
                    elif kind=='complete':
                        if set(exits)!=set(range(len(job['steps']))) or event['steps']!=len(job['steps']) or set(artifacts)!=set(job['artifacts']):raise ValueError('Incomplete native build proof')
                        if decoder and not expected_seen:
                            expected_seen=args.expect_output in expected_tail+decoder.decode(b'',final=True)
                            if not expected_seen:raise ValueError('Expected guest output was not observed')
                        completed=True
                    # Rewriting status for every 8 KiB artifact chunk causes
                    # excessive small I/O; lifecycle changes remain immediate.
                    if kind not in ('log','chunk') or time.monotonic()-last_progress>5:
                        (output/'progress.json').write_text(json.dumps({'seconds':round(time.monotonic()-began,1),'event':{k:v for k,v in event.items() if k!='data'}},indent=2)+'\n');last_progress=time.monotonic()
                if len(buffer)>65536:raise ValueError('Unbounded build channel line')
            if completed:
                finish_writes(stream_writeback,stream,writeback)
                if serial_log is not None:
                    finish_external_log(serial_log,writeback)
                    # These count observed and advised bytes, not pages the
                    # OS actually reclaimed or storage durability.
                    serial_writeback_evidence={'observed_bytes':serial_log.state.written,
                                               'advised_bytes':serial_log.state.next_offset}
        if not completed:raise TimeoutError('Guest native build timed out')
        finish_writes(events_writeback,events,writeback)
        finish_writes(log_writeback,build_log,writeback)
        if args.verify_pe:
            verify_pe(artifact_path(output/'artifacts',args.verify_pe))
        if args.verify_elf:
            verify_elf(artifact_path(output/'artifacts',args.verify_elf),architecture)
        lifecycle=[run('pause'),run('resume'),run('describe')]
        if [row['state'] for row in lifecycle]!=['paused','running','running']:raise ValueError('VM lifecycle verification failed')
        result={'passed':True,'guest':args.guest,'architecture':architecture,'accelerator':selected_accelerator,'job':job['job'],'uuid':vm['uuid'],
                'seconds':round(time.monotonic()-began,3),'recorded_at':datetime.now(timezone.utc).isoformat(),
                'artifacts':artifacts,'expected_output_verified':bool(args.expect_output),
                'verified_pe':args.verify_pe,'verified_elf':args.verify_elf,'steps':len(exits),'instance':vm,'lifecycle':lifecycle}
        if serial_writeback_evidence is not None:result['serial_console_writeback']=serial_writeback_evidence
        if args.event_journal=='indexed':result['event_journal']='indexed'
    finally:
        interrupted=isinstance(sys.exc_info()[1],(TestInterrupted,KeyboardInterrupt))
        protect_cleanup_from_interrupts()
        try:
            for state in files.values():state['stream'].close()
        finally:
            try:
                build_log.close()
            finally:
                try:
                    events.close()
                finally:
                    # A full or failed journal must not prevent the owned VM's
                    # existing stop/forced-stop cleanup from being attempted.
                    shutdown_acknowledged=False;shutdown_error=None;shutdown_without_power_button=False
                    if windows_shutdown and vm_started:
                        try:
                            request_windows_shutdown(vm,args.control_timeout,job['job'])
                            shutdown_acknowledged=True
                        except (OSError,ValueError,RuntimeError) as error:
                            shutdown_error=str(error)
                    stopped=None
                    if windows_shutdown and shutdown_acknowledged and args.guest_shutdown_grace_seconds:
                        stopped=wait_for_guest_shutdown(run,vm['uuid'],args.guest_shutdown_grace_seconds,
                                                        time.monotonic,time.sleep)
                        shutdown_without_power_button=stopped is not None
                    try:
                        if stopped is None:stopped=run('stop','--timeout','30' if interrupted else '300')
                    except RuntimeError as error:
                        if args.no_force_stop:
                            # A timeout is not proof that the VM is still
                            # running. Re-observe it before deciding whether
                            # the caller must retain ownership for diagnosis.
                            try:observed=run('describe')
                            except RuntimeError:observed={'state':'unknown'}
                            if observed.get('state')=='stopped':
                                stopped=observed
                            else:
                                observed['forced_stop']=False
                                observed['guest_shutdown_acknowledged']=shutdown_acknowledged
                                observed['guest_shutdown_error']=shutdown_error
                                (output/'stop-unconfirmed.json').write_text(json.dumps(observed,indent=2)+'\n')
                                raise RuntimeError('Guest stop was not confirmed; force was not requested') from error
                        else:
                            forced=True
                            stopped=run('stop','--force')
                    stopped['forced_stop']=forced
                    if windows_shutdown:
                        stopped['guest_shutdown_acknowledged']=shutdown_acknowledged
                        stopped['guest_shutdown_error']=shutdown_error
                        stopped['guest_shutdown_without_power_button']=shutdown_without_power_button
                    (output/'stopped.json').write_text(json.dumps(stopped,indent=2)+'\n')
    result['forced_stop']=forced
    if windows_shutdown:
        result['guest_shutdown_acknowledged']=shutdown_acknowledged
        result['guest_shutdown_error']=shutdown_error
        result['guest_shutdown_without_power_button']=shutdown_without_power_button
    (output/'result.json').write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result,indent=2))

if __name__=='__main__':main()
