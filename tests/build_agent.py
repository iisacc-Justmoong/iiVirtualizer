#!/usr/bin/env python3
import base64
import json
import os
from pathlib import Path
import subprocess
import sys
import time
if sys.platform != 'win32':
    import pty
    import select
    import tty

exe=Path(sys.argv[1]).resolve();root=Path(sys.argv[2]).resolve()/str(time.time_ns())[-8:]
root.mkdir(parents=True)
payload=bytes(range(256))*97
(root/'artifact.bin').write_bytes(payload)
def run(job):
    p=root/'job.json';p.write_text(json.dumps(job))
    result=subprocess.run([str(exe),str(p),'stdio'],capture_output=True,text=True,timeout=15)
    events=[json.loads(line[6:]) for line in result.stdout.splitlines() if line.startswith('IIVB1 ')]
    assert all(e['job']==job['job'] for e in events)
    return result,events
job={'job':'native-contract','workspace':str(root),'steps':[{'argv':[sys.executable,'-c','print("worker-ran")'],'timeout_ms':5000}],'artifacts':['artifact.bin']}
r,e=run(job);assert r.returncode==0 and e[-1]['kind']=='complete',r.stderr
assert b'worker-ran' in b''.join(base64.b64decode(x['data']) for x in e if x['kind']=='log')
assert b''.join(base64.b64decode(x['data']) for x in e if x['kind']=='chunk')==payload
job['artifacts']=['../outside'];r,e=run(job);assert r.returncode!=0 and e[-1]['kind']=='error'
job['artifacts']=[];job['steps'][0]['argv']=[sys.executable,'-c','raise SystemExit(7)']
r,e=run(job);assert r.returncode!=0 and e[-1]['kind']=='failed' and any(x.get('code')==7 for x in e)
job['steps'][0]['argv']=[sys.executable,'-c','import time; time.sleep(10)'];job['steps'][0]['timeout_ms']=20
r,e=run(job);assert r.returncode!=0 and e[-1]['kind']=='failed'
# TCG builds can need longer than an hour for one compiler step. The worker
# still requires a finite, bounded deadline and rejects an out-of-range value
# before attempting to start the command.
job['steps'][0]['argv']=[sys.executable,'-c','print("long-deadline-accepted")']
for milliseconds in (3600001, 86400000):
    job['steps'][0]['timeout_ms']=milliseconds
    r,e=run(job);assert r.returncode==0 and e[-1]['kind']=='complete',r.stderr
    assert b'long-deadline-accepted' in b''.join(base64.b64decode(x['data']) for x in e if x['kind']=='log')
for milliseconds in (0, 86400001):
    job['steps'][0]['timeout_ms']=milliseconds
    r,e=run(job);assert r.returncode!=0 and e[-1]['kind']=='error'
    assert not any(x['kind']=='step' for x in e)

invalid_marker=root/'invalid-shutdown-marker'
invalid_job={'job':'invalid-shutdown','workspace':str(root),'steps':[{
    'argv':[sys.executable,'-c','from pathlib import Path; Path('+repr(str(invalid_marker))+').touch()'],
    'timeout_ms':5000}],'artifacts':[]}
for invalid in ({'uuid':'wrong','argv':['/bin/true']},
                {'uuid':'12345678-1234-4234-9234-123456789abc','argv':['relative-command']},
                {'uuid':'12345678-1234-4234-9234-123456789abc','argv':['/bin/true'],'environment':{'BAD=NAME':'x'}},
                {'uuid':'12345678-1234-4234-9234-123456789abc','argv':['/bin/true'],'environment':{'A':'x\0y'}},
                {'uuid':'12345678-1234-4234-9234-123456789abc','argv':['/bin/true'],'environment':{'Path':'x','PATH':'y'}},
                {'uuid':'12345678-1234-4234-9234-123456789abc','argv':['/bin/true'],'extra':True}):
    r,e=run({**invalid_job,'shutdown':invalid})
    assert r.returncode!=0 and not e and not invalid_marker.exists(), 'Invalid shutdown must fail before the job runs'

