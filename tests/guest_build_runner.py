#!/usr/bin/env python3
"""Check Windows build VM reuse isolation without starting a virtual machine."""
from pathlib import Path
import base64
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import tracemalloc
import types

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
from guest_build import check_container_memory, check_windows_resources, validate_windows_reuse, verify_elf
import guest_build
from unittest.mock import patch

# A requested I/O policy must match the stopped instance, while old calls that
# omit a policy retain their previous behavior. A missing or malformed stored
# policy cannot be mistaken for an explicitly requested buffered instance.
guest_build.validate_expected_io({'direct_io': True}, 'direct')
guest_build.validate_expected_io({'direct_io': False}, 'buffered')
guest_build.validate_expected_io({}, None)
for vm, requested in (({'direct_io': True}, 'buffered'), ({'direct_io': False}, 'direct'),
                      ({}, 'buffered'), ({'direct_io': 'false'}, 'buffered'), ({}, 'invalid')):
    try:guest_build.validate_expected_io(vm, requested)
    except ValueError:pass
    else:raise AssertionError('Mismatched or invalid I/O mode accepted')

# A Windows build can explicitly delegate a shutdown command to its guest
# worker. The host must bind that authority to the recorded VM and accept only
# the complete matching acknowledgement; unrelated serial data is not proof.
shutdown_uuid='1c9b07bc-5380-4b59-bb89-28d451f7ef38'
shutdown_job={'shutdown':{'uuid':shutdown_uuid,'argv':['C:/Windows/System32/shutdown.exe','/s','/t','0']}}
shutdown_vm={'uuid':shutdown_uuid,'directory':'/owned/vm'}
assert guest_build.validate_windows_shutdown(shutdown_job,shutdown_vm) is True
assert guest_build.validate_windows_shutdown({},shutdown_vm) is False
shutdown_with_environment={'shutdown':{**shutdown_job['shutdown'],'environment':{'SystemRoot':'C:\\Windows','PATH':'C:\\Windows\\System32'}}}
assert guest_build.validate_windows_shutdown(shutdown_with_environment,shutdown_vm) is True
for invalid in (
    {'uuid':'00000000-0000-4000-8000-000000000000','argv':['C:/Windows/System32/shutdown.exe']},
    {'uuid':shutdown_uuid,'argv':['relative.exe']},
    {'uuid':shutdown_uuid,'argv':['C:/Windows/System32/shutdown.exe','bad\0arg']},
    {'uuid':shutdown_uuid,'argv':['C:/Windows/System32/shutdown.exe'],'environment':{'bad=key':'x'}},
    {'uuid':shutdown_uuid,'argv':['C:/Windows/System32/shutdown.exe'],'environment':{'Path':'x','PATH':'y'}},
    {'uuid':shutdown_uuid,'argv':['C:/Windows/System32/shutdown.exe'],'extra':True},
):
    try:guest_build.validate_windows_shutdown({'shutdown':invalid},shutdown_vm)
    except ValueError:pass
    else:raise AssertionError('Invalid or foreign Windows shutdown authority accepted')

class ShutdownSocket:
    def __init__(self,reply):self.reply=reply;self.sent=b'';self.timeout=None;self.path=None
    def __enter__(self):return self
    def __exit__(self,*_):pass
    def settimeout(self,value):self.timeout=value
    def connect(self,value):self.path=value
    def sendall(self,value):self.sent+=value
    def recv(self,_):
        if not self.reply:return b''
        result,self.reply=self.reply[:7],self.reply[7:]
        return result

good=ShutdownSocket(('IIV1 '+shutdown_uuid+' STOPPING\n').encode())
with patch.object(guest_build.socket,'socket',return_value=good):
    guest_build.request_windows_shutdown(shutdown_vm,10)
assert good.sent==('IIV1 '+shutdown_uuid+' shutdown\n').encode()
assert good.path=='/owned/vm/agent.sock' and good.timeout==10
# A failing step may leave its final job event buffered when the host switches
# connections. It is not an acknowledgement, but must not hide the matching
# STOPPING line that follows. Foreign and unbounded event streams remain errors.
pending_event=b'IIVB1 {"job":"owned-job","kind":"failed","step":0}\n'
after_failure=ShutdownSocket(pending_event+('IIV1 '+shutdown_uuid+' STOPPING\n').encode())
with patch.object(guest_build.socket,'socket',return_value=after_failure):
    guest_build.request_windows_shutdown(shutdown_vm,10,'owned-job')
foreign_event=ShutdownSocket(b'IIVB1 {"job":"foreign","kind":"failed"}\n')
with patch.object(guest_build.socket,'socket',return_value=foreign_event):
    try:guest_build.request_windows_shutdown(shutdown_vm,1,'owned-job')
    except (ValueError,RuntimeError):pass
    else:raise AssertionError('Foreign buffered event was accepted')
for reply in (b'IIV1 foreign STOPPING\n',b'IIV1 '+shutdown_uuid.encode()+b' STOPPING suffix\n',
              b'IIV1 '+shutdown_uuid.encode()+b' REJECTED\n',b'x'*4097):
    with patch.object(guest_build.socket,'socket',return_value=ShutdownSocket(reply)):
        try:guest_build.request_windows_shutdown(shutdown_vm,1)
        except (ValueError,RuntimeError):pass
        else:raise AssertionError('Unexpected shutdown acknowledgement accepted')

# An acknowledged request is not proof of power-off. Observe the expected VM
# for a bounded period before falling back to its virtual power button.
clock=[0];observations=[]
def observed_running_then_stopped(command):
    assert command=='describe';observations.append(clock[0])
    return {'uuid':shutdown_uuid,'state':'stopped' if clock[0]>=2 else 'running'}
def advance(seconds):clock[0]+=seconds
observed=guest_build.wait_for_guest_shutdown(observed_running_then_stopped,shutdown_uuid,5,lambda:clock[0],advance)
assert observed['state']=='stopped' and observations==[0,1,2]
clock[0]=0;attempts=[0]
def transitioning(_):
    attempts[0]+=1
    if attempts[0]==1:raise RuntimeError('QMP is closing')
    if attempts[0]==2:return {'uuid':shutdown_uuid,'state':'paused'}
    return {'uuid':shutdown_uuid,'state':'stopped'}
assert guest_build.wait_for_guest_shutdown(transitioning,shutdown_uuid,5,lambda:clock[0],advance)['state']=='stopped'
clock[0]=0
assert guest_build.wait_for_guest_shutdown(lambda _: {'uuid':shutdown_uuid,'state':'running'},
                                          shutdown_uuid,2,lambda:clock[0],advance) is None
try:guest_build.wait_for_guest_shutdown(lambda _: {'uuid':'foreign','state':'stopped'},
                                        shutdown_uuid,2,lambda:clock[0],advance)
except ValueError:pass
else:raise AssertionError('A different VM was accepted as stopped')

