#!/usr/bin/env python3
"""Exercise offline Debian input validation and bootstrap command boundaries."""
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
from prepare_linux_build_guest import validate_offline_inputs

work = Path(sys.argv[1]).resolve() / 'offline'
work.mkdir(parents=True)
payload = work / 'payload'
payload.mkdir()
archive = payload / 'sources.tar.gz'
required = ['iiSDKCore/CMakeLists.txt', 'iiJson/CMakeLists.txt',
            'iiFileProvider/Native/CMakeLists.txt', 'iiSDKBuilder/CMakeLists.txt',
            'iiVirtualizer/src/builder/CMakeLists.txt']
with tarfile.open(archive, 'w:gz') as bundle:
    for name in required:
        data = b'fixture\n'
        entry = tarfile.TarInfo('source/' + name)
        entry.size = len(data)
        bundle.addfile(entry, io.BytesIO(data))
cmake = work / 'cmake.tar.gz'
ninja = work / 'ninja'
cmake.write_bytes(b'cmake fixture')
ninja.write_bytes(b'ninja fixture')
sha = lambda p: hashlib.sha256(p.read_bytes()).hexdigest()
validate_offline_inputs(archive, cmake, sha(cmake), ninja, sha(ninja))
for tool, cmake_hash, ninja_hash in [(cmake, '0' * 64, sha(ninja)),
                                    (ninja, sha(cmake), '0' * 64)]:
    try:
        validate_offline_inputs(archive, cmake, cmake_hash, ninja, ninja_hash)
    except ValueError:
        pass
    else:
        raise AssertionError('Invalid tool digest was accepted: ' + str(tool))
unsafe = work / 'unsafe.tar.gz'
with tarfile.open(unsafe, 'w:gz') as bundle:
    for name in required + ['../escaped']:
        entry = tarfile.TarInfo('source/' + name)
        entry.size = 1
        bundle.addfile(entry, io.BytesIO(b'x'))
try:
    validate_offline_inputs(unsafe, cmake, sha(cmake), ninja, sha(ninja))
except ValueError:
    pass
else:
    raise AssertionError('Unsafe source archive was accepted')

# A fake debugfs records the disk changes; it does not mount or run a guest.
fake_debugfs = work / 'debugfs'
fake_debugfs.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$IIV_TEST_COMMANDS"\n')
fake_debugfs.chmod(0o755)
(payload / 'linux-job.json').write_text(json.dumps({'job': 'offline-fixture'}))
recipe = {'artifact_sha256': {}}
for key in ('kernel', 'initramfs', 'base_disk'):
    path = work / key
    path.write_bytes(key.encode())
    recipe[key] = str(path)
    recipe['artifact_sha256'][key] = sha(path)
image = work / 'image.json'
image.write_text(json.dumps(recipe))
output = work / 'image-output'
commands = work / 'debugfs.log'
environment = dict(os.environ, IIV_TEST_COMMANDS=str(commands))
command = [sys.executable, '-B', str(ROOT / 'tools/prepare_linux_build_guest.py'),
           '--image', str(image), '--payload', str(payload), '--output', str(output),
           '--debugfs', str(fake_debugfs), '--offline-dvd', '--cmake-archive', str(cmake),
           '--cmake-sha256', sha(cmake), '--ninja-binary', str(ninja), '--ninja-sha256', sha(ninja)]
subprocess.run(command, check=True, capture_output=True, text=True, env=environment)
calls = commands.read_text()
assert 'linux-offline-start.sh' in calls and str(cmake) in calls and str(ninja) in calls
assert json.loads((output / 'image.json').read_text())['offline_dvd'] is True
assert 'network-online.target' not in (output / 'iiv-build.service').read_text()
assert not (output / '10-iiv.network').exists()
invalid = work / 'invalid-output'
bad_command = list(command)
bad_command[bad_command.index(str(output))] = str(invalid)
bad_command[bad_command.index(sha(cmake))] = '0' * 64
assert subprocess.run(bad_command, capture_output=True, env=environment).returncode != 0
assert not invalid.exists(), 'Invalid inputs must fail before creating an image'

