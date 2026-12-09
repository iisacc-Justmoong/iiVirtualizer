#!/usr/bin/env python3
"""Exercise the installed Python-facing VM lifecycle without booting a guest."""
import json
import os
from pathlib import Path
import sys

root = Path(sys.argv[2]).resolve()
sys.path.insert(0, os.environ.get('IIV_PYTHON_API_PATH', str(Path(__file__).resolve().parents[1] / 'src/python')))
from ii_virtualizer import Virtualizer, VirtualizerError

installer, payload, replacement = (root / name for name in ('installer.iso', 'payload.iso', 'next.iso'))
installer.write_bytes(b'installer fixture')
payload.write_bytes(b'first job')
replacement.write_bytes(b'next job')
api = Virtualizer(sys.argv[1], root / 'vms', tcg_cache_mib=64)
vm = api.create_windows('python-windows', installer, payload, disk_mib=16, media_copy_rate=4,
                        direct_io=True, accelerator='tcg', clone_media=True)
assert vm['state'] == 'stopped' and vm['boot_mode'] == 'disk'
assert vm['guest_channel'] == 'serial' and vm['boot_disk_first'] and vm['direct_io']
buffered = api.set_io_mode('python-windows', 'buffered')
assert buffered['uuid'] == vm['uuid'] and buffered['direct_io'] is False
buffered_plan = api.plan('python-windows')
buffered_nodes = [json.loads(buffered_plan[i+1]) for i, value in enumerate(buffered_plan) if value == '-blockdev']
buffered_data = next(node for node in buffered_nodes if node['node-name'] == 'data')
assert buffered_data['file'].get('cache', {}).get('direct', False) is False
assert buffered_data['file'].get('cache', {}).get('no-flush', False) is False
direct = api.set_io_mode('python-windows', 'direct')
assert direct['uuid'] == vm['uuid'] and direct['direct_io'] is True
direct_plan = api.plan('python-windows')
direct_nodes = [json.loads(direct_plan[i+1]) for i, value in enumerate(direct_plan) if value == '-blockdev']
direct_data = next(node for node in direct_nodes if node['node-name'] == 'data')
assert direct_data['file']['cache'] == {'direct': True, 'no-flush': False}
try:
    api.set_io_mode('python-windows', 'unbounded')
except ValueError:
    pass
else:
    raise AssertionError('Invalid I/O mode accepted')
plan = api.plan('python-windows')
assert plan[plan.index('-accel')+1] == 'tcg,tb-size=64'
updated = api.replace_payload('python-windows', replacement)
assert updated['uuid'] == vm['uuid']
assert Path(updated['payload_iso']).read_bytes() == b'next job'
assert api.describe('python-windows')['uuid'] == vm['uuid']
assert api.remove('python-windows')['removed'] == 'python-windows'
kernel, initramfs = root/'linux-kernel', root/'linux-initramfs'
kernel.write_bytes(b'kernel fixture')
initramfs.write_bytes(b'initramfs fixture')
base_disk = root/'linux-base.raw'
base_disk.write_bytes(b'base fixture')
linux = api.create_linux('python-linux', kernel, initramfs, base_disk=base_disk,
                         payload_iso=payload, kernel_args='console=ttyAMA0',
                         disk_mib=16, accelerator='tcg', direct_io=True,
                         clone_base=True, clone_media=True)
assert linux['state']=='stopped' and linux['boot_mode']=='kernel' and linux['direct_io']
assert not linux['network'] and Path(linux['payload_iso']).read_bytes()==b'first job'
linux_plan=api.plan('python-linux')
assert 'virtio-blk-pci,drive=payload' in linux_plan
assert linux_plan[linux_plan.index('-append')+1]=='console=ttyAMA0'
assert 'virtio-balloon-pci,free-page-reporting=on' not in linux_plan
reporting_api=Virtualizer(sys.argv[1],root/'vms',tcg_cache_mib=64,free_page_reporting=True)
reporting_plan=reporting_api.plan('python-linux')
assert reporting_plan.count('virtio-balloon-pci,free-page-reporting=on')==1
assert reporting_plan[reporting_plan.index('virtio-balloon-pci,free-page-reporting=on')-1]=='-device'
with (Path(linux['directory'])/'data.raw').open('r+b') as volume:
    assert volume.read(12)==b'base fixture'
    volume.seek(0)
    volume.write(b'changed')
assert base_disk.read_bytes()==b'base fixture'
assert api.replace_payload('python-linux',replacement)['uuid']==linux['uuid']
assert Path(linux['payload_iso']).read_bytes()==b'next job'
assert api.remove('python-linux')['removed']=='python-linux'
assert kernel.read_bytes()==b'kernel fixture' and initramfs.read_bytes()==b'initramfs fixture'
try:
    api.describe('python-windows')
except VirtualizerError as error:
    assert error.returncode != 0
else:
    raise AssertionError('Missing VM did not surface an error')
assert installer.read_bytes() == b'installer fixture' and payload.read_bytes() == b'first job'
for invalid in (-1, 1025, True, '64'):
    try:
        Virtualizer(sys.argv[1], root / 'vms', tcg_cache_mib=invalid)
    except ValueError:
        pass
    else:
        raise AssertionError('Invalid TCG cache size accepted')
for invalid in (1,None,'true'):
    try:
        Virtualizer(sys.argv[1],root/'vms',free_page_reporting=invalid)
    except ValueError:
        pass
    else:
        raise AssertionError('Non-boolean free-page reporting option accepted')
print('Python VM control and payload replacement passed')
