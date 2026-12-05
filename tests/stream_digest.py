#!/usr/bin/env python3
"""Check bounded image hashing and opt-in, best-effort cache advice."""
import hashlib
from pathlib import Path
import sys
import tempfile
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
import stream_digest


with tempfile.TemporaryDirectory(prefix='stream-digest-', dir=ROOT / 'resources') as tmp:
    source = Path(tmp) / 'image'
    data = bytes(range(256)) * 10 + b'partial'
    source.write_bytes(data)
    with mock.patch.object(stream_digest, 'CHUNK', 1024), \
            mock.patch.object(stream_digest, '_request_uncached', return_value=False), \
            mock.patch.object(stream_digest.os, 'POSIX_FADV_DONTNEED', 4, create=True), \
            mock.patch.object(stream_digest.os, 'posix_fadvise', create=True) as hint:
        assert stream_digest.digest_file(source, 'sha256') == hashlib.sha256(data).hexdigest()
        hint.assert_not_called()
        assert stream_digest.digest_file(source, 'sha512', release_read_cache=True) == hashlib.sha512(data).hexdigest()
        ranges = [(call.args[1], call.args[2]) for call in hint.call_args_list]
        assert ranges == [(0, 1024), (1024, 1024), (2048, len(data) - 2048)]
        assert source.read_bytes() == data
    with mock.patch.object(stream_digest, '_request_uncached', return_value=False), \
            mock.patch.object(stream_digest.os, 'POSIX_FADV_DONTNEED', 4, create=True), \
            mock.patch.object(stream_digest.os, 'posix_fadvise', side_effect=OSError('unsupported'), create=True):
        assert stream_digest.digest_file(source, release_read_cache=True) == hashlib.sha256(data).hexdigest()
    with mock.patch.object(stream_digest, '_request_uncached', return_value=True), \
            mock.patch.object(stream_digest.os, 'POSIX_FADV_DONTNEED', 4, create=True), \
            mock.patch.object(stream_digest.os, 'posix_fadvise', create=True) as hint:
        assert stream_digest.digest_file(source, release_read_cache=True) == hashlib.sha256(data).hexdigest()
        hint.assert_not_called()
    original_open = Path.open
    with mock.patch.object(Path, 'open', autospec=True, side_effect=original_open) as opened:
        values = stream_digest.digest_file_many(source, ('sha512', 'sha256', 'sha256'))
        assert values == {'sha512': hashlib.sha512(data).hexdigest(), 'sha256': hashlib.sha256(data).hexdigest()}
        assert opened.call_count == 1, 'Multiple algorithms reread the same input'
    try:
        stream_digest.digest_file_many(source, ())
    except ValueError:
        pass
    else:
        raise AssertionError('An empty digest set was accepted')
    try:
        stream_digest.digest_file(source, 'unknown-digest')
    except ValueError:
        pass
    else:
        raise AssertionError('Unknown digest algorithm was accepted')
print('streaming digest contracts passed')