# A synthetic guest delivers one event per read. Completed events must be
# available before the next read, including their original payload bytes; a
# deferred in-memory event list grows with the complete artifact stream.
resources = Path(__file__).resolve().parents[1] / 'resources'
with tempfile.TemporaryDirectory(dir=resources) as directory:
    root = Path(directory)
    output = root / 'result'
    job = root / 'job.json'
    job.write_text(json.dumps({'job':'stream-fixture','steps':[], 'artifacts':['build/item.bin']}))
    image = root / 'image.json'
    image.write_text(json.dumps({'architecture':'aarch64'}))
    events = [
        {'job':'stream-fixture','kind':'started','os':'Linux','architecture':'aarch64'},
        {'job':'stream-fixture','kind':'log','data':base64.b64encode(b'hello').decode()},
        {'job':'stream-fixture','kind':'artifact','path':'build/item.bin','size':5},
        {'job':'stream-fixture','kind':'chunk','path':'build/item.bin','offset':0,
         'data':base64.b64encode(b'12345').decode()},
        {'job':'stream-fixture','kind':'artifact-end','path':'build/item.bin','size':5},
        {'job':'stream-fixture','kind':'complete','steps':0},
    ]
    class FixtureSocket:
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def settimeout(self, _): pass
        def connect(self, _): pass
        def recv(self, _):
            if self.index:
                journal = output / 'events.jsonl'
                assert journal.exists(), 'Event journal was deferred until the guest stopped'
                assert [json.loads(line) for line in journal.read_text().splitlines()] == events[:self.index]
            event = events[self.index]
            self.index += 1
            return ('IIVB1 ' + json.dumps(event) + '\n').encode()
        index = 0
    state = {'state':'stopped'}
    def fixture_run(argv, **_kwargs):
        command = argv[1]
        if command == 'plan': value = ['qemu','-nodefaults','-accel','tcg','-nic','none']
        else:
            if command == 'start' or command == 'resume': state['state'] = 'running'
            if command == 'pause': state['state'] = 'paused'
            if command == 'stop': state['state'] = 'stopped'
            value = {'state':state['state'],'architecture':'aarch64','memory_mib':1024,
                     'direct_io':True,'network':False,'directory':str(root/'vm'), 'uuid':'fixture-uuid'}
        return subprocess.CompletedProcess(argv, 0, json.dumps(value), '')
    original_iterdir, original_read = Path.iterdir, Path.read_text
    def fixture_dir(path):
        return iter([Path('/sys/class/net/lo')]) if str(path)=='/sys/class/net' else original_iterdir(path)
    def fixture_read(path, *args, **kwargs):
        if str(path)=='/proc/meminfo': return 'MemTotal: 5242880 kB\n'
        return original_read(path,*args,**kwargs)
    args = ['guest_build.py','--guest','linux','--runtime','/runtime','--qemu','/qemu',
            '--id','stream-fixture','--job',str(job),'--image',str(image),'--root',str(root/'vms'),
            '--output',str(output),'--reuse','--direct-io','--offline-guest']
    with patch.object(sys,'argv',args), patch.object(guest_build,'require_test_container'), \
            patch.object(guest_build,'install_interrupt_handlers'), patch.object(Path,'iterdir',fixture_dir), \
            patch.object(Path,'read_text',fixture_read), patch.object(guest_build.socket,'socket',return_value=FixtureSocket()), \
            patch.object(guest_build.subprocess,'run',side_effect=fixture_run):
        guest_build.main()
    assert [json.loads(line) for line in (output/'events.jsonl').read_text().splitlines()] == events
    assert (output/'build.log').read_bytes() == b'hello'
    assert (output/'artifacts/build/item.bin').read_bytes() == b'12345'
    assert state['state'] == 'stopped'

    # The indexed journal must remain reconstructable without recording the
    # encoded payload twice. Serial noise and immediate publication matter.
    output=root/'indexed-result'
    args[args.index('--output')+1]=str(output)
    args.extend(['--event-journal','indexed'])
    class IndexedFixtureSocket(FixtureSocket):
        def recv(self, _):
            if self.index:
                index=output/'events.index.jsonl'
                assert index.exists(), 'Event index was deferred until guest exit'
                assert len(index.read_text().splitlines())==self.index
            event=events[self.index]
            self.index+=1
            return ('serial-noise IIVB1 '+json.dumps(event)+'\n').encode()
    with patch.object(sys,'argv',args), patch.object(guest_build,'require_test_container'), \
            patch.object(guest_build,'install_interrupt_handlers'), patch.object(Path,'iterdir',fixture_dir), \
            patch.object(Path,'read_text',fixture_read), patch.object(guest_build.socket,'socket',return_value=IndexedFixtureSocket()), \
            patch.object(guest_build.subprocess,'run',side_effect=fixture_run):
        guest_build.main()
    from build_event_journal import materialize_events
    assert not (output/'events.jsonl').exists()
    with (output/'stream.bin').open('rb') as raw, (output/'events.index.jsonl').open('rb') as index, \
            (output/'recovered.jsonl').open('wb') as recovered:
        materialize_events(raw,index,recovered)
    assert (output/'recovered.jsonl').read_bytes()==b''.join((json.dumps(event)+'\n').encode() for event in events)
    assert (output/'build.log').read_bytes()==b'hello'
    assert (output/'artifacts/build/item.bin').read_bytes()==b'12345' and state['state']=='stopped'
    assert json.loads((output/'result.json').read_text())['event_journal']=='indexed'

    # Several events may share one read, or be split at any byte boundary.
    fragmented_raw=b''.join(('prefix IIVB1 '+json.dumps(event)+'\n').encode() for event in events)
    class FragmentedSocket:
        def __init__(self):self.position=0;self.reads=0
        def __enter__(self):return self
        def __exit__(self,*_):pass
        def settimeout(self,_):pass
        def connect(self,_):pass
        def recv(self,_):
            sizes=(2,5,31,3,109,7,4096)
            size=sizes[self.reads%len(sizes)];self.reads+=1
            result=fragmented_raw[self.position:self.position+size];self.position+=len(result)
            return result
    output=root/'indexed-fragmented-result'
    args[args.index('--output')+1]=str(output)
    with patch.object(sys,'argv',args), patch.object(guest_build,'require_test_container'), \
            patch.object(guest_build,'install_interrupt_handlers'), patch.object(Path,'iterdir',fixture_dir), \
            patch.object(Path,'read_text',fixture_read), patch.object(guest_build.socket,'socket',return_value=FragmentedSocket()), \
            patch.object(guest_build.subprocess,'run',side_effect=fixture_run):
        guest_build.main()
    assert (output/'stream.bin').read_bytes()==fragmented_raw
    with (output/'stream.bin').open('rb') as raw, (output/'events.index.jsonl').open('rb') as index, \
            (output/'recovered.jsonl').open('wb') as recovered:
        materialize_events(raw,index,recovered)
    assert (output/'recovered.jsonl').read_bytes()==b''.join((json.dumps(event)+'\n').encode() for event in events)
    from stream_writeback import WritebackPolicy
    index_calls=[]
    index_policy=WritebackPolicy(8,4,lambda *a:index_calls.append(('sync',*a)),
                                 lambda *a:index_calls.append(('advise',*a)))
    output=root/'indexed-writeback-result'
    args[args.index('--output')+1]=str(output)
    args.append('--stream-writeback')
    with patch.object(sys,'argv',args), patch.object(guest_build,'require_test_container'), \
            patch.object(guest_build,'install_interrupt_handlers'), patch.object(Path,'iterdir',fixture_dir), \
            patch.object(Path,'read_text',fixture_read), patch.object(guest_build.socket,'socket',return_value=IndexedFixtureSocket()), \
            patch.object(guest_build.subprocess,'run',side_effect=fixture_run), \
            patch.object(guest_build,'create_writeback_policy',return_value=index_policy):
        guest_build.main()
    assert any(call[0]=='advise' for call in index_calls)
    with (output/'stream.bin').open('rb') as raw, (output/'events.index.jsonl').open('rb') as index, \
            (output/'recovered.jsonl').open('wb') as recovered:
        materialize_events(raw,index,recovered)
    assert (output/'recovered.jsonl').read_bytes()==b''.join((json.dumps(event)+'\n').encode() for event in events)
    args.remove('--stream-writeback')
    # The optional helper is checked before any VM lifecycle action.
    missing_output=root/'indexed-missing-helper'
    args[args.index('--output')+1]=str(missing_output)
    with patch.object(sys,'argv',args), patch.dict(sys.modules,{'build_event_journal':None}), \
            patch.object(guest_build.subprocess,'run') as missing_run:
        try:guest_build.main()
        except ModuleNotFoundError:pass
        else:raise AssertionError('An absent index helper was accepted')
    assert not missing_run.called and not missing_output.exists()
    del args[-2:]

    # Optional writeback must preserve the immediate full journal and every
    # recovered byte while scheduling ranges for all four output streams.
    from stream_writeback import WritebackPolicy
    calls=[]
    policy=WritebackPolicy(8,4,lambda *a:calls.append(('sync',*a)),lambda *a:calls.append(('advise',*a)))
    output=root/'writeback-result'
    args[args.index('--output')+1]=str(output)
    args.append('--stream-writeback')
    with patch.object(sys,'argv',args), patch.object(guest_build,'require_test_container'), \
            patch.object(guest_build,'install_interrupt_handlers'), patch.object(Path,'iterdir',fixture_dir), \
            patch.object(Path,'read_text',fixture_read), patch.object(guest_build.socket,'socket',return_value=FixtureSocket()), \
            patch.object(guest_build.subprocess,'run',side_effect=fixture_run), \
            patch.object(guest_build,'create_writeback_policy',return_value=policy):
        guest_build.main()
    assert [json.loads(line) for line in (output/'events.jsonl').read_text().splitlines()] == events
    assert (output/'build.log').read_bytes()==b'hello'
    assert (output/'artifacts/build/item.bin').read_bytes()==b'12345'
    assert (output/'stream.bin').read_bytes()==b''.join(('IIVB1 '+json.dumps(event)+'\n').encode() for event in events)
    assert any(call[0]=='advise' for call in calls) and state['state']=='stopped'

    def failed_sync(*_): raise OSError('synthetic writeback failure')
    output=root/'writeback-failed-result'
    args[args.index('--output')+1]=str(output)
    with patch.object(sys,'argv',args), patch.object(guest_build,'require_test_container'), \
            patch.object(guest_build,'install_interrupt_handlers'), patch.object(Path,'iterdir',fixture_dir), \
            patch.object(Path,'read_text',fixture_read), patch.object(guest_build.socket,'socket',return_value=FixtureSocket()), \
            patch.object(guest_build.subprocess,'run',side_effect=fixture_run), \
            patch.object(guest_build,'create_writeback_policy',return_value=WritebackPolicy(8,4,failed_sync,lambda *_:None)):
        try:guest_build.main()
        except OSError as error:assert 'synthetic writeback failure' in str(error)
        else:raise AssertionError('A failed writeback was accepted')
    assert state['state']=='stopped' and (output/'stopped.json').exists()
    args.remove('--stream-writeback')
    output=root/'result'

    # A full journal is an error, but must never bypass shutdown of a VM
    # already started by this job. The journal and runtime here are fixtures.
    failed_output = root/'failed-result'
    args[args.index('--output')+1] = str(failed_output)
    original_open = Path.open
    class FailedJournal:
        def __init__(self, stream): self.stream = stream
        def write(self, _value): raise OSError('synthetic journal failure')
        def close(self): self.stream.close()
    def fixture_open(path, *open_args, **open_kwargs):
        result = original_open(path, *open_args, **open_kwargs)
        return FailedJournal(result) if path == failed_output/'events.jsonl' else result
    with patch.object(sys,'argv',args), patch.object(guest_build,'require_test_container'), \
            patch.object(guest_build,'install_interrupt_handlers'), patch.object(Path,'iterdir',fixture_dir), \
            patch.object(Path,'read_text',fixture_read), patch.object(Path,'open',fixture_open), \
            patch.object(guest_build.socket,'socket',return_value=FixtureSocket()), \
            patch.object(guest_build.subprocess,'run',side_effect=fixture_run):
        try:
            guest_build.main()
        except OSError as error:
            assert 'synthetic journal failure' in str(error)
        else:
            raise AssertionError('Failed event journal was accepted')
    assert state['state'] == 'stopped'
    assert (failed_output/'stopped.json').exists()

    indexed_failure=root/'indexed-journal-failed-result'
    indexed_failure_args=args.copy()
    indexed_failure_args[indexed_failure_args.index('--output')+1]=str(indexed_failure)
    indexed_failure_args.extend(['--event-journal','indexed'])
    def failed_index_open(path,*open_args,**open_kwargs):
        result=original_open(path,*open_args,**open_kwargs)
        return FailedJournal(result) if path==indexed_failure/'events.index.jsonl' else result
    with patch.object(sys,'argv',indexed_failure_args), patch.object(guest_build,'require_test_container'), \
            patch.object(guest_build,'install_interrupt_handlers'), patch.object(Path,'iterdir',fixture_dir), \
            patch.object(Path,'read_text',fixture_read), patch.object(Path,'open',failed_index_open), \
            patch.object(guest_build.socket,'socket',return_value=IndexedFixtureSocket()), \
            patch.object(guest_build.subprocess,'run',side_effect=fixture_run):
        try:guest_build.main()
        except OSError as error:assert 'synthetic journal failure' in str(error)
        else:raise AssertionError('Failed event index was accepted')
    assert state['state']=='stopped' and (indexed_failure/'stopped.json').exists()

    # A multi-megabyte artifact must not turn the whole encoded stream into
    # resident Python objects or rewrite progress for every 8 KiB chunk.
    chunks = 512
    payload = b'x' * 8192
    encoded = base64.b64encode(payload).decode()
    clock = [1000]
    class ManyChunksSocket(FixtureSocket):
        def recv(self, _):
            index = self.index
            self.index += 1
            if index == 3: clock[0] += 6  # One periodic update during transfer.
            if index == 0:
                event = {'job':'stream-fixture','kind':'started','os':'Linux','architecture':'aarch64'}
            elif index == 1:
                event = {'job':'stream-fixture','kind':'artifact','path':'build/item.bin','size':chunks*len(payload)}
            elif index < chunks+2:
                event = {'job':'stream-fixture','kind':'chunk','path':'build/item.bin',
                         'offset':(index-2)*len(payload),'data':encoded}
            elif index == chunks+2:
                event = {'job':'stream-fixture','kind':'artifact-end','path':'build/item.bin','size':chunks*len(payload)}
            else:
                event = {'job':'stream-fixture','kind':'complete','steps':0}
            return ('IIVB1 '+json.dumps(event)+'\n').encode()
    large_output = root/'large-result'
    args[args.index('--output')+1] = str(large_output)
    original_write = Path.write_text
    progress_writes = []
    def count_progress(path, *write_args, **write_kwargs):
        if path == large_output/'progress.json': progress_writes.append(None)
        return original_write(path,*write_args,**write_kwargs)
    tracemalloc.start()
    try:
        with patch.object(sys,'argv',args), patch.object(guest_build,'require_test_container'), \
                patch.object(guest_build,'install_interrupt_handlers'), patch.object(Path,'iterdir',fixture_dir), \
                patch.object(Path,'read_text',fixture_read), patch.object(Path,'write_text',count_progress), \
                patch.object(guest_build.time,'monotonic',side_effect=lambda:clock[0]), \
                patch.object(guest_build.socket,'socket',return_value=ManyChunksSocket()), \
                patch.object(guest_build.subprocess,'run',side_effect=fixture_run):
            guest_build.main()
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 3*1024*1024, f'Artifact event stream retained {peak} bytes of Python allocations'
    assert len(progress_writes) == 5, f'Progress was rewritten {len(progress_writes)} times for {chunks} chunks'
    assert (large_output/'artifacts/build/item.bin').stat().st_size == chunks*len(payload)
    with (large_output/'events.jsonl').open() as journal:
        assert sum(1 for _ in journal) == chunks+4
    indexed_output=root/'large-indexed-result'
    indexed_args=args.copy()
    indexed_args[indexed_args.index('--output')+1]=str(indexed_output)
    indexed_args.extend(['--event-journal','indexed'])
    with patch.object(sys,'argv',indexed_args), patch.object(guest_build,'require_test_container'), \
            patch.object(guest_build,'install_interrupt_handlers'), patch.object(Path,'iterdir',fixture_dir), \
            patch.object(Path,'read_text',fixture_read), \
            patch.object(guest_build.socket,'socket',return_value=ManyChunksSocket()), \
            patch.object(guest_build.subprocess,'run',side_effect=fixture_run):
        guest_build.main()
    assert (indexed_output/'stream.bin').read_bytes()==(large_output/'stream.bin').read_bytes()
    assert (indexed_output/'artifacts/build/item.bin').read_bytes()==(large_output/'artifacts/build/item.bin').read_bytes()
    assert (indexed_output/'events.index.jsonl').stat().st_size < (large_output/'events.jsonl').stat().st_size//20
    with (indexed_output/'stream.bin').open('rb') as raw, (indexed_output/'events.index.jsonl').open('rb') as index, \
            (indexed_output/'recovered.jsonl').open('wb') as recovered:
        materialize_events(raw,index,recovered)
    assert (indexed_output/'recovered.jsonl').read_bytes()==(large_output/'events.jsonl').read_bytes()
    print(f'Streamed {chunks*len(payload)} artifact bytes; '
          f'peak traced Python memory {peak} bytes; progress writes {len(progress_writes)}')

    # Large logs must be persisted incrementally rather than retained until
    # completion. The UTF-8 marker straddles both events and a code point.
    log_job=root/'log-job.json'
    log_job.write_text(json.dumps({'job':'stream-fixture','steps':[],'artifacts':[]}))
    marker='한글-boundary'
    marker_bytes=marker.encode('utf-8')
    class ManyLogSocket(FixtureSocket):
        def recv(self, _):
            index=self.index;self.index+=1
            if index==0:
                event={'job':'stream-fixture','kind':'started','os':'Linux','architecture':'aarch64'}
            elif index<=chunks:
                event={'job':'stream-fixture','kind':'log','data':encoded}
            elif index==chunks+1:
                event={'job':'stream-fixture','kind':'log','data':base64.b64encode(marker_bytes[:2]).decode()}
            elif index==chunks+2:
                event={'job':'stream-fixture','kind':'log','data':base64.b64encode(marker_bytes[2:]).decode()}
            else:
                event={'job':'stream-fixture','kind':'complete','steps':0}
            return ('IIVB1 '+json.dumps(event)+'\n').encode()
    log_output=root/'log-result'
    log_args=args.copy()
    log_args[log_args.index('--job')+1]=str(log_job)
    log_args[log_args.index('--output')+1]=str(log_output)
    log_args.extend(['--expect-output',marker])
    tracemalloc.start()
    try:
        with patch.object(sys,'argv',log_args), patch.object(guest_build,'require_test_container'), \
                patch.object(guest_build,'install_interrupt_handlers'), patch.object(Path,'iterdir',fixture_dir), \
                patch.object(Path,'read_text',fixture_read), \
                patch.object(guest_build.socket,'socket',return_value=ManyLogSocket()), \
                patch.object(guest_build.subprocess,'run',side_effect=fixture_run):
            guest_build.main()
        _,peak=tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak<3*1024*1024, f'Guest log retained {peak} bytes of Python allocations'
    log_file=log_output/'build.log'
    assert log_file.stat().st_size==chunks*len(payload)+len(marker_bytes)
    with log_file.open('rb') as stream:
        stream.seek(-len(marker_bytes),os.SEEK_END)
        assert stream.read()==marker_bytes
    assert state['state']=='stopped'
    print(f'Streamed {chunks*len(payload)} log bytes; peak traced Python memory {peak} bytes')

    # An unwritable log and an oversized log must still stop the owned VM.
    class ShortLogSocket:
        index=0
        def __enter__(self):return self
        def __exit__(self,*_):pass
        def settimeout(self,_):pass
        def connect(self,_):pass
        def recv(self,_):
            event=({'job':'stream-fixture','kind':'started','os':'Linux','architecture':'aarch64'}
                   if self.index==0 else
                   {'job':'stream-fixture','kind':'log','data':base64.b64encode(b'one log line').decode()})
            self.index+=1
            return ('IIVB1 '+json.dumps(event)+'\n').encode()
    class FailedBuildLog:
        def __init__(self,stream):self.stream=stream
        def write(self,_value):raise OSError('synthetic log failure')
        def close(self):self.stream.close()
    failed_log_output=root/'failed-log-result'
    failed_log_args=log_args.copy()
    failed_log_args[failed_log_args.index('--output')+1]=str(failed_log_output)
    def fail_build_log(path,*open_args,**open_kwargs):
        result=original_open(path,*open_args,**open_kwargs)
        return FailedBuildLog(result) if path==failed_log_output/'build.log' else result
    with patch.object(sys,'argv',failed_log_args), patch.object(guest_build,'require_test_container'), \
            patch.object(guest_build,'install_interrupt_handlers'), patch.object(Path,'iterdir',fixture_dir), \
            patch.object(Path,'read_text',fixture_read), patch.object(Path,'open',fail_build_log), \
            patch.object(guest_build.socket,'socket',return_value=ShortLogSocket()), \
            patch.object(guest_build.subprocess,'run',side_effect=fixture_run):
        try:guest_build.main()
        except OSError as error:assert 'synthetic log failure' in str(error)
        else:raise AssertionError('Failed build log was accepted')
    assert state['state']=='stopped' and (failed_log_output/'stopped.json').exists()
    oversized_output=root/'oversized-log-result'
    failed_log_args[failed_log_args.index('--output')+1]=str(oversized_output)
    with patch.object(sys,'argv',failed_log_args), patch.object(guest_build,'require_test_container'), \
            patch.object(guest_build,'install_interrupt_handlers'), patch.object(Path,'iterdir',fixture_dir), \
            patch.object(Path,'read_text',fixture_read), patch.object(guest_build,'MAX_BUILD_LOG_BYTES',10), \
            patch.object(guest_build.socket,'socket',return_value=ShortLogSocket()), \
            patch.object(guest_build.subprocess,'run',side_effect=fixture_run):
        try:guest_build.main()
        except ValueError as error:assert 'log exceeds' in str(error)
        else:raise AssertionError('Oversized build log was accepted')
    assert state['state']=='stopped' and (oversized_output/'stopped.json').exists()

    # Exercise the complete opt-in Windows runner path, including lifecycle
    # checks, a second serial connection, and independent stopped-state
    # confirmation. The fake socket and runtime own no real VM resources.
    windows_job=root/'windows-job.json'
    windows_job.write_text(json.dumps({'job':'windows-fixture','steps':[],'artifacts':[],**shutdown_job}))
    class WindowsEvents:
        index=0
        def __enter__(self):return self
        def __exit__(self,*_):pass
        def settimeout(self,_):pass
        def connect(self,_):pass
        def recv(self,_):
            event=({'job':'windows-fixture','kind':'started','os':'windows','architecture':'x86_64'}
                   if self.index==0 else {'job':'windows-fixture','kind':'complete','steps':0})
            self.index+=1
            return ('IIVB1 '+json.dumps(event)+'\n').encode()
    windows_state={'state':'stopped'};commands_seen=[]
    def windows_run(argv,**_):
        command=argv[1];commands_seen.append(command)
        if command=='plan':
            value=['qemu','-nodefaults','-accel','tcg','-nic','none','-smp','2','-m','3072']
        else:
            if command in ('start','resume'):windows_state['state']='running'
            if command=='pause':windows_state['state']='paused'
            if command=='stop':windows_state['state']='stopped'
            value={'state':windows_state['state'],'uuid':shutdown_uuid,'directory':str(root/'vm'),
                   'architecture':'x86_64','boot_mode':'disk','guest_channel':'serial','network':False,
                   'payload_iso':'owned.iso','direct_io':True,'cpus':2,'memory_mib':3072,'disk_mib':65536}
        return subprocess.CompletedProcess(argv,0,json.dumps(value),'')
    windows_output=root/'windows-result'
    windows_args=['guest_build.py','--guest','windows','--runtime','/runtime','--qemu','/qemu',
                  '--id','windows-fixture','--job',str(windows_job),'--root',str(root/'vms'),
                  '--output',str(windows_output),'--reuse','--direct-io','--offline-guest',
                  '--cpus','2','--memory-mib','3072','--disk-mib','65536']
    acknowledgement=ShutdownSocket(('IIV1 '+shutdown_uuid+' STOPPING\n').encode())
    with patch.object(sys,'argv',windows_args),patch.object(guest_build,'require_test_container'), \
            patch.object(guest_build,'install_interrupt_handlers'),patch.object(Path,'iterdir',fixture_dir), \
            patch.object(Path,'read_text',fixture_read), \
            patch.object(guest_build.socket,'socket',side_effect=[WindowsEvents(),acknowledgement]), \
            patch.object(guest_build.subprocess,'run',side_effect=windows_run):
        guest_build.main()
    windows_result=json.loads((windows_output/'result.json').read_text())
    assert windows_result['guest_shutdown_acknowledged'] is True
    assert windows_result['forced_stop'] is False and windows_state['state']=='stopped'
    assert 'serial_console_writeback' not in windows_result
    assert acknowledgement.sent==('IIV1 '+shutdown_uuid+' shutdown\n').encode()
    assert commands_seen[-4:]==['pause','resume','describe','stop']

    if os.name == 'posix':
        # With output writeback selected, a Windows serial log is an independent
        # append-only file. Its completed pages must be advised as well while its
        # diagnostic bytes and the runner's event stream remain intact.
        vm_directory=root/'vm';vm_directory.mkdir(exist_ok=True)
        serial_log=vm_directory/'console.log';serial_log.write_bytes(b'boot\n')
        class WindowsLoggedEvents(WindowsEvents):
            def recv(self, size):
                data=super().recv(size)
                with serial_log.open('ab',buffering=0) as destination:destination.write(data)
                return data
        serial_calls=[]
        def serial_sync(fd, offset, length, flags):
            serial_calls.append(('sync',os.fstat(fd).st_ino,offset,length,flags))
        def serial_advise(fd, offset, length):
            serial_calls.append(('advise',os.fstat(fd).st_ino,offset,length))
        serial_policy=WritebackPolicy(8,4,serial_sync,serial_advise)
        serial_output=root/'windows-serial-writeback-result'
        serial_args=windows_args.copy();serial_args[serial_args.index('--output')+1]=str(serial_output)
        serial_args.append('--stream-writeback')
        # A runner deployed before its matching helper must reject the selected
        # capability before it starts or changes any VM. Unselected calls retain
        # their existing dependency surface.
        missing_helper_output=root/'windows-serial-helper-missing'
        missing_helper_args=serial_args.copy()
        missing_helper_args[missing_helper_args.index('--output')+1]=str(missing_helper_output)
        with patch.object(sys,'argv',missing_helper_args),patch.dict(sys.modules,{'stream_writeback':types.ModuleType('old_helper')}), \
                patch.object(guest_build,'require_test_container'),patch.object(guest_build,'install_interrupt_handlers'), \
                patch.object(Path,'iterdir',fixture_dir),patch.object(Path,'read_text',fixture_read), \
                patch.object(guest_build,'create_writeback_policy',return_value=serial_policy), \
                patch.object(guest_build.subprocess,'run') as not_started:
            try:guest_build.main()
            except ImportError:pass
            else:raise AssertionError('Missing serial writeback capability was accepted')
            not_started.assert_not_called()
        assert not missing_helper_output.exists()
        windows_state['state']='stopped';commands_seen.clear()
        acknowledgement=ShutdownSocket(('IIV1 '+shutdown_uuid+' STOPPING\n').encode())
        with patch.object(sys,'argv',serial_args),patch.object(guest_build,'require_test_container'), \
                patch.object(guest_build,'install_interrupt_handlers'),patch.object(Path,'iterdir',fixture_dir), \
                patch.object(Path,'read_text',fixture_read), \
                patch.object(guest_build,'create_writeback_policy',return_value=serial_policy), \
                patch.object(guest_build.socket,'socket',side_effect=[WindowsLoggedEvents(),acknowledgement]), \
                patch.object(guest_build.subprocess,'run',side_effect=windows_run):
            guest_build.main()
        assert any(call[0]=='advise' and call[1]==serial_log.stat().st_ino for call in serial_calls), \
            'Windows serial log did not receive the selected cache advice'
        assert serial_log.read_bytes()==b'boot\n'+(serial_output/'stream.bin').read_bytes()
        serial_result=json.loads((serial_output/'result.json').read_text())
        assert serial_result['passed'] and windows_state['state']=='stopped'
        assert serial_result['serial_console_writeback']=={
            'observed_bytes':serial_log.stat().st_size,
            'advised_bytes':serial_log.stat().st_size//serial_policy.page*serial_policy.page}

        failed_serial_output=root/'windows-serial-writeback-failure'
        serial_args[serial_args.index('--output')+1]=str(failed_serial_output)
        serial_log.write_bytes(b'boot\n');serial_inode=serial_log.stat().st_ino
        def fail_serial_sync(fd, *_):
            if os.fstat(fd).st_ino==serial_inode:raise OSError('synthetic serial writeback failure')
        failed_serial_policy=WritebackPolicy(8,4,fail_serial_sync,lambda *_:None)
        windows_state['state']='stopped';commands_seen.clear()
        acknowledgement=ShutdownSocket(('IIV1 '+shutdown_uuid+' STOPPING\n').encode())
        with patch.object(sys,'argv',serial_args),patch.object(guest_build,'require_test_container'), \
                patch.object(guest_build,'install_interrupt_handlers'),patch.object(Path,'iterdir',fixture_dir), \
                patch.object(Path,'read_text',fixture_read), \
                patch.object(guest_build,'create_writeback_policy',return_value=failed_serial_policy), \
                patch.object(guest_build.socket,'socket',side_effect=[WindowsLoggedEvents(),acknowledgement]), \
                patch.object(guest_build.subprocess,'run',side_effect=windows_run):
            try:guest_build.main()
            except OSError as error:assert 'synthetic serial writeback failure' in str(error)
            else:raise AssertionError('A serial writeback failure was hidden')
        assert windows_state['state']=='stopped' and (failed_serial_output/'stopped.json').exists()
        assert not (failed_serial_output/'result.json').exists() and serial_log.read_bytes().startswith(b'boot\n')

        # A symlink discovered after QEMU starts is not authority to advise the
        # target. The regular cleanup must still stop the already-started guest.
        unsafe_output=root/'windows-serial-unsafe-result'
        serial_args[serial_args.index('--output')+1]=str(unsafe_output)
        unrelated=root/'unrelated-console';unrelated.write_bytes(b'untouched')
        serial_log.unlink();serial_log.symlink_to(unrelated)
        windows_state['state']='stopped';commands_seen.clear()
        acknowledgement=ShutdownSocket(('IIV1 '+shutdown_uuid+' STOPPING\n').encode())
        with patch.object(sys,'argv',serial_args),patch.object(guest_build,'require_test_container'), \
                patch.object(guest_build,'install_interrupt_handlers'),patch.object(Path,'iterdir',fixture_dir), \
                patch.object(Path,'read_text',fixture_read), \
                patch.object(guest_build,'create_writeback_policy',return_value=serial_policy), \
                patch.object(guest_build.socket,'socket',side_effect=[acknowledgement]), \
                patch.object(guest_build.subprocess,'run',side_effect=windows_run):
            try:guest_build.main()
            except (ValueError,OSError):pass
            else:raise AssertionError('A serial log symlink was accepted')
        assert unrelated.read_bytes()==b'untouched' and windows_state['state']=='stopped'
        assert (unsafe_output/'stopped.json').exists() and not (unsafe_output/'result.json').exists()
        serial_log.unlink()

    observed_output=root/'windows-observed-shutdown-result'
    observed_args=windows_args.copy()
    observed_args[observed_args.index('--output')+1]=str(observed_output)
    observed_args.extend(['--guest-shutdown-grace-seconds','5'])
    windows_state['state']='stopped';commands_seen.clear()
    acknowledgement=ShutdownSocket(('IIV1 '+shutdown_uuid+' STOPPING\n').encode())
    def observed_shutdown(argv,**options):
        if argv[1]=='describe' and acknowledgement.sent:windows_state['state']='stopped'
        return windows_run(argv,**options)
    with patch.object(sys,'argv',observed_args),patch.object(guest_build,'require_test_container'), \
            patch.object(guest_build,'install_interrupt_handlers'),patch.object(Path,'iterdir',fixture_dir), \
            patch.object(Path,'read_text',fixture_read), \
            patch.object(guest_build.socket,'socket',side_effect=[WindowsEvents(),acknowledgement]), \
            patch.object(guest_build.subprocess,'run',side_effect=observed_shutdown):
        guest_build.main()
    observed_result=json.loads((observed_output/'result.json').read_text())
    assert observed_result['guest_shutdown_without_power_button'] is True
    assert observed_result['forced_stop'] is False and 'stop' not in commands_seen

    # A caller may opt out of force after a graceful timeout. Keep the owned
    # guest running for diagnosis, publish an unconfirmed state, and never
    # send a hidden forced-stop request to the runtime.
    no_force_output=root/'windows-no-force-result'
    no_force_args=windows_args.copy()
    no_force_args[no_force_args.index('--output')+1]=str(no_force_output)
    no_force_args.append('--no-force-stop')
    windows_state['state']='stopped';commands_seen.clear();stops=[]
    def failed_graceful(argv,**options):
        if argv[1]=='stop':
            stops.append(argv)
            return subprocess.CompletedProcess(argv,1,'','synthetic graceful timeout')
        return windows_run(argv,**options)
    acknowledgement=ShutdownSocket(('IIV1 '+shutdown_uuid+' STOPPING\n').encode())
    with patch.object(sys,'argv',no_force_args),patch.object(guest_build,'require_test_container'), \
            patch.object(guest_build,'install_interrupt_handlers'),patch.object(Path,'iterdir',fixture_dir), \
            patch.object(Path,'read_text',fixture_read), \
            patch.object(guest_build.socket,'socket',side_effect=[WindowsEvents(),acknowledgement]), \
            patch.object(guest_build.subprocess,'run',side_effect=failed_graceful):
        try:guest_build.main()
        except RuntimeError as error:assert 'force was not requested' in str(error)
        else:raise AssertionError('Unconfirmed guest stop was accepted')
    assert len(stops)==1 and '--force' not in stops[0]
    assert windows_state['state']=='running' and not (no_force_output/'result.json').exists()
    assert json.loads((no_force_output/'stop-unconfirmed.json').read_text())['state']=='running'

    # A graceful command can time out at the same instant the guest powers
    # off. A fresh stopped observation is enough; do not force or report the
    # already-stopped VM as still active.
    raced_output=root/'windows-no-force-raced-result'
    no_force_args[no_force_args.index('--output')+1]=str(raced_output)
    windows_state['state']='stopped';stops.clear()
    def raced_graceful(argv,**options):
        if argv[1]=='stop':
            stops.append(argv);windows_state['state']='stopped'
            return subprocess.CompletedProcess(argv,1,'','synthetic timeout race')
        return windows_run(argv,**options)
    acknowledgement=ShutdownSocket(('IIV1 '+shutdown_uuid+' STOPPING\n').encode())
    with patch.object(sys,'argv',no_force_args),patch.object(guest_build,'require_test_container'), \
            patch.object(guest_build,'install_interrupt_handlers'),patch.object(Path,'iterdir',fixture_dir), \
            patch.object(Path,'read_text',fixture_read), \
            patch.object(guest_build.socket,'socket',side_effect=[WindowsEvents(),acknowledgement]), \
            patch.object(guest_build.subprocess,'run',side_effect=raced_graceful):
        guest_build.main()
    raced=json.loads((raced_output/'result.json').read_text())
    assert raced['forced_stop'] is False and len(stops)==1 and '--force' not in stops[0]

# Omitted requirements preserve reuse behavior; matching explicit requirements
# accept the recorded values and malformed or boolean values cannot impersonate
# a valid integer resource.
recorded={'cpus':2,'memory_mib':3072,'disk_mib':16384}
guest_build.validate_reuse_resources(recorded)
guest_build.validate_reuse_resources(recorded,cpus=2,memory_mib=3072,disk_mib=16384)
for key, value in [('cpus',True),('memory_mib','3072'),('disk_mib',None)]:
    invalid=dict(recorded,**{key:value})
    try:
        guest_build.validate_reuse_resources(invalid,**{key:recorded[key]})
    except ValueError:
        pass
    else:
        raise AssertionError('Malformed reused VM resource accepted')
guest_build.validate_resource_plan(['qemu','-smp','2','-m','3072'],cpus=2,memory_mib=3072)
for plan in (['qemu','-smp','2'], ['qemu','-m','3072'],
             ['qemu','-smp','2','-m','3072','-m','3072'],
             ['qemu','-smp','2','-m','3073'], ['qemu','-smp','2','-m']):
    try:
        guest_build.validate_resource_plan(plan,cpus=2,memory_mib=3072)
    except ValueError:
        pass
    else:
        raise AssertionError('Missing, duplicate or changed VM plan resource accepted')

# An explicit capability requirement cannot be used without reuse and an
# expected memory value. Failure occurs before any runtime command is sent.
with tempfile.TemporaryDirectory(dir=resources) as directory:
    root=Path(directory)
    job=root/'job.json';job.write_text(json.dumps({'job':'capability-fixture','steps':[],'artifacts':[]}))
    image=root/'image.json';image.write_text(json.dumps({'architecture':'aarch64'}))
    for index,options in enumerate((['--require-resource-match'],
                                    ['--reuse','--require-resource-match'],
                                    ['--memory-mib','3072','--require-resource-match'])):
        args=['guest_build.py','--guest','linux','--runtime','/runtime','--qemu','/qemu',
              '--id','capability-fixture','--job',str(job),'--image',str(image),'--root',str(root/'vms'),
              '--output',str(root/('result-'+str(index))),*options]
        with patch.object(sys,'argv',args), patch.object(guest_build,'require_test_container'), \
                patch.object(guest_build.subprocess,'run') as run:
            try:
                guest_build.main()
            except ValueError as error:
                assert 'matching' in str(error).lower()
            else:
                raise AssertionError('Incomplete resource capability request accepted')
            run.assert_not_called()

# Verify only the required PE headers, even when an otherwise valid artifact
# has a large body. A sparse fixture avoids allocating the file in the test.
with tempfile.TemporaryDirectory(dir=resources) as directory:
    binary = Path(directory)/'program.exe'
    header = bytearray(64)
    header[:2] = b'MZ'
    header[60:64] = (16*1024*1024).to_bytes(4,'little')
    with binary.open('wb') as stream:
        stream.write(header)
        stream.seek(16*1024*1024)
        stream.write(b'PE\0\0\x64\x86')
    tracemalloc.start()
    try:
        guest_build.verify_pe(binary)
        _, pe_peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert pe_peak < 1024*1024, f'PE verification retained {pe_peak} bytes'
    for bad in (b'', b'MZ', bytes(header), b'not-pe'):
        binary.write_bytes(bad)
        try:
            guest_build.verify_pe(binary)
        except ValueError:
            pass
        else:
            raise AssertionError('Truncated or invalid PE was accepted')
    header[60:64] = (64).to_bytes(4,'little')
    binary.write_bytes(header+b'PE\0\0\x64\xaa')
    try:
        guest_build.verify_pe(binary)
    except ValueError:
        pass
    else:
        raise AssertionError('ARM PE was accepted for the x86-64 build')

# A completed guest job must not mistake an arbitrary file or the wrong
# architecture for the native Linux executable it reports as an artifact.
resources = Path(__file__).resolve().parents[1] / 'resources'
with tempfile.TemporaryDirectory(dir=resources) as directory:
    artifact = Path(directory) / 'app'
    header = bytearray(64)
    header[:7] = b'\x7fELF\x02\x01\x01'  # 64-bit, little endian, ELF v1
    header[16:18] = (3).to_bytes(2, 'little')  # PIE/shared-object format
    header[18:20] = (183).to_bytes(2, 'little')  # AArch64
    header[20:24] = (1).to_bytes(4, 'little')
    header[52:54] = (64).to_bytes(2, 'little')
    artifact.write_bytes(header)
    verify_elf(artifact, 'aarch64')
    for payload, architecture in [(header[:20], 'aarch64'), (header, 'x86_64'),
                                  (b'not-elf', 'aarch64'), (header, 'other')]:
        artifact.write_bytes(payload)
        try:
            verify_elf(artifact, architecture)
        except ValueError:
            pass
        else:
            raise AssertionError('Invalid Linux artifact was accepted')
    header[18:20] = (62).to_bytes(2, 'little')  # x86-64
    artifact.write_bytes(header)
    verify_elf(artifact, 'x86_64')

safe = {'state': 'stopped', 'architecture': 'x86_64', 'boot_mode': 'disk',
        'guest_channel': 'serial', 'network': False, 'boot_iso': 'installer.iso',
        'payload_iso': 'job.iso', 'boot_disk_first': True,
        'cpus': 2, 'memory_mib': 1024, 'disk_mib': 49152}
validate_windows_reuse(safe)
try:
    validate_windows_reuse(safe, require_direct_io=True)
except ValueError:
    pass
else:
    raise AssertionError('Reuse without the requested direct I/O was accepted')
validate_windows_reuse(dict(safe, direct_io=True), require_direct_io=True)
for key, value in [('state', 'running'), ('architecture', 'aarch64'), ('network', True),
                   ('guest_channel', 'virtio'), ('boot_mode', 'kernel'),
                   ('payload_iso', ''), ('boot_disk_first', False),
                   ('cpus', 5), ('memory_mib', 8193), ('disk_mib', 98305),
                   ('memory_mib', None), ('cpus', True)]:
    try:
        validate_windows_reuse(dict(safe, **{key: value}))
    except ValueError:
        pass
    else:
        raise AssertionError('Unsafe Windows build VM accepted: ' + key)
check_container_memory(4096, 'MemTotal:       5242880 kB\n', 'max')
check_container_memory(4096, 'MemTotal:       5242880 kB\n', str(5 * 1024**3))
# Virtual Devices requires a bounded cgroup and zero swap, independently
# of the compatibility behavior of callers that do not select this policy.
check_container_memory(3072, 'MemTotal: 6291456 kB\n', str(4 * 1024**3),
                       max_container_mib=4096, swap_limit='0')
for memory, maximum, swap in [('max', 4096, '0'), ('', 4096, '0'), (None, 4096, '0'),
                              (str(5 * 1024**3), 4096, '0'),
                              (str(3 * 1024**3), 4096, '0'),
                              (str(4 * 1024**3), 4096, 'max'),
                              (str(4 * 1024**3), 4096, None),
                              (str(4 * 1024**3), 4096, '1'),
                              (str(4 * 1024**3), 0, '0'),
                              (str(4 * 1024**3), True, '0')]:
    try:
        check_container_memory(3072, 'MemTotal: 6291456 kB\n', memory,
                               max_container_mib=maximum, swap_limit=swap)
    except ValueError:
        pass
    else:
        raise AssertionError('Unsafe explicit container limit was accepted')

# An unsafe live cgroup must stop the real runner before it changes payloads
# or starts a VM. The runtime and cgroup values here are synthetic fixtures.
with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1] / 'resources') as directory:
    root = Path(directory)
    job = root / 'job.json'; job.write_text(json.dumps({'job':'bounded-fixture','steps':[],'artifacts':[]}))
    image = root / 'image.json'; image.write_text(json.dumps({'architecture':'aarch64'}))
    original_iterdir, original_exists, original_read = Path.iterdir, Path.exists, Path.read_text
    def fixture_dir(path):
        return iter([Path('/sys/class/net/lo')]) if str(path)=='/sys/class/net' else original_iterdir(path)
    def fixture_exists(path):
        if str(path)=='/sys/fs/cgroup/memory.max': return memory is not None
        if str(path)=='/sys/fs/cgroup/memory.swap.max': return swap is not None
        return original_exists(path)
    for index, (memory, swap) in enumerate((('max','0'), (str(5 * 1024**3),'0'),
                                             (str(4 * 1024**3),'max'), (None,'0'),
                                             (str(4 * 1024**3),None))):
        calls=[]
        def fixture_read(path, *args, **kwargs):
            values={'/proc/meminfo':'MemTotal: 6291456 kB\n',
                    '/sys/fs/cgroup/memory.max':memory,
                    '/sys/fs/cgroup/memory.swap.max':swap}
            return values[str(path)] if str(path) in values else original_read(path,*args,**kwargs)
        def fixture_run(argv, **kwargs):
            calls.append(argv[1])
            if argv[1]!='describe': raise AssertionError('Unsafe cgroup reached VM operation')
            vm={'state':'stopped','architecture':'aarch64','memory_mib':3072,
                'direct_io':True,'network':False}
            return subprocess.CompletedProcess(argv,0,json.dumps(vm),'')
        args=['guest_build.py','--guest','linux','--runtime','/runtime','--qemu','/qemu',
              '--id','bounded-fixture','--job',str(job),'--image',str(image),'--root',str(root/'vms'),
              '--output',str(root/('result-'+str(index))),'--reuse','--direct-io','--offline-guest',
              '--container-memory-limit-mib','4096']
        with patch.object(sys,'argv',args), patch.object(guest_build,'require_test_container'), \
                patch.object(guest_build,'install_interrupt_handlers'), patch.object(Path,'iterdir',fixture_dir), \
                patch.object(Path,'exists',fixture_exists), patch.object(Path,'read_text',fixture_read), \
                patch.object(guest_build.subprocess,'run',side_effect=fixture_run):
            try:
                guest_build.main()
            except ValueError:
                pass
            else:
                raise AssertionError('Unsafe cgroup was accepted by the guest runner')
        assert calls==['describe'], calls
