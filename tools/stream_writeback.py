"""Optional, explicitly orchestrated Linux build-output cache advice.

The caller owns each stream and its state. Writeback is a cache hint, not a
durability guarantee or a bound on host memory. Callbacks are caller-supplied;
the external-log helper opens only the caller-specified directory and console,
and its returned descriptors remain owned by the caller. No processes start.
"""
from dataclasses import dataclass
import ctypes
import os
import stat


@dataclass(frozen=True)
class WritebackPolicy:
    """Borrowed operations and alignment for one single-threaded job.

    The callbacks remain owned by the caller and must stay valid until every
    associated stream is finished.  They may raise to report I/O errors.
    """
    window: int
    page: int
    sync: object
    advise: object


@dataclass
class WritebackState:
    """Mutable offsets owned exclusively by one fresh sequential output."""
    written: int = 0
    next_offset: int = 0
    pending: object = None
    finished: bool = False


@dataclass
class ExternalLog:
    """Owned read handles and identities for one separately written log.

    The caller owns the handle until close_external_log and serializes all
    observations with closure. The writer is external and may only append;
    observed replacement or shrinkage, symlinks and multiple links revoke this grant.
    """
    directory: object
    directory_fd: int
    directory_identity: tuple
    stream: object
    file_identity: tuple
    state: WritebackState
    closed: bool = False


def open_external_log(directory):
    """Open the named VM directory and its console without following links.

    Only the directory and its immediate console.log are accessed. The caller
    supplies the owned VM directory and must close the returned handle; no
    file bytes are changed, and partial initialization closes all descriptors.
    """
    if not os.path.isabs(directory):
        raise ValueError('The owned VM directory must be absolute')
    flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW
    directory_fd = os.open(directory, flags | os.O_DIRECTORY)
    stream = None
    try:
        directory_info = os.fstat(directory_fd)
        directory_path_info = os.stat(directory, follow_symlinks=False)
        if (not stat.S_ISDIR(directory_info.st_mode) or
                (directory_info.st_dev, directory_info.st_ino) !=
                (directory_path_info.st_dev, directory_path_info.st_ino)):
            raise ValueError('The owned VM directory changed')
        # Do not block on a substituted FIFO before fstat can reject it.
        # O_NONBLOCK has no effect on ordinary regular-file I/O.
        fd = os.open('console.log', flags | os.O_NONBLOCK, dir_fd=directory_fd)
        try:
            stream = os.fdopen(fd, 'rb', buffering=0)
        except BaseException:
            os.close(fd)
            raise
        file_info = os.fstat(stream.fileno())
        path_info = os.stat('console.log', dir_fd=directory_fd, follow_symlinks=False)
        if (not stat.S_ISREG(file_info.st_mode) or file_info.st_nlink != 1 or
                (file_info.st_dev, file_info.st_ino) != (path_info.st_dev, path_info.st_ino)):
            raise ValueError('The owned serial log is not an independent regular file')
        return ExternalLog(os.fspath(directory), directory_fd,
                           (directory_info.st_dev, directory_info.st_ino), stream,
                           (file_info.st_dev, file_info.st_ino), WritebackState())
    except BaseException:
        try:
            if stream is not None:
                stream.close()
        finally:
            os.close(directory_fd)
        raise


def observe_external_log(log, policy):
    """Advise complete windows observed in the same append-only file.

    The writer can append concurrently. The returned byte count is only the
    observed file size; the final partial page stays resident. The caller
    must treat identity changes, truncation, and writeback errors as failures.
    """
    if log.closed or log.state.finished:
        raise ValueError('The external log is closed or already finished')
    directory_info = os.fstat(log.directory_fd)
    directory_path_info = os.stat(log.directory, follow_symlinks=False)
    file_info = os.fstat(log.stream.fileno())
    path_info = os.stat('console.log', dir_fd=log.directory_fd, follow_symlinks=False)
    if (not stat.S_ISDIR(directory_path_info.st_mode) or
            (directory_info.st_dev, directory_info.st_ino) != log.directory_identity or
            (directory_path_info.st_dev, directory_path_info.st_ino) != log.directory_identity or
            not stat.S_ISREG(file_info.st_mode) or file_info.st_nlink != 1 or
            (file_info.st_dev, file_info.st_ino) != log.file_identity or
            (path_info.st_dev, path_info.st_ino) != log.file_identity or
            file_info.st_size < log.state.written):
        raise ValueError('The owned serial log or its directory changed')
    record_write(log.state, log.stream, policy, file_info.st_size - log.state.written)
    return file_info.st_size