# Run the boot script with explicit disposable paths and command stubs. The
# fake mount and package manager verify arguments, not Debian package contents.
script = ROOT / 'example/guest-build/linux-offline-start.sh'
subprocess.run(['/bin/sh', '-n', str(script)], check=True)
base = work / 'guest'
fakebin = work / 'bin'
fakebin.mkdir()
log = work / 'guest-commands.log'
for name in ('resize2fs', 'mount', 'tar', 'install', 'cmake', 'apt-get', 'dpkg', 'sync'):
    tool = fakebin / name
    body = '#!/bin/sh\nprintf "%s\\n" "' + name + ' $*" >> "$IIV_TEST_COMMANDS"\n'
    if name == 'mount':
        body += 'if [ "${IIV_TEST_FALLBACK:-0}" = 1 ] && [ "$2" = udf ]; then exit 1; fi\n'
    if name == 'sync':
        body += ('if [ -f "$IIV_BOOTSTRAP_ROOT/ready" ]; then '
                 'printf "%s\\n" "sync ready-present" >> "$IIV_TEST_COMMANDS"; else '
                 'printf "%s\\n" "sync ready-absent" >> "$IIV_TEST_COMMANDS"; fi\n'
                 'if [ "${IIV_TEST_SYNC_FAIL:-0}" = 1 ] || '
                 '{ [ "${IIV_TEST_SYNC_FAIL_AFTER:-0}" = 1 ] && [ -f "$IIV_BOOTSTRAP_ROOT/ready" ]; }; '
                 'then exit 1; fi\n')
    if name == 'cmake':
        body += ('if [ "${IIV_TEST_REBUILD:-0}" = 1 ]; then\n'
                 '  case "$*" in *"--target iiv-build-agent"*)\n'
                 '    cat > "$IIV_BOOTSTRAP_ROOT/work/source/iiVirtualizer/src/builder/build/iiv-build-agent" <<\'IIV_TEST_AGENT\'\n'
                 '#!/bin/sh\nprintf "%s\\n" recovered-agent >> "$IIV_TEST_COMMANDS"\nIIV_TEST_AGENT\n'
                 '    chmod +x "$IIV_BOOTSTRAP_ROOT/work/source/iiVirtualizer/src/builder/build/iiv-build-agent";;\n'
                 '  esac\nfi\n')
    tool.write_text(body)
    tool.chmod(0o755)
agent = base / 'work/source/iiVirtualizer/src/builder/build/iiv-build-agent'
agent.parent.mkdir(parents=True)
agent.write_text('#!/bin/sh\nprintf "%s\\n" "agent $*" >> "$IIV_TEST_COMMANDS"\n')
agent.chmod(0o755)
env = dict(os.environ, IIV_BOOTSTRAP_ROOT=str(base), IIV_CONSOLE='/dev/null',
           IIV_ROOT_DISK='/dev/fake-root', IIV_DVD_DEVICE='/dev/fake-dvd',
           IIV_AGENT_PORT='/dev/fake-agent', IIV_TEST_COMMANDS=str(log),
           IIV_TEST_FALLBACK='1',
           PATH=str(fakebin) + os.pathsep + os.environ['PATH'])
subprocess.run(['/bin/sh', str(script)], check=True, env=env, timeout=30)
record = log.read_text()
assert 'mount -t udf ' in record and 'mount -t iso9660 ' in record, 'Debian ISO must fall back after UDF'
apt = [line for line in record.splitlines() if line.startswith('apt-get ')]
assert len(apt) == 2 and all('Dir::Etc::sourcelist=' in line and 'Dir::Etc::sourceparts=-' in line for line in apt)
assert all('Acquire::Languages=none' in line for line in apt), 'Offline apt must not require translation indexes'
assert 'dpkg --configure -a' in record and record.index('dpkg --configure -a') < record.rindex('apt-get '), \
    'An interrupted package configuration must be resumed before package installation'
assert 'http://' not in record and 'https://' not in record
assert 'file:' in (base / 'dvd.sources.list').read_text()
for project in ('iiSDKCore', 'iiFileProvider/Native', 'iiSDKBuilder', 'iiVirtualizer/src/builder'):
    assert project in record, 'Missing bootstrap project: ' + project
configures = [line for line in record.splitlines() if line.startswith('cmake -S ')]
assert len(configures) == 4 and all('-DCMAKE_CXX_FLAGS_RELEASE=-O0 -DNDEBUG' in line for line in configures)
assert any('iiFileProvider/Native' in line and '-DCMAKE_C_FLAGS_RELEASE=-O0 -DNDEBUG' in line for line in configures)
assert 'agent ' in record
assert (base / 'ready').is_file(), 'Readiness must be recorded only after a complete bootstrap'
assert 'sync ready-absent' in record and 'sync ready-present' in record, \
    'Build outputs must be synchronized before readiness and the readiness marker afterward'
assert record.index('sync ready-absent') < record.index('sync ready-present') < record.index('agent ')

# A failed durability barrier must not publish readiness or launch the agent.
log.unlink()
(base / 'ready').unlink()
env['IIV_TEST_SYNC_FAIL']='1'
assert subprocess.run(['/bin/sh',str(script)],env=env,timeout=30).returncode!=0
assert not (base/'ready').exists() and 'agent ' not in log.read_text()
env.pop('IIV_TEST_SYNC_FAIL')
log.unlink()
env['IIV_TEST_SYNC_FAIL_AFTER']='1'
assert subprocess.run(['/bin/sh',str(script)],env=env,timeout=30).returncode!=0
assert not (base/'ready').exists() and 'agent ' not in log.read_text()
env.pop('IIV_TEST_SYNC_FAIL_AFTER')