check_windows_resources(2, 1024, 32768)
for cpu, memory, disk in [(2, 1023, 32768), (2, 8193, 32768), (0, 1024, 32768),
                          (2, 1024, 32767), (True, 1024, 32768), (2, None, 32768)]:
    try:
        check_windows_resources(cpu, memory, disk)
    except ValueError:
        pass
    else:
        raise AssertionError('Out-of-range Windows resources were accepted')
for info, limit in [('MemTotal: 4194304 kB\n', 'max'),
                    ('MemTotal: 5242880 kB\n', str(4 * 1024**3)), ('missing', 'max')]:
    try:
        check_container_memory(4096, info, limit)
    except ValueError:
        pass
    else:
        raise AssertionError('Insufficient or unknown container memory was accepted')

# Check Linux payload forwarding without starting a VM or invoking a backend.
resources = Path(__file__).resolve().parents[1] / 'resources'
with tempfile.TemporaryDirectory(dir=resources) as directory:
    root = Path(directory)
    job = root / 'job.json'
    job.write_text(json.dumps({'job': 'linux-fixture', 'steps': [], 'artifacts': []}))
    image = root / 'image.json'
    image.write_text(json.dumps({'architecture': 'aarch64', 'kernel': '/kernel',
        'initramfs': '/initramfs', 'base_disk': '/disk', 'kernel_command_line': 'console=ttyAMA0'}))
    payload = root / 'packages.iso'
    payload.write_bytes(b'fixture')
    calls = []
    class CapturedCreate(Exception):
        pass
    def capture_create(argv, **_kwargs):
        calls.append(argv)
        raise CapturedCreate()
    original_iterdir = Path.iterdir
    def isolated_listing(path):
        return iter([Path('/sys/class/net/lo')]) if str(path)=='/sys/class/net' else original_iterdir(path)
    args = ['guest_build.py', '--guest', 'linux', '--runtime', '/runtime', '--qemu', '/qemu',
            '--id', 'linux-payload', '--job', str(job), '--image', str(image),
            '--root', str(root/'vms'), '--output', str(root/'result'), '--payload-iso', str(payload)]
    with patch.object(sys, 'argv', args), patch.object(guest_build, 'require_test_container'), \
            patch.object(guest_build, 'install_interrupt_handlers'), patch.object(Path, 'iterdir', isolated_listing), \
            patch.object(guest_build.subprocess, 'run', side_effect=capture_create):
        try:
            guest_build.main()
        except CapturedCreate:
            pass
        else:
            raise AssertionError('The Linux create command was not captured')
    assert len(calls)==1 and calls[0][1]=='create'
    assert calls[0][calls[0].index('--payload-iso')+1]==str(payload.resolve())
    assert calls[0][calls[0].index('--media-copy-rate')+1]=='4'
    assert '--network' in calls[0], 'Existing network-enabled Linux behavior changed'
    for key, value in (('--cpus','3'),('--memory','3072'),('--disk','16384')):
        assert calls[0][calls[0].index(key)+1]==value, 'Linux default resource changed'

    # Explicit resource choices must reach the actual create command. The
    # fake runtime records argv without creating a disk or launching a VM.
    calls.clear()
    args[args.index('--output')+1]=str(root/'custom-result')
    args.extend(['--cpus','1','--memory-mib','1024','--disk-mib','2048'])
    with patch.object(sys,'argv',args), patch.object(guest_build,'require_test_container'), \
            patch.object(guest_build,'install_interrupt_handlers'), patch.object(Path,'iterdir',isolated_listing), \
            patch.object(guest_build.subprocess,'run',side_effect=capture_create):
        try:
            guest_build.main()
        except CapturedCreate:
            pass
        else:
            raise AssertionError('The configured Linux create command was not captured')
    for key, value in (('--cpus','1'),('--memory','1024'),('--disk','2048')):
        assert calls[0][calls[0].index(key)+1]==value, f'Linux resource {key} was ignored'
    del args[-6:]

    # Offline jobs must not add a virtual NIC, even inside an isolated host
    # container. Guest build scripts independently require only loopback.
    calls.clear()
    args[args.index('--output')+1]=str(root/'offline-result')
    args.append('--offline-guest')
    with patch.object(sys, 'argv', args), patch.object(guest_build, 'require_test_container'), \
            patch.object(guest_build, 'install_interrupt_handlers'), patch.object(Path, 'iterdir', isolated_listing), \
            patch.object(guest_build.subprocess, 'run', side_effect=capture_create):
        try:
            guest_build.main()
        except CapturedCreate:
            pass
        else:
            raise AssertionError('The offline Linux create command was not captured')
    assert len(calls)==1 and calls[0][1]=='create' and '--network' not in calls[0]

