#!/usr/bin/env python3
"""Hash a caller-selected file in bounded chunks with optional cache advice.

The caller owns the path and decides whether discarding clean read-cache pages
is appropriate for other users of that file. Advice is best effort: failure or
lack of platform support never skips bytes or changes the resulting digest.
"""
import hashlib
import os
from pathlib import Path
import sys


CHUNK = 8 * 1024 * 1024


def _request_uncached(fd):
    """Request uncached reads on macOS without modifying the file."""
    if sys.platform != 'darwin':
        return False
    import fcntl
    option = getattr(fcntl, 'F_NOCACHE', None)
    if option is None:
        return False
    try:
        fcntl.fcntl(fd, option, 1)
        return True
    except OSError:
        return False


def digest_file_many(path, algorithms, *, release_read_cache=False):
    """Hash the same byte stream with each requested algorithm in one pass.

    The file is read once through a single descriptor. Cache advice is a
    platform hint, not a guarantee of eviction, memory savings, or integrity.
    Read and hashing errors propagate; only cache-advice failures are ignored.
    """
    if isinstance(algorithms, str):
        raise ValueError('Digest algorithms must be an explicit sequence')
    names = tuple(dict.fromkeys(algorithms))
    if not names:
        raise ValueError('At least one digest algorithm is required')
    values = {name: hashlib.new(name) for name in names}
    with Path(path).open('rb', buffering=0) as stream:
        uncached = release_read_cache and _request_uncached(stream.fileno())
        advise = getattr(os, 'posix_fadvise', None) if release_read_cache and not uncached else None
        dontneed = getattr(os, 'POSIX_FADV_DONTNEED', None)
        offset = 0
        while True:
            data = stream.read(CHUNK)
            if not data:
                break
            for value in values.values():
                value.update(data)
            if advise is not None and dontneed is not None:
                try:
                    advise(stream.fileno(), offset, len(data), dontneed)
                except OSError:
                    advise = None
            offset += len(data)
    return {name: value.hexdigest() for name, value in values.items()}


def digest_file(path, algorithm='sha256', *, release_read_cache=False):
    """Return one complete file digest with the same optional cache advice."""
    return digest_file_many(path, (algorithm,), release_read_cache=release_read_cache)[algorithm]