# A trusted Linux job can opt into an explicit shutdown command. An arbitrary
# UUID must not authorize it, and the response must precede the requested
# command. The pseudo-terminal substitutes for the guest's serial channel.
def shutdown_channel(fail_step=False,artifact_error=False,shutdown_failure=False,explicit_environment=False):
    master,slave=pty.openpty();tty.setraw(slave)
    uid='12345678-1234-4234-9234-123456789abc'
    marker=root/('explicit-environment-shutdown-marker' if explicit_environment else 'command-failure-shutdown-marker' if shutdown_failure else 'artifact-shutdown-marker' if artifact_error else 'failed-shutdown-marker' if fail_step else 'shutdown-marker')
    task={'job':'shutdown-contract','workspace':str(root),'steps':[{
        'argv':[sys.executable,'-c','raise SystemExit(7)' if fail_step else 'print("done")'],
        'timeout_ms':5000}],'artifacts':['../outside'] if artifact_error else [],
        'shutdown':{'uuid':uid,'argv':[sys.executable,'-c',
                    'raise SystemExit(19)' if shutdown_failure else
                    'import os; from pathlib import Path; Path('+repr(str(marker))+').write_text('
                    'os.environ.get("IIV_SHUTDOWN_SENTINEL", "absent"))']}}
    if explicit_environment:task['shutdown']['environment']={'IIV_SHUTDOWN_SENTINEL':'authorized'}
    jobfile=root/('shutdown-artifact.json' if artifact_error else 'shutdown-failure.json' if fail_step else 'shutdown-success.json')
    jobfile.write_text(json.dumps(task))
    child=subprocess.Popen([str(exe),str(jobfile),os.ttyname(slave)],stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                           env=dict(os.environ,IIV_SHUTDOWN_SENTINEL='must-not-be-inherited'))
    pending=b'';events=[]
    def receive_until(predicate,seconds=8):
        nonlocal pending
        end=time.monotonic()+seconds
        while time.monotonic()<end:
            if b'\n' in pending:
                line,pending=pending.split(b'\n',1)
                if line.startswith(b'IIVB1 '):events.append(json.loads(line[6:]))
                if predicate(line):return line
                continue
            readable,_,_=select.select([master],[],[],max(0,end-time.monotonic()))
            if readable:pending+=os.read(master,65536)
        raise AssertionError('Timed out waiting for the guest shutdown protocol')
    try:
        kind='error' if artifact_error else 'failed' if fail_step else 'complete'
        receive_until(lambda line: line.startswith(b'IIVB1 ') and json.loads(line[6:]).get('kind')==kind)
        os.write(master,b'IIV1 00000000-0000-4000-8000-000000000000 shutdown\n')
        time.sleep(0.1)
        assert not marker.exists(), 'A foreign UUID triggered the shutdown command'
        os.write(master,('IIV1 '+uid+' shutdown\n').encode())
        reply=receive_until(lambda line: line.startswith(b'IIV1 '))
        assert reply==('IIV1 '+uid+' STOPPING').encode(),reply
        if shutdown_failure:
            failure=receive_until(lambda line: line.startswith(b'IIVB1 ') and json.loads(line[6:]).get('kind')=='error')
            assert 'code 19' in json.loads(failure[6:])['message'], 'Shutdown exit detail was lost'
        assert child.wait(timeout=8)==(2 if artifact_error or shutdown_failure else 1 if fail_step else 0)
        if not shutdown_failure:
            assert marker.read_text()==('authorized' if explicit_environment else 'absent'), 'Shutdown environment was not explicitly isolated'
    finally:
        if child.poll() is None:child.kill();child.wait()
        os.close(master);os.close(slave)

def shutdown_with_removed_workspace():
    """A completed job cannot acknowledge a shutdown it cannot launch."""
    master,slave=pty.openpty();tty.setraw(slave)
    uid='12345678-1234-4234-9234-123456789abc'
    workspace=root/'removed-shutdown-workspace';workspace.mkdir()
    marker=root/'removed-workspace-shutdown-marker'
    task={'job':'removed-workspace','workspace':str(workspace),'steps':[{
        'argv':[sys.executable,'-c','import os,shutil; shutil.rmtree(os.getcwd())'],
        'timeout_ms':5000}],'artifacts':[],
        'shutdown':{'uuid':uid,'argv':[sys.executable,'-c',
                    'from pathlib import Path; Path('+repr(str(marker))+').touch()']}}
    jobfile=root/'removed-workspace-job.json';jobfile.write_text(json.dumps(task))
    child=subprocess.Popen([str(exe),str(jobfile),os.ttyname(slave)],stdout=subprocess.PIPE,stderr=subprocess.PIPE)
    pending=b''
    def line():
        nonlocal pending
        deadline=time.monotonic()+8
        while time.monotonic()<deadline:
            if b'\n' in pending:
                value,pending=pending.split(b'\n',1);return value
            readable,_,_=select.select([master],[],[],max(0,deadline-time.monotonic()))
            if readable:pending+=os.read(master,65536)
        raise AssertionError('Timed out waiting for shutdown fixture')
    try:
        while True:
            value=line()
            if value.startswith(b'IIVB1 ') and json.loads(value[6:]).get('kind')=='complete':break
        assert not workspace.exists(), 'The test did not remove its own workspace'
        os.write(master,('IIV1 '+uid+' shutdown\n').encode())
        reply=line()
        assert reply==('IIV1 '+uid+' REJECTED').encode(),reply
        error=line()
        assert error.startswith(b'IIVB1 ') and json.loads(error[6:]).get('kind')=='error',error
        assert child.wait(timeout=8)==2 and not marker.exists()
    finally:
        if child.poll() is None:child.kill();child.wait()
        os.close(master);os.close(slave)

if sys.platform != 'win32':
    shutdown_channel()
    shutdown_channel(fail_step=True)
    shutdown_channel(artifact_error=True)
    shutdown_channel(shutdown_failure=True)
    shutdown_channel(explicit_environment=True)
    shutdown_with_removed_workspace()
print('Native SDK process execution, streamed binary artifacts, failure and deadline contracts passed')