# Explicit resource requirements for a reused VM are assertions, not a
# request to silently resize it. A mismatch must fail before plan or start.
with tempfile.TemporaryDirectory(dir=resources) as directory:
    root=Path(directory)
    job=root/'job.json';job.write_text(json.dumps({'job':'resource-fixture','steps':[],'artifacts':[]}))
    image=root/'image.json';image.write_text(json.dumps({'architecture':'aarch64'}))
    original_iterdir=Path.iterdir
    def isolated_listing(path):
        return iter([Path('/sys/class/net/lo')]) if str(path)=='/sys/class/net' else original_iterdir(path)
    for index,(guest,option,value) in enumerate([
            ('linux','--cpus','1'),('linux','--memory-mib','2048'),('linux','--disk-mib','8192'),
            ('windows','--memory-mib','2048')]):
        vm={'state':'stopped','architecture':'aarch64' if guest=='linux' else 'x86_64',
            'cpus':2,'memory_mib':3072,'disk_mib':16384 if guest=='linux' else 49152,
            'direct_io':True,'network':False,'boot_mode':'disk','guest_channel':'serial',
            'payload_iso':'job.iso','boot_disk_first':True}
        calls=[]
        def capture(argv,**_kwargs):
            calls.append(argv[1])
            if argv[1]!='describe': raise AssertionError('Resource mismatch reached a VM operation')
            return subprocess.CompletedProcess(argv,0,json.dumps(vm),'')
        args=['guest_build.py','--guest',guest,'--runtime','/runtime','--qemu','/qemu',
              '--id','resource-fixture','--job',str(job),'--root',str(root/'vms'),
              '--output',str(root/('result-'+str(index))),'--reuse',option,value]
        if guest=='linux': args.extend(['--image',str(image)])
        with patch.object(sys,'argv',args), patch.object(guest_build,'require_test_container'), \
                patch.object(guest_build,'install_interrupt_handlers'), patch.object(Path,'iterdir',isolated_listing), \
                patch.object(guest_build.subprocess,'run',side_effect=capture):
            try:
                guest_build.main()
            except ValueError as error:
                assert 'resource' in str(error).lower() or 'memory' in str(error).lower()
            else:
                raise AssertionError('Mismatched reused VM resource accepted')
        assert calls==['describe']

