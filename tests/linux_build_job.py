#!/usr/bin/env python3
"""Check repeatable, private Linux build-job staging without starting a VM."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
from linux_build_job import make_iso, stage_job

root = Path(sys.argv[1]).resolve()
source = root / 'linux-project'
source.mkdir()
(source / 'CMakeLists.txt').write_text('project(example)\n')
(source / 'main.cpp').write_text('int main() { return 0; }\n')
(source / 'build').mkdir()
(source / 'build' / 'old').write_text('excluded')
(source / 'link').symlink_to(source / 'main.cpp')
recipe = {'steps': [{'argv': ['cmake', '-S', 'source', '-B', 'source/build'], 'timeout_ms': 60000},
                    {'argv': ['cmake', '--build', 'source/build'], 'timeout_ms': 60000}],
          'artifacts': ['source/build/app']}
result = stage_job(source, recipe, root / 'linux-job')
staged = root / 'linux-job/media/IIVJOB'
job = json.loads((staged / 'job.json').read_text())
assert job['job'] == result['job'] and job['workspace'] == '/opt/iiv/jobs/' + result['job']
assert job['steps'][0]['argv'] == recipe['steps'][0]['argv']
assert job['steps'][0]['path'].startswith('/opt/iiv/sdk/bin:')
assert (staged / 'source/main.cpp').read_text() == (source / 'main.cpp').read_text()
assert not (staged / 'source/build').exists() and not (staged / 'source/link').exists()
script = (staged / 'stage.sh').read_text()
assert result['job'] in script and 'iiv-build-agent' in script and '$IIV_AGENT_PORT' in script
assert 'cmake' not in script, 'Recipe commands must remain data in the job manifest'
if sys.platform != 'win32':assert (root / 'linux-job').stat().st_mode & 0o077 == 0

# Exercise staging in a disposable guest directory with a fake worker. The
# command recipe must remain data, and replay must not overwrite the first job.
guest = root / 'guest'
agent = guest / 'work/source/iiVirtualizer/src/builder/build/iiv-build-agent'
agent.parent.mkdir(parents=True)
agent.write_text('#!/bin/sh\nprintf "%s\\n" "$*" > "$IIV_AGENT_RECORD"\n')
agent.chmod(0o755)
record = root / 'agent-record'
environment = dict(os.environ, IIV_BOOTSTRAP_ROOT=str(guest), IIV_AGENT_PORT='/dev/test-agent',
                   IIV_AGENT_RECORD=str(record))
subprocess.run(['/bin/sh', str(staged / 'stage.sh')], env=environment, check=True)
job_root = guest / 'jobs' / result['job']
assert (job_root / 'source/main.cpp').read_text() == (source / 'main.cpp').read_text()
assert (job_root / 'job.json').read_bytes() == (staged / 'job.json').read_bytes()
assert '/dev/test-agent' in record.read_text()
assert subprocess.run(['/bin/sh', str(staged / 'stage.sh')], env=environment).returncode != 0

# A Linux job must preserve a long step deadline rather than silently
# truncating it while reusing the common Windows/Linux recipe validation.
long_recipe = {'steps': [{'argv': ['compiler'], 'timeout_ms': 21600000}], 'artifacts': []}
long_result = stage_job(source, long_recipe, root / 'linux-long-job')
long_job = json.loads((root / 'linux-long-job/media/IIVJOB/job.json').read_text())
assert long_job['job'] == long_result['job'] and long_job['steps'][0]['timeout_ms'] == 21600000

# Shutdown is an explicit, VM-bound capability. Its argv remains JSON data
# and malformed authority must fail before creating any job output.
shutdown={'uuid':'12345678-1234-4234-9234-123456789abc',
          'argv':['/usr/bin/systemctl','--no-block','poweroff'],'environment':{'IIV_STOP_MODE':'explicit'}}
with_shutdown={**recipe,'shutdown':shutdown}
result_shutdown=stage_job(source,with_shutdown,root/'linux-shutdown-job')
assert json.loads(Path(result_shutdown['job_manifest']).read_text())['shutdown']==shutdown
for bad_shutdown in ({'uuid':'bad','argv':['/usr/bin/systemctl','poweroff']},
                     {'uuid':shutdown['uuid'],'argv':['systemctl','poweroff']},
                     {'uuid':shutdown['uuid'],'argv':[]},
                     {'uuid':shutdown['uuid'],'argv':['/bin/true'],'environment':{'bad=key':'x'}},
                     {'uuid':shutdown['uuid'],'argv':['/bin/true'],'extra':True}):
    try:stage_job(source,{**recipe,'shutdown':bad_shutdown},root/'invalid-shutdown')
    except ValueError:pass
    else:raise AssertionError('Invalid shutdown authority was accepted')
    assert not (root/'invalid-shutdown').exists()

if sys.platform == 'darwin' or shutil.which('genisoimage'):
    image = make_iso(root / 'linux-job')
    with image.open('rb') as stream:
        stream.seek(32769)
        assert stream.read(5) == b'CD001'
        stream.seek(0)
        descriptors = stream.read(1024 * 1024)
        assert b'NSR02' in descriptors or b'NSR03' in descriptors, 'The job medium must contain UDF'
for bad in [{'steps': [], 'artifacts': []},
            {'steps': [{'argv': ['compiler'], 'timeout_ms': 1}], 'artifacts': ['../escape']},
            {'steps': [{'argv': 'not an array', 'timeout_ms': 1}], 'artifacts': []}]:
    try:stage_job(source, bad, root / 'bad-linux')
    except ValueError:pass
    else:raise AssertionError('Invalid recipe accepted')
    assert not (root / 'bad-linux').exists()
print('Reusable Linux job staging contracts passed')
