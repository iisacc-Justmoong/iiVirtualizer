#!/usr/bin/env python3
"""Exercise a slow daemon retaining inherited streams without booting a VM."""
import json
from pathlib import Path
import subprocess
import sys
import textwrap

binary = Path(sys.argv[1]).resolve()
work = Path(sys.argv[2]).resolve()
root = work / 's'
kernel, initramfs = work / 'kernel', work / 'initramfs'
kernel.write_bytes(b'fixture')
initramfs.write_bytes(b'fixture')
fake = work / 'fake-qemu'
fake.write_text(textwrap.dedent('''\
    #!/usr/bin/env python3
    import json, os, socket, sys, threading
    args = sys.argv[1:]
    endpoint = args[args.index('-qmp') + 1].split(',')[0][5:]
    identity = args[args.index('-uuid') + 1]
    pidfile = args[args.index('-pidfile') + 1]
    read_fd, write_fd = os.pipe()
    child = os.fork()
    if child:
        os.close(write_fd)
        os.read(read_fd, 1)
        os._exit(0)
    os.close(read_fd)
    os.setsid()
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(endpoint)
    server.listen(8)
    server.settimeout(15)
    with open(pidfile, 'w') as f: f.write(str(os.getpid()))
    os.write(write_fd, b'1')
    os.close(write_fd)
    # A real daemon can keep its inherited output open during slow startup.
    # Close it later so a failed test cannot leave a permanent pipe holder.
    def close_streams():
        for fd in (1, 2):
            try: os.close(fd)
            except OSError: pass
    timer = threading.Timer(4, close_streams)
    timer.daemon = True
    timer.start()
    try:
        while True:
            connection, _ = server.accept()
            with connection:
                io = connection.makefile('rwb', buffering=0)
                io.write(b'{"QMP":{}}\\n')
                for _ in range(3):
                    line = io.readline()
                    if not line: break
                    cmd = json.loads(line)
                    action = cmd['execute']
                    value = {'UUID': identity} if action == 'query-uuid' else {'running': True} if action == 'query-status' else {}
                    io.write((json.dumps({'return': value, 'id': cmd['id']}) + '\\n').encode())
                    if action == 'quit': os._exit(0)
    except (OSError, TimeoutError):
        pass
    finally:
        server.close()
    '''))
fake.chmod(0o755)


def run(*args):
    return subprocess.run([str(binary), *map(str, args), '--root', str(root),
                           '--qemu-aarch64', str(fake), '--startup-timeout', '15',
                           '--control-timeout', '10'], capture_output=True, text=True, timeout=25)


created = run('create', 'daemon', '--arch', 'aarch64', '--accel', 'tcg', '--kernel', kernel,
              '--initramfs', initramfs, '--memory', '64', '--disk', '16')
assert created.returncode == 0, created.stderr
started = None
try:
    started = run('start', 'daemon')
    assert started.returncode == 0, started.stderr
    assert json.loads(started.stdout)['state'] == 'running'
finally:
    # The fake owns this UUID and shuts down on QMP quit; its socket times out
    # independently if a failure prevents the cleanup command from reaching it.
    run('stop', 'daemon', '--force')
print('Daemon startup remains valid while a descendant retains standard streams')