# An explicit I/O policy mismatch must be rejected before guest startup, even
# if the stored setting changes while the payload medium is being replaced.
with tempfile.TemporaryDirectory(dir=resources) as directory:
    root=Path(directory)
    job=root/'job.json';job.write_text(json.dumps({'job':'io-policy','steps':[],'artifacts':[]}))
    image=root/'image.json';image.write_text(json.dumps({'architecture':'aarch64'}))
    payload=root/'payload.iso';payload.write_bytes(b'fixture')
    original_iterdir,original_read=Path.iterdir,Path.read_text
    def isolated_listing(path):
        return iter([Path('/sys/class/net/lo')]) if str(path)=='/sys/class/net' else original_iterdir(path)
    def fixture_read(path,*args,**kwargs):
        return 'MemTotal: 5242880 kB\n' if str(path)=='/proc/meminfo' else original_read(path,*args,**kwargs)
    for case,stored,flag in [('direct-mismatch',False,'--direct-io'),
                             ('buffered-mismatch',True,'--buffered-io'),
                             ('buffered-changed',False,'--buffered-io')]:
        vm={'state':'stopped','architecture':'aarch64','memory_mib':1024,'direct_io':stored,'network':False}
        calls=[]
        def capture(argv,**_kwargs):
            operation=argv[1];calls.append(operation)
            if operation=='describe':data=vm
            elif operation=='plan':data=['qemu','-nodefaults','-accel','tcg','-nic','none']
            elif operation=='set-payload':data=dict(vm,direct_io=True)
            else:raise AssertionError('I/O mismatch reached a VM operation')
            return subprocess.CompletedProcess(argv,0,json.dumps(data),'')
        args=['guest_build.py','--guest','linux','--runtime','/runtime','--qemu','/qemu',
              '--id','io-policy','--job',str(job),'--image',str(image),'--root',str(root/'vms'),
              '--output',str(root/case),'--reuse',flag]
        if case=='buffered-changed':args+=['--payload-iso',str(payload)]
        with patch.object(sys,'argv',args),patch.object(guest_build,'require_test_container'), \
                patch.object(guest_build,'install_interrupt_handlers'),patch.object(Path,'iterdir',isolated_listing), \
                patch.object(Path,'read_text',fixture_read),patch.object(guest_build.subprocess,'run',side_effect=capture):
            try:guest_build.main()
            except ValueError as error:assert 'i/o' in str(error).lower()
            else:raise AssertionError('A mismatched stored I/O policy was accepted')
        assert calls==(['describe','plan','set-payload'] if case=='buffered-changed' else ['describe'])

