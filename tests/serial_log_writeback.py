#!/usr/bin/env python3
"""Verify cache advice for an independently written, owned serial log."""
from pathlib import Path
import os
import sys
import tempfile
import threading

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
from stream_writeback import (WritebackPolicy, open_external_log,
                              observe_external_log, finish_external_log,
                              close_external_log)

resources = Path(__file__).resolve().parents[1] / 'resources'
calls = []
policy = WritebackPolicy(8, 4, lambda *args: calls.append(('sync', *args)),
                         lambda *args: calls.append(('advise', *args)))

try: open_external_log('relative-instance')
except ValueError: pass
else: raise AssertionError('A relative VM directory was accepted')

with tempfile.TemporaryDirectory(prefix='serial-writeback-', dir=resources) as temporary:
    root = Path(temporary)
    instance = root / 'instance';instance.mkdir()
    console = instance / 'console.log'
    console.write_bytes(b'')
    with console.open('ab', buffering=0) as writer:
        log = open_external_log(instance)
        try:
            writer.write(b'abc');observe_external_log(log, policy)
            assert calls == []
            writer.write(b'defghijklmnopqrst');observe_external_log(log, policy)
            finish_external_log(log, policy)
            fd = log.stream.fileno()
            assert calls == [('sync', fd, 0, 8, 3), ('sync', fd, 8, 8, 3),
                             ('sync', fd, 0, 8, 5), ('advise', fd, 0, 8),
                             ('sync', fd, 16, 4, 3), ('sync', fd, 8, 8, 5),
                             ('advise', fd, 8, 8), ('sync', fd, 16, 4, 5),
                             ('advise', fd, 16, 4)]
            assert console.read_bytes() == b'abcdefghijklmnopqrst'
            try: observe_external_log(log, policy)
            except ValueError: pass
            else: raise AssertionError('A finished external log accepted more writes')
        finally: close_external_log(log)

    # The writer and observer can run on different threads, as they do when
    # QEMU owns the writer. Each observation is externally ordered after the
    # relevant append; the observer never closes or writes that descriptor.
    calls.clear();console.write_bytes(b'')
    log = open_external_log(instance)
    first = threading.Event();resume = threading.Event();worker_errors = []
    def append_from_other_thread():
        try:
            with console.open('ab',buffering=0) as writer:
                writer.write(b'abcdefgh');first.set()
                if not resume.wait(5):raise RuntimeError('observer did not resume writer')
                writer.write(b'ijklmnop')
        except BaseException as error:worker_errors.append(error);first.set()
    worker=threading.Thread(target=append_from_other_thread);worker.start()
    try:
        assert first.wait(5) and not worker_errors
        observe_external_log(log,policy);resume.set();worker.join(timeout=5)
        assert not worker.is_alive() and not worker_errors
        finish_external_log(log,policy)
        assert console.read_bytes()==b'abcdefghijklmnop'
        assert sum(call[0]=='advise' for call in calls)==2
    finally:
        resume.set();worker.join(timeout=5);close_external_log(log)

    # A replaced file must never receive advice through either its new path or
    # the old descriptor. The previously recorded content remains intact.
    calls.clear();console.write_bytes(b'original-content')
    log = open_external_log(instance)
    try:
        moved = root / 'original-console';console.rename(moved)
        console.write_bytes(b'new-owner')
        try: observe_external_log(log, policy)
        except (ValueError, OSError): pass
        else: raise AssertionError('A replaced log was accepted')
        assert not calls and moved.read_bytes() == b'original-content' and console.read_bytes() == b'new-owner'
    finally: close_external_log(log)

    # A truncation is not an append-only observation, even if its inode stays
    # unchanged. Do not retire any range after that observation.
    calls.clear();console.write_bytes(b'12345678')
    log = open_external_log(instance)
    try:
        observe_external_log(log, policy);calls.clear()
        console.write_bytes(b'1')
        try: observe_external_log(log, policy)
        except (ValueError, OSError): pass
        else: raise AssertionError('A truncated log was accepted')
        assert not calls and console.read_bytes() == b'1'
    finally: close_external_log(log)

    # Never follow a console symlink or advise a hard-linked user file.
    console.unlink();target = root / 'unrelated';target.write_bytes(b'unchanged')
    console.symlink_to(target)
    try: open_external_log(instance)
    except (ValueError, OSError): pass
    else: raise AssertionError('A console symlink was accepted')
    console.unlink();os.link(target, console)
    try: open_external_log(instance)
    except (ValueError, OSError): pass
    else: raise AssertionError('A hard-linked console was accepted')
    assert target.read_bytes() == b'unchanged'
    console.unlink()

    # A named pipe is not a regular console file and opening it must never
    # wait for an unrelated writer before the type can be rejected.
    os.mkfifo(console)
    done=threading.Event();fifo_outcome=[]
    def attempt_fifo():
        try:
            accidental=open_external_log(instance);close_external_log(accidental)
            fifo_outcome.append('accepted')
        except (ValueError,OSError):fifo_outcome.append('rejected')
        finally:done.set()
    fifo_worker=threading.Thread(target=attempt_fifo,daemon=True);fifo_worker.start()
    prompt=done.wait(3)
    if not prompt:
        # Release the old blocking implementation before reporting the red
        # test, so no thread or FIFO survives in the task-owned fixture.
        unblock=os.open(console,os.O_WRONLY|os.O_NONBLOCK);os.close(unblock)
    fifo_worker.join(timeout=5)
    assert prompt and not fifo_worker.is_alive() and fifo_outcome==['rejected'], \
        'A named-pipe console was accepted or blocked the observer'
    console.unlink()

    # Replacing the directory pathname also revokes the authority to advise.
    console.write_bytes(b'owned')
    log = open_external_log(instance)
    try:
        moved_dir = root / 'old-instance';instance.rename(moved_dir)
        instance.mkdir();(instance / 'console.log').write_bytes(b'different')
        calls.clear()
        try: observe_external_log(log, policy)
        except (ValueError, OSError): pass
        else: raise AssertionError('A replaced instance directory was accepted')
        assert not calls and (moved_dir / 'console.log').read_bytes() == b'owned'
    finally: close_external_log(log)

print('serial log writeback contracts passed')
