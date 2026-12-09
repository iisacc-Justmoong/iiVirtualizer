#!/usr/bin/env python3
"""Install the native build bootstrap into a private Debian image snapshot."""
import argparse
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import tarfile
from prepare_os_guests import ROOT,debugfs,digest,generated_path,quote
from resource_paths import dependency_root


def validate_offline_inputs(sources, cmake, cmake_sha256, ninja, ninja_sha256):
    """Validate caller-owned, offline inputs before creating a guest image.

    The source archive must be a regular, traversal-free snapshot containing
    the projects used by the bootstrap. Tool checksums are explicit inputs;
    this function never downloads packages or modifies the supplied files.
    """
    for name, path, expected in [('CMake', cmake, cmake_sha256), ('Ninja', ninja, ninja_sha256)]:
        path = Path(path)
        if (path.is_symlink() or not path.is_file() or path.stat().st_size == 0 or
                not isinstance(expected, str) or not re.fullmatch(r'[0-9a-f]{64}', expected) or
                digest(path) != expected):
            raise ValueError(name + ' offline tool checksum mismatch')
    sources = Path(sources)
    if sources.is_symlink() or not sources.is_file():
        raise ValueError('Offline source archive must be a regular file')
    required = {'source/iiSDKCore/CMakeLists.txt', 'source/iiJson/CMakeLists.txt',
                'source/iiFileProvider/Native/CMakeLists.txt', 'source/iiSDKBuilder/CMakeLists.txt',
                'source/iiVirtualizer/src/builder/CMakeLists.txt'}
    seen = set()
    with tarfile.open(sources, 'r:gz') as archive:
        for member in archive:
            path = PurePosixPath(member.name)
            if (path.is_absolute() or not path.parts or path.parts[0] != 'source' or
                    '..' in path.parts or '\\' in member.name or not (member.isfile() or member.isdir())):
                raise ValueError('Unsafe source archive entry')
            if member.isfile():
                seen.add(str(path))
    if not required <= seen:
        raise ValueError('Offline source archive lacks required build projects')


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--image',type=Path,required=True)
    parser.add_argument('--payload',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--debugfs',type=Path,default=dependency_root(ROOT)/'e2fsprogs-1.47.2/build/debugfs/debugfs')
    parser.add_argument('--offline-dvd',action='store_true',help='Prepare an offline Debian DVD build bootstrap')
    parser.add_argument('--cmake-archive',type=Path)
    parser.add_argument('--cmake-sha256')
    parser.add_argument('--ninja-binary',type=Path)
    parser.add_argument('--ninja-sha256')
    args=parser.parse_args();output=generated_path(args.output)
    if output.exists():raise ValueError('Use a fresh resource image output')
    offline_inputs=(args.cmake_archive,args.cmake_sha256,args.ninja_binary,args.ninja_sha256)
    if args.offline_dvd:
        if any(value is None for value in offline_inputs):
            raise ValueError('Offline DVD mode requires CMake and Ninja files with SHA-256 values')
        validate_offline_inputs(args.payload/'sources.tar.gz',*offline_inputs)
    elif any(value is not None for value in offline_inputs):
        raise ValueError('Offline tools require --offline-dvd')
    recipe=json.loads(args.image.read_text())
    for key,value in recipe['artifact_sha256'].items():
        if digest(recipe[key])!=value:raise ValueError('Base image changed: '+key)
    output.mkdir(parents=True);disk=output/'root.raw'
    clone=subprocess.run(['cp','-c',recipe['base_disk'],str(disk)],capture_output=True)
    if clone.returncode:shutil.copyfile(recipe['base_disk'],disk)
    tool=args.debugfs.resolve()
    def command(text):return debugfs(tool,disk,text,True)
    for folder in ['/opt/iiv','/opt/iiv/work']:
        command('mkdir '+folder)
    bootstrap='linux-offline-start.sh' if args.offline_dvd else 'linux-start.sh'
    files=[(args.payload/'sources.tar.gz','/opt/iiv/sources.tar.gz'),
                          (args.payload/'linux-job.json','/opt/iiv/job.json'),
                          (ROOT/'example/guest-build'/bootstrap,'/usr/local/sbin/iiv-build-start')]
    if args.offline_dvd:
        files += [(args.cmake_archive,'/opt/iiv/cmake.tar.gz'),(args.ninja_binary,'/opt/iiv/ninja')]
    for source,target in files:
        command('write '+quote(source.resolve())+' '+target)
    unit=output/'iiv-build.service'
    ordering=('After=local-fs.target\n' if args.offline_dvd else
              'After=network-online.target\nWants=network-online.target\n')
    unit.write_text('[Unit]\nDescription=Native iiSDK guest build\n'+ordering+
                    '[Service]\nType=simple\nExecStart=/bin/sh /usr/local/sbin/iiv-build-start\nTimeoutStartSec=infinity\n'
                    '[Install]\nWantedBy=multi-user.target\n')
    command('write '+quote(unit)+' /etc/systemd/system/iiv-build.service')
    if not args.offline_dvd:
        network=output/'10-iiv.network';network.write_text('[Match]\nName=en* eth*\n[Network]\nDHCP=ipv4\nIPv6AcceptRA=no\n')
        command('write '+quote(network)+' /etc/systemd/network/10-iiv.network')
    command('symlink /etc/systemd/system/multi-user.target.wants/iiv-build.service /etc/systemd/system/iiv-build.service')
    recipe['base_disk']=str(disk);recipe['artifact_sha256']['base_disk']=digest(disk)
    recipe['build_job']=json.loads((args.payload/'linux-job.json').read_text())['job']
    if args.offline_dvd:recipe['offline_dvd']=True
    (output/'image.json').write_text(json.dumps(recipe,indent=2)+'\n')
    print(json.dumps({'image':str(output/'image.json'),'job':recipe['build_job']},indent=2))

if __name__=='__main__':main()