# An explicit requirement is also checked against the freshly generated QEMU
# plan and the manifest returned by payload replacement, before start.
with tempfile.TemporaryDirectory(dir=resources) as directory:
    root=Path(directory)
    job=root/'job.json';job.write_text(json.dumps({'job':'resource-race','steps':[],'artifacts':[]}))
    image=root/'image.json';image.write_text(json.dumps({'architecture':'aarch64'}))
    payload=root/'payload.iso';payload.write_bytes(b'fixture')
    original_iterdir,original_read=Path.iterdir,Path.read_text
    def isolated_listing(path):
        return iter([Path('/sys/class/net/lo')]) if str(path)=='/sys/class/net' else original_iterdir(path)
    def fixture_read(path,*args,**kwargs):
        return 'MemTotal: 5242880 kB\n' if str(path)=='/proc/meminfo' else original_read(path,*args,**kwargs)
    for case in ('plan-memory','plan-cpus','payload-memory'):
        vm={'state':'stopped','architecture':'aarch64','cpus':2,'memory_mib':3072,'disk_mib':16384,
            'direct_io':True,'network':False}
        calls=[]
        def capture(argv,**_kwargs):
            operation=argv[1];calls.append(operation)
            if operation=='describe': data=vm
            elif operation=='plan':
                data=['qemu','-nodefaults','-accel','tcg','-nic','none',
                      '-smp','3' if case=='plan-cpus' else '2',
                      '-m','2048' if case=='plan-memory' else '3072']
            elif operation=='set-payload' and case=='payload-memory': data=dict(vm,memory_mib=2048)
            else: raise AssertionError('Resource mismatch reached VM start')
            return subprocess.CompletedProcess(argv,0,json.dumps(data),'')
        args=['guest_build.py','--guest','linux','--runtime','/runtime','--qemu','/qemu',
              '--id','resource-race','--job',str(job),'--image',str(image),'--root',str(root/'vms'),
              '--output',str(root/case),'--reuse','--cpus','2','--memory-mib','3072','--require-resource-match',
              '--payload-iso',str(payload)]
        with patch.object(sys,'argv',args), patch.object(guest_build,'require_test_container'), \
                patch.object(guest_build,'install_interrupt_handlers'), patch.object(Path,'iterdir',isolated_listing), \
                patch.object(Path,'read_text',fixture_read), patch.object(guest_build.subprocess,'run',side_effect=capture):
            try:
                guest_build.main()
            except ValueError as error:
                assert 'resource' in str(error).lower() or 'memory' in str(error).lower()
            else:
                raise AssertionError('Changed VM resource was accepted')
        assert calls==(['describe','plan','set-payload'] if case=='payload-memory' else ['describe','plan'])