def finish_external_log(log, policy):
    """Retire all complete observed pages; the caller still owns closure."""
    if log.state.finished:
        return
    observe_external_log(log, policy)
    finish_writes(log.state, log.stream, policy)


def close_external_log(log):
    """Release both owned descriptors without changing the log contents."""
    if log.closed:
        return
    log.closed = True
    try:
        log.stream.close()
    finally:
        os.close(log.directory_fd)


def create_writeback_policy(platform, sysconf, advise, advice, load_library, get_errno, strerror):
    """Construct the opt-in policy from explicit Linux system dependencies.

    Missing interfaces fail before a VM is started.  Filesystem-specific
    errors can still arise later; callers must propagate them and stop the VM.
    The returned callbacks own no descriptors and are not thread-safe with
    concurrent writes to the same stream.
    """
    if platform != 'linux' or advise is None or advice is None:
        raise RuntimeError('Stream writeback requires Linux range writeback and cache advice')
    library = load_library(None, use_errno=True)
    native = getattr(library, 'sync_file_range', None)
    if native is None:
        raise RuntimeError('Stream writeback requires sync_file_range')
    native.argtypes = [ctypes.c_int, ctypes.c_longlong, ctypes.c_longlong, ctypes.c_uint]
    native.restype = ctypes.c_int
    page = sysconf('SC_PAGE_SIZE')
    if not isinstance(page, int) or page <= 0:
        raise RuntimeError('Cannot determine the system page size')
    window = ((4 * 1024 * 1024 + page - 1) // page) * page

    def sync(fd, offset, length, flags):
        if native(fd, offset, length, flags) != 0:
            error = get_errno()
            raise OSError(error, strerror(error))

    def discard(fd, offset, length):
        advise(fd, offset, length, advice)

    return WritebackPolicy(window, page, sync, discard)


def _retire(state, stream, policy):
    """Wait for and advise the sole prior range; errors remain visible."""
    if state.pending is None:
        return
    offset, length = state.pending
    policy.sync(stream.fileno(), offset, length, 5)  # WAIT_BEFORE | WAIT_AFTER
    policy.advise(stream.fileno(), offset, length)
    state.pending = None


def _schedule(state, stream, policy, length):
    """Start a disjoint range before retiring the previous in-flight range."""
    offset = state.next_offset
    policy.sync(stream.fileno(), offset, length, 3)  # WAIT_BEFORE | WRITE
    _retire(state, stream, policy)
    state.pending = (offset, length)
    state.next_offset += length


def record_write(state, stream, policy, count):
    """Account successfully written bytes, scheduling completed windows.

    The stream is borrowed, sequential, and must have started at offset zero.
    The caller serializes writes and supplies the exact accepted byte count.
    A disabled state is a no-op and does not touch the stream or policy.
    """
    if state is None:
        return
    if state.finished or count < 0 or policy.page <= 0 or policy.window <= 0 or policy.window % policy.page:
        raise ValueError('Invalid stream writeback state or alignment')
    state.written += count
    while state.written - state.next_offset >= policy.window:
        stream.flush()
        _schedule(state, stream, policy, policy.window)


def finish_writes(state, stream, policy):
    """Retire complete pages once; the owner closes the stream separately.

    A partial final page stays on the normal buffered path.  On error this
    function raises without hiding I/O failure or closing the borrowed stream.
    """
    if state is None or state.finished:
        return
    stream.flush()
    length = ((state.written - state.next_offset) // policy.page) * policy.page
    if length:
        _schedule(state, stream, policy, length)
    _retire(state, stream, policy)
    state.finished = True
