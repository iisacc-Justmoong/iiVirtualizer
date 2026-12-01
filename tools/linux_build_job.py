#!/usr/bin/env python3
"""Stage a trusted, independent Linux job for an installed build guest."""
import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys
import uuid

from prepare_build_payload import snapshot
from prepare_os_guests import generated_path
from windows_build_job import checked_recipe


DEFAULT_PATH = '/opt/iiv/sdk/bin:/opt/iiv/tools/cmake/bin:/opt/iiv/tools/bin:/usr/bin:/bin'


def stage_job(source, recipe, output):
    """Copy caller-owned sources and make a private, uniquely identified job.

    The recipe remains argv data for the guest worker; it is never interpolated
    into a shell script. Existing output and source files are not modified.
    """
    steps, artifacts = checked_recipe(recipe)
    for original, step in zip(recipe['steps'], steps):
        if 'path' not in original:
            step['path'] = DEFAULT_PATH
    source = Path(source).resolve(strict=True)
    output = generated_path(output)
    if not source.is_dir() or source == output or source in output.parents:
        raise ValueError('Source must be a directory outside the job output')
    if output.exists():
        raise ValueError('Choose a fresh job output directory')
    identity = uuid.uuid4().hex
    job = {'job': identity, 'workspace': '/opt/iiv/jobs/' + identity,
           'steps': steps, 'artifacts': artifacts}
    encoded = (json.dumps(job, indent=2) + '\n').encode('utf-8')
    if len(encoded) > 65536:
        raise ValueError('Job manifest exceeds the worker limit')
    output.mkdir(parents=True, mode=0o700)
    try:
        media = output / 'media/IIVJOB'
        media.mkdir(parents=True)
        inventory = snapshot(source, media / 'source')
        if not inventory:
            raise ValueError('The source snapshot contains no files')
        (media / 'job.json').write_bytes(encoded)
        (output / 'job.json').write_bytes(encoded)
        (output / 'source-manifest.json').write_text(json.dumps(inventory, indent=2) + '\n')
        # Only the generated hexadecimal identity enters this script. The
        # caller's executable names and arguments stay in the JSON manifest.
        lines = ['#!/bin/sh', 'set -eu',
                 'IIV_BASE=${IIV_BOOTSTRAP_ROOT:-/opt/iiv}',
                 'IIV_AGENT_PORT=${IIV_AGENT_PORT:-/dev/virtio-ports/org.iisacc.agent}',
                 'IIV_MEDIA=$(dirname "$0")',
                 'IIV_JOB="$IIV_BASE/jobs/' + identity + '"',
                 '[ ! -e "$IIV_JOB" ] && [ ! -L "$IIV_JOB" ]',
                 'mkdir -p "$IIV_BASE/jobs"', 'mkdir "$IIV_JOB"', 'mkdir "$IIV_JOB/source"',
                 'cp -R "$IIV_MEDIA/source/." "$IIV_JOB/source/"',
                 'cp "$IIV_MEDIA/job.json" "$IIV_JOB/job.json"',
                 'exec "$IIV_BASE/work/source/iiVirtualizer/src/builder/build/iiv-build-agent" '
                 '"$IIV_JOB/job.json" "$IIV_AGENT_PORT"']
        (media / 'stage.sh').write_text('\n'.join(lines) + '\n')
    except BaseException:
        shutil.rmtree(output)
        raise
    return {'job': identity, 'workspace': job['workspace'], 'output': str(output),
            'job_manifest': str(output / 'job.json'), 'files': len(inventory)}


def make_iso(output):
    """Package a staged job as a read-only ISO without starting the guest."""
    output = Path(output)
    image = output / 'linux-job.iso'
    if sys.platform == 'darwin':
        command = ['hdiutil', 'makehybrid', '-udf', '-udf-version', '1.02', '-udf-volume-name', 'IIVJOB',
                   '-iso', '-joliet', '-iso-volume-name', 'IIVJOB', '-joliet-volume-name', 'IIVJOB',
                   '-o', str(image), str(output / 'media')]
    else:
        maker = shutil.which('genisoimage')
        if not maker:
            raise RuntimeError('genisoimage is required to make a job ISO on this host')
        command = [maker, '-quiet', '-udf', '-R', '-J', '-iso-level', '3', '-V', 'IIVJOB',
                   '-o', str(image), str(output / 'media')]
    subprocess.run(command, check=True)
    return image


def main():
    """Stage and package one explicitly supplied source and build recipe."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--recipe', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    result = stage_job(args.source, json.loads(args.recipe.read_text()), args.output)
    result['iso'] = str(make_iso(result['output']))
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