# A Windows reuse with matching memory reaches the start boundary, including
# payload replacement. The runtime remains entirely mocked, and the simulated
# start raises before any process or VM can be created.
with tempfile.TemporaryDirectory(dir=resources) as directory:
    root=Path(directory);job=root/'job.json';job.write_text(json.dumps({'job':'windows-match','steps':[],'artifacts':[]}))
    payload=root/'payload.iso';payload.write_bytes(b'fixture')
    vm={'state':'stopped','architecture':'x86_64','cpus':2,'memory_mib':3072,'disk_mib':49152,
        'direct_io':True,'network':False,'boot_mode':'disk','guest_channel':'serial',
        'payload_iso':'job.iso','boot_disk_first':True}
    calls=[]
    class ReachedStart(Exception): pass
    def capture(argv,**_kwargs):
        operation=argv[1];calls.append(operation)
        if operation in ('describe','set-payload','stop'): data=vm
        elif operation=='plan': data=['qemu','-nodefaults','-accel','tcg','-nic','none','-smp','2','-m','3072']
        elif operation=='start': raise ReachedStart()
        else: raise AssertionError('Unexpected runtime operation')
        return subprocess.CompletedProcess(argv,0,json.dumps(data),'')
    original_iterdir,original_read=Path.iterdir,Path.read_text
    def isolated_listing(path):
        return iter([Path('/sys/class/net/lo')]) if str(path)=='/sys/class/net' else original_iterdir(path)
    def fixture_read(path,*args,**kwargs):
        return 'MemTotal: 5242880 kB\n' if str(path)=='/proc/meminfo' else original_read(path,*args,**kwargs)
    args=['guest_build.py','--guest','windows','--runtime','/runtime','--qemu','/qemu',
          '--id','windows-match','--job',str(job),'--root',str(root/'vms'),'--output',str(root/'result'),
          '--reuse','--memory-mib','3072','--require-resource-match','--payload-iso',str(payload)]
    with patch.object(sys,'argv',args), patch.object(guest_build,'require_test_container'), \
            patch.object(guest_build,'install_interrupt_handlers'), patch.object(Path,'iterdir',isolated_listing), \
            patch.object(Path,'read_text',fixture_read), patch.object(guest_build.subprocess,'run',side_effect=capture):
        try:
            guest_build.main()
        except ReachedStart:
            pass
        else:
            raise AssertionError('Matching Windows resource did not reach the simulated start')
    assert calls==['describe','plan','set-payload','start','stop']

# A reused offline Linux guest is checked before any QEMU start. A stopped
# manifest alone is insufficient: both its network field and actual plan must
# show that there is no guest NIC.
with tempfile.TemporaryDirectory(dir=resources) as directory:
    root = Path(directory)
    job = root / 'job.json'
    job.write_text(json.dumps({'job':'offline-fixture','steps':[],'artifacts':[]}))
    image = root / 'image.json'
    image.write_text(json.dumps({'architecture':'aarch64'}))
    original_iterdir = Path.iterdir
    original_read_text = Path.read_text
    def isolated_listing(path):
        return iter([Path('/sys/class/net/lo')]) if str(path)=='/sys/class/net' else original_iterdir(path)
    def fixture_text(path, *args, **kwargs):
        if str(path)=='/proc/meminfo': return 'MemTotal: 5242880 kB\n'
        return original_read_text(path, *args, **kwargs)
    def exercise_reuse(network, plan, number, changed_network=None):
        calls=[]
        vm={'state':'stopped','architecture':'aarch64','memory_mib':3072,
            'direct_io':True,'network':network}
        def fake_run(argv, **_kwargs):
            calls.append(argv[1])
            if argv[1]=='describe': data=vm
            elif argv[1]=='plan': data=plan
            elif argv[1]=='set-payload': data=dict(vm,network=changed_network)
            else: raise AssertionError('Guest was touched before offline validation')
            return subprocess.CompletedProcess(argv, 0, json.dumps(data), '')
        args=['guest_build.py','--guest','linux','--runtime','/runtime','--qemu','/qemu',
              '--id','offline-fixture','--job',str(job),'--image',str(image),
              '--root',str(root/'vms'),'--output',str(root/('result-'+str(number))),
              '--reuse','--direct-io','--offline-guest']
        if changed_network is not None:
            payload=root/'replacement.iso';payload.write_bytes(b'fixture')
            args+=['--payload-iso',str(payload)]
        with patch.object(sys,'argv',args), patch.object(guest_build,'require_test_container'), \
                patch.object(guest_build,'install_interrupt_handlers'), patch.object(Path,'iterdir',isolated_listing), \
                patch.object(Path,'read_text',fixture_text), patch.object(guest_build.subprocess,'run',side_effect=fake_run):
            try:
                guest_build.main()
            except ValueError as error:
                assert 'network' in str(error).lower() or 'offline' in str(error).lower()
            else:
                raise AssertionError('Network-enabled offline Linux VM was accepted')
        assert 'start' not in calls
        return calls
    assert exercise_reuse(True,['-accel','tcg','-nic','none'],1)==['describe']
    assert exercise_reuse(None,['-accel','tcg','-nic','none'],2)==['describe']
    assert exercise_reuse(False,['-accel','tcg','-nic','user'],3)==['describe','plan']
    assert exercise_reuse(False,['-accel','tcg','-nic','none','-netdev','user,id=n'],4)==['describe','plan']
    assert exercise_reuse(False,['-nodefaults','-accel','tcg','-nic','none'],5,True)==['describe','plan','set-payload']

