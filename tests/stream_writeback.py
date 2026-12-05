#!/usr/bin/env python3
"""Verify ordered writeback with injected descriptors and operations."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
from stream_writeback import (WritebackState, WritebackPolicy, create_writeback_policy,
                              record_write, finish_writes)


calls = []
class Stream:
    def fileno(self): return 17
    def flush(self): calls.append(('flush',))

def sync(fd, offset, length, flags): calls.append(('sync', fd, offset, length, flags))
def advise(fd, offset, length): calls.append(('advise', fd, offset, length))

stream = Stream()
policy = WritebackPolicy(window=8, page=4, sync=sync, advise=advise)
state = WritebackState()
record_write(state, stream, policy, 3)
assert calls == []
record_write(state, stream, policy, 17)
finish_writes(state, stream, policy)
assert calls == [
    ('flush',), ('sync', 17, 0, 8, 3),
    ('flush',), ('sync', 17, 8, 8, 3), ('sync', 17, 0, 8, 5), ('advise', 17, 0, 8),
    ('flush',), ('sync', 17, 16, 4, 3), ('sync', 17, 8, 8, 5), ('advise', 17, 8, 8),
    ('sync', 17, 16, 4, 5), ('advise', 17, 16, 4),
]
finish_writes(state, stream, policy)
try: record_write(state, stream, policy, 1)
except ValueError: pass
else: raise AssertionError('Writing after completion was accepted')

# A trailing partial page must not be passed as an eviction range.
calls.clear()
state = WritebackState()
record_write(state, stream, policy, 7)
finish_writes(state, stream, policy)
assert calls == [('flush',), ('sync', 17, 0, 4, 3), ('sync', 17, 0, 4, 5), ('advise', 17, 0, 4)]

# Real writeback failures must not disappear, and disabled accounting has no
# observable interaction with the supplied stream or callbacks.
def fail(*_): raise OSError('writeback failed')
try: record_write(WritebackState(), stream, WritebackPolicy(8, 4, fail, advise), 8)
except OSError as error: assert 'writeback failed' in str(error)
else: raise AssertionError('Writeback failure was hidden')
calls.clear()
record_write(None, stream, None, 100)
finish_writes(None, stream, None)
assert calls == []

# Unsupported hosts fail explicitly before accessing a library. Linux system
# call errors retain their errno instead of silently switching policies.
def unexpected(*_, **__): raise AssertionError('Unexpected system dependency access')
try: create_writeback_policy('darwin', unexpected, unexpected, 4, unexpected, unexpected, unexpected)
except RuntimeError: pass
else: raise AssertionError('Non-Linux writeback was accepted')
class NativeCall:
    def __call__(self, *_): return -1
class Library:
    sync_file_range = NativeCall()
policy = create_writeback_policy('linux', lambda _:4096, lambda *_:None, 4,
                                 lambda *_,**__:Library(), lambda:5, lambda _:'I/O error')
assert policy.window == 4 * 1024 * 1024 and policy.page == 4096
try: policy.sync(17, 0, 4096, 3)
except OSError as error: assert error.errno == 5
else: raise AssertionError('System writeback error was hidden')
print('writeback scheduling contracts passed')
