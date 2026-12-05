#!/usr/bin/env python3
"""An installed shared runtime must find its declared SDK dependencies.

The fixture owns its temporary prefix under resources. It invokes only the
read-only help command and never creates or starts a virtual machine.
"""
import os
from pathlib import Path
import subprocess
import sys
import tempfile


cmake, build, resources = sys.argv[1:]
environment = dict(os.environ)
for name in ('DYLD_LIBRARY_PATH', 'DYLD_FRAMEWORK_PATH', 'DYLD_FALLBACK_LIBRARY_PATH', 'LD_LIBRARY_PATH'):
    environment.pop(name, None)
with tempfile.TemporaryDirectory(prefix='installed-runtime-', dir=resources) as temporary:
    prefix = Path(temporary)
    subprocess.run([cmake, '--install', build, '--prefix', str(prefix)], check=True,
                   capture_output=True, text=True, env=environment, timeout=120)
    result = subprocess.run([str(prefix / 'bin/iivirtualizer'), '--help'],
                            capture_output=True, text=True, env=environment, timeout=30)
    if result.returncode or 'iiVirtualizer' not in result.stdout:
        raise RuntimeError('Installed runtime could not load its declared dependencies: ' + result.stderr[-4000:])
print('Installed shared runtime dependency resolution passed')