# If interrupted package configuration initially fails, resolve dependencies
# from the same offline repository and retry before any source build.
log.unlink()
(base / 'ready').unlink(missing_ok=True)
dpkg_stub=fakebin/'dpkg'
dpkg_stub.write_text('#!/bin/sh\nprintf "%s\\n" "dpkg $*" >> "$IIV_TEST_COMMANDS"\n'
                     'if [ ! -f "$IIV_TEST_DPKG_MARKER" ]; then : > "$IIV_TEST_DPKG_MARKER"; exit 1; fi\n')
dpkg_stub.chmod(0o755)
env['IIV_TEST_DPKG_MARKER']=str(work/'dpkg-repair-attempt')
subprocess.run(['/bin/sh',str(script)],check=True,env=env,timeout=30)
record=log.read_text()
assert record.count('dpkg --configure -a')==2
apt=[line for line in record.splitlines() if line.startswith('apt-get ')]
assert len(apt)==3 and ' -f install ' in apt[1] and all('Dir::Etc::sourceparts=-' in line for line in apt)
assert record.rindex('dpkg --configure -a')<record.index('cmake -S ') and (base/'ready').is_file()

log.unlink()
(base/'ready').unlink()
dpkg_stub.write_text('#!/bin/sh\nprintf "%s\\n" "dpkg $*" >> "$IIV_TEST_COMMANDS"\nexit 1\n')
apt_stub=fakebin/'apt-get'
apt_stub.write_text('#!/bin/sh\nprintf "%s\\n" "apt-get $*" >> "$IIV_TEST_COMMANDS"\n'
                    'case "$*" in *" -f install "*) exit 1;; esac\n')
assert subprocess.run(['/bin/sh',str(script)],env=env,timeout=30).returncode!=0
record=log.read_text()
assert ' -f install ' in record and 'cmake -S ' not in record and 'agent ' not in record
assert not (base/'ready').exists(), 'Failed repair cannot mark the guest ready'
apt_stub.write_text('#!/bin/sh\nprintf "%s\\n" "apt-get $*" >> "$IIV_TEST_COMMANDS"\n')
dpkg_stub.write_text('#!/bin/sh\nprintf "%s\\n" "dpkg $*" >> "$IIV_TEST_COMMANDS"\n')

(base/'ready').touch()

# On subsequent boots a new job medium is used without reinstalling packages.
log.unlink()
stage = base / 'dvd/IIVJOB/stage.sh'
stage.parent.mkdir(parents=True)
stage.write_text('#!/bin/sh\nprintf "%s\\n" "reused-job" >> "$IIV_TEST_COMMANDS"\n')
subprocess.run(['/bin/sh', str(script)], check=True, env=env, timeout=30)
record = log.read_text()
assert 'reused-job' in record and 'apt-get ' not in record and 'cmake ' not in record

# A zero-length executable left after an interrupted shutdown cannot represent
# a ready worker. Rebuild the owned target before processing an existing job.
log.unlink()
stage.unlink()
(base / 'dvd/dists/trixie').mkdir(parents=True)
agent.write_bytes(b'')
env['IIV_TEST_REBUILD']='1'
subprocess.run(['/bin/sh',str(script)],check=True,env=env,timeout=30)
record=log.read_text()
assert '--target clean' in record and '--target iiv-build-agent' in record and 'recovered-agent' in record
assert 'apt-get ' not in record and 'sync ready-present' in record
env.pop('IIV_TEST_REBUILD')

# A failed repair cannot run an empty worker or claim that the job completed.
log.unlink()
agent.write_bytes(b'')
assert subprocess.run(['/bin/sh',str(script)],env=env,timeout=30).returncode!=0
assert 'recovered-agent' not in log.read_text()
assert not (base / 'ready').exists(), 'A failed worker repair must revoke readiness'

# A package installation failure must prevent every build and agent execution.
log.unlink()
(base / 'ready').unlink(missing_ok=True)
apt_stub = fakebin / 'apt-get'
apt_stub.write_text('#!/bin/sh\nprintf "%s\\n" "apt-get $*" >> "$IIV_TEST_COMMANDS"\nexit 1\n')
apt_stub.chmod(0o755)
assert subprocess.run(['/bin/sh', str(script)], env=env, timeout=30).returncode != 0
record = log.read_text()
assert 'apt-get ' in record and 'cmake ' not in record and 'agent ' not in record
print('Offline source validation, private disk preparation and bootstrap command boundaries passed')