guest_build.verify_offline_plan(['qemu','-nodefaults','-accel','tcg','-device','virtio-blk-pci,drive=data','-nic','none'])
reporting_device='virtio-balloon-pci,free-page-reporting=on'
reporting_plan=['qemu','-nodefaults','-accel','tcg','-device',reporting_device,'-nic','none']
guest_build.verify_offline_plan(reporting_plan,free_page_reporting=True)
for bad in (['qemu','-nodefaults','-accel','tcg','-nic','none'],
            reporting_plan+['-device',reporting_device],
            ['qemu','-nodefaults','-accel','tcg','-device','virtio-balloon-pci,free-page-reporting=off','-nic','none']):
    try:guest_build.verify_offline_plan(bad,free_page_reporting=True)
    except ValueError:pass
    else:raise AssertionError('Missing, duplicate or mismatched page-reporting device accepted')
try:guest_build.verify_offline_plan(reporting_plan)
except ValueError:pass
else:raise AssertionError('Unrequested page-reporting device accepted')

# The option is an execution policy, so every runtime command including plan,
# start and cleanup receives the same value. A fake start stops before any VM.
with tempfile.TemporaryDirectory(dir=resources) as directory:
    root=Path(directory);job=root/'job.json';image=root/'image.json'
    job.write_text(json.dumps({'job':'reporting-fixture','steps':[],'artifacts':[]}))
    image.write_text(json.dumps({'architecture':'aarch64'}));calls=[]
    vm={'state':'stopped','architecture':'aarch64','memory_mib':1024,'direct_io':True,'network':False}
    class ReachedStart(Exception):pass
    def fake_run(argv,**_kwargs):
        calls.append(argv[1]);assert argv.count('--free-page-reporting')==1
        if argv[1] in ('describe','stop'):value=vm
        elif argv[1]=='plan':value=reporting_plan
        elif argv[1]=='start':raise ReachedStart()
        else:raise AssertionError('Unexpected mocked runtime command')
        return subprocess.CompletedProcess(argv,0,json.dumps(value),'')
    original_iterdir,original_read=Path.iterdir,Path.read_text
    def isolated_listing(path):
        return iter([Path('/sys/class/net/lo')]) if str(path)=='/sys/class/net' else original_iterdir(path)
    def fixture_text(path,*args,**kwargs):
        return 'MemTotal: 5242880 kB\n' if str(path)=='/proc/meminfo' else original_read(path,*args,**kwargs)
    args=['guest_build.py','--guest','linux','--runtime','/runtime','--qemu','/qemu','--id','reporting-fixture',
          '--job',str(job),'--image',str(image),'--root',str(root/'vms'),'--output',str(root/'result'),
          '--reuse','--direct-io','--offline-guest','--free-page-reporting']
    with patch.object(sys,'argv',args),patch.object(guest_build,'require_test_container'), \
            patch.object(guest_build,'install_interrupt_handlers'),patch.object(Path,'iterdir',isolated_listing), \
            patch.object(Path,'read_text',fixture_text),patch.object(guest_build.subprocess,'run',side_effect=fake_run):
        try:guest_build.main()
        except ReachedStart:pass
        else:raise AssertionError('The mocked start boundary was not reached')
    assert calls==['describe','plan','start','stop']
windows_reporting=['guest_build.py','--guest','windows','--qemu','/qemu','--id','reporting-fixture',
                   '--job','/unused/job.json','--output','/unused/output','--free-page-reporting']
with patch.object(sys,'argv',windows_reporting),patch.object(guest_build,'require_test_container'), \
        patch.object(guest_build.subprocess,'run') as unexpected:
    try:guest_build.main()
    except ValueError as error:assert 'Linux' in str(error)
    else:raise AssertionError('Unverified Windows page reporting was accepted')
    unexpected.assert_not_called()
for plan in (['qemu','-nic'], ['qemu'], ['qemu','-nic','none'],
             ['qemu','-nodefaults','-nic','none','-nic','user'],
             ['qemu','-nodefaults','-nic','none','-net','nic'],
             ['qemu','-nodefaults','-nic','none','-device','virtio-net-pci'],
             ['qemu','-nodefaults','-nic','none','-device','unexpected-device']):
    try:
        guest_build.verify_offline_plan(plan)
    except ValueError:
        pass
    else:
        raise AssertionError('Ambiguous offline QEMU plan was accepted')

# An undeclared ELF must fail before any backend process is invoked.
with tempfile.TemporaryDirectory(dir=resources) as directory:
    root = Path(directory)
    job = root / 'job.json'
    job.write_text(json.dumps({'job': 'elf-fixture', 'steps': [], 'artifacts': []}))
    args = ['guest_build.py', '--guest', 'linux', '--runtime', '/runtime', '--qemu', '/qemu',
            '--id', 'linux-elf', '--job', str(job), '--root', str(root/'vms'),
            '--output', str(root/'result'), '--verify-elf', 'undeclared']
    original_iterdir = Path.iterdir
    def isolated_listing(path):
        return iter([Path('/sys/class/net/lo')]) if str(path)=='/sys/class/net' else original_iterdir(path)
    with patch.object(sys, 'argv', args), patch.object(guest_build, 'require_test_container'), \
            patch.object(guest_build, 'install_interrupt_handlers'), patch.object(Path, 'iterdir', isolated_listing), \
            patch.object(guest_build.subprocess, 'run') as run:
        try:
            guest_build.main()
        except ValueError as error:
            assert 'ELF artifact must be declared' in str(error)
        else:
            raise AssertionError('Undeclared ELF artifact was accepted')
        run.assert_not_called()
if os.name == 'posix':
    # A signal during the potentially long media copy must terminate the owned
    # child command, even though no guest has started yet.
    resources = Path(__file__).resolve().parents[1] / 'resources'
    with tempfile.TemporaryDirectory(dir=resources) as directory:
        root = Path(directory)
        marker = root / 'child.pid'
        argv_file = root / 'child-argv.json'
        fake = root / 'fake-runtime'
        fake.write_text('#!/usr/bin/env python3\nimport json, os, pathlib, sys, time\n'
                        'pathlib.Path(os.environ["IIV_FAKE_ARGV"]).write_text(json.dumps(sys.argv))\n'
                        'pathlib.Path(os.environ["IIV_FAKE_MARKER"]).write_text(str(os.getpid()))\n'
                        'time.sleep(60)\n')
        fake.chmod(0o700)
        job = root / 'job.json'
        job.write_text(json.dumps({'job': 'fixture', 'steps': [], 'artifacts': []}))
        script = r'''import sys
from pathlib import Path
sys.path.insert(0,sys.argv[1])
import guest_build
from test_isolation import TestInterrupted
guest_build.require_test_container=lambda _accel: None
original=Path.iterdir
def listing(path):
    if str(path)=="/sys/class/net": return iter([Path("/sys/class/net/lo")])
    return original(path)
Path.iterdir=listing
sys.argv=['guest_build.py','--guest','windows','--runtime',sys.argv[2],
          '--qemu','/unused','--id','interrupt-proof','--job',sys.argv[3],
          '--boot-iso','/unused','--payload-iso','/unused',
          '--root',sys.argv[4], '--output',sys.argv[5], '--direct-io', '--media-copy-rate', '8',
          '--tcg-cache-mib', '64', '--memory-mib', '1280']
try: guest_build.main()
except TestInterrupted: print('IIV_CREATE_INTERRUPTED')
'''
        env = dict(os.environ, IIV_FAKE_MARKER=str(marker), IIV_FAKE_ARGV=str(argv_file))
        child = subprocess.Popen([sys.executable, '-B', '-c', script,
                                  str(Path(__file__).resolve().parents[1] / 'tools'), str(fake),
                                  str(job), str(root / 'vms'), str(root / 'result')],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
        try:
            deadline = time.monotonic() + 15
            while not marker.exists() and child.poll() is None and time.monotonic() < deadline:
                time.sleep(0.05)
            assert marker.exists(), 'Fake media copy did not start'
            argv = json.loads(argv_file.read_text())
            assert '--direct-io' in argv and argv[argv.index('--media-copy-rate')+1] == '8'
            assert argv[argv.index('--tcg-cache-mib')+1] == '64'
            assert argv[argv.index('--memory')+1] == '1280'
            fake_pid = int(marker.read_text())
            child.send_signal(signal.SIGTERM)
            stdout, stderr = child.communicate(timeout=15)
            assert child.returncode == 0 and 'IIV_CREATE_INTERRUPTED' in stdout, stderr
            try:
                os.kill(fake_pid, 0)
            except ProcessLookupError:
                pass
            else:
                raise AssertionError('Interrupted media-copy child survived')
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=5)
print('Windows build VM reuse isolation contracts passed')
