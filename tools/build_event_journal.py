#!/usr/bin/env python3
"""Index and reconstruct build events from an explicitly supplied raw stream.

The caller owns all paths and streams. An index is checked against every
complete event line in the supplied stream; neither file authenticates events
that were never recorded. No guest, network, or VM lifecycle operation is
performed by this module.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile

PREFIX=b'IIVB1 '
MAX_EVENT_BYTES=32768
MAX_INDEX_ROW_BYTES=1024


def indexed_record(event_line,offset):
    """Return one bounded index row for an already parsed raw event line.

    The caller supplies the raw bytes without their newline and the absolute
    byte offset in the stream. The returned text contains no payload bytes.
    """
    if (not isinstance(event_line,bytes) or not event_line.startswith(PREFIX) or
            not 0<len(event_line)<=MAX_EVENT_BYTES or type(offset) is not int or
            not 0<=offset<2**63):
        raise ValueError('Invalid raw event location')
    return json.dumps({'offset':offset,'length':len(event_line),
                       'sha256':hashlib.sha256(event_line).hexdigest()})+'\n'


def _unique_object(pairs):
    """Reject ambiguous index fields before interpreting file offsets."""
    result={}
    for name,value in pairs:
        if name in result:raise ValueError('Duplicate event index field')
        result[name]=value
    return result


def _raw_events(stream):
    """Yield the runner's first event per complete line with bounded memory.

    The runner accepts a marker anywhere in a line and ignores an unfinished
    final line. Console noise can be arbitrarily long, so retain only the
    marker overlap until a marker is found and cap any event at its contract
    limit. The input is owned by the caller and is read from byte zero.
    """
    stream.seek(0)
    position=0;overlap=b'';event_offset=None;event=bytearray();oversized=False
    while True:
        part=stream.readline(65536)
        if not part:return
        complete=part.endswith(b'\n')
        content=part[:-1] if complete else part
        if event_offset is None:
            candidate=overlap+content
            marker=candidate.find(PREFIX)
            if marker>=0:
                event_offset=position-len(overlap)+marker
                event=bytearray(candidate[marker:])
                oversized=len(event)>MAX_EVENT_BYTES
                if oversized:event.clear()
            else:
                overlap=candidate[-(len(PREFIX)-1):]
        elif not oversized:
            event.extend(content)
            oversized=len(event)>MAX_EVENT_BYTES
            if oversized:event.clear()
        position+=len(part)
        if complete:
            if event_offset is not None:
                if oversized:raise ValueError('Oversized raw event')
                yield event_offset,bytes(event)
            overlap=b'';event_offset=None;event=bytearray();oversized=False


def materialize_events(stream,index,output):
    """Reconstruct the legacy JSON-lines journal into a caller-owned stream.

    Raw input and index must be seekable binary streams; output is binary.
    Each complete raw event must match one ordered, non-overlapping bounded
    index entry and its checksum before output. This proves coverage of the
    supplied stream, not authenticity or receipt of unrecorded events. Errors
    propagate and callers own rollback. Return the reconstructed event count.
    """
    previous_end=0;count=0
    for actual_offset,event_line in _raw_events(stream):
        row=index.readline(MAX_INDEX_ROW_BYTES+1)
        if not row:raise ValueError('Event index is missing a raw event')
        if len(row)>MAX_INDEX_ROW_BYTES or not row.endswith(b'\n'):
            raise ValueError('Invalid or oversized event index row')
        try:record=json.loads(row,object_pairs_hook=_unique_object)
        except (ValueError,UnicodeDecodeError) as error:
            raise ValueError('Invalid event index JSON') from error
        if not isinstance(record,dict) or set(record)!={'offset','length','sha256'}:
            raise ValueError('Invalid event index fields')
        offset,length,digest=record['offset'],record['length'],record['sha256']
        if (type(offset) is not int or type(length) is not int or offset<previous_end or
                offset>=2**63 or not 0<length<=MAX_EVENT_BYTES or offset+length>=2**63 or
                not isinstance(digest,str) or re.fullmatch(r'[0-9a-f]{64}',digest) is None):
            raise ValueError('Invalid event index location or checksum')
        if (offset!=actual_offset or length!=len(event_line) or
                hashlib.sha256(event_line).hexdigest()!=digest):
            raise ValueError('Indexed event does not match its raw stream')
        try:event=json.loads(event_line[len(PREFIX):])
        except (ValueError,UnicodeDecodeError) as error:
            raise ValueError('Indexed raw event is not valid JSON') from error
        if not isinstance(event,dict):raise ValueError('Indexed raw event is not an object')
        encoded=(json.dumps(event)+'\n').encode('utf-8')
        if output.write(encoded)!=len(encoded):raise OSError('Incomplete reconstructed journal write')
        previous_end=offset+length+1;count+=1
    if index.read(1):raise ValueError('Event index has an extra or incomplete row')
    return count


def main():
    """Publish a new complete journal after all referenced events validate."""
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--stream',type=Path,required=True)
    parser.add_argument('--index',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    fd,temporary=tempfile.mkstemp(prefix='.event-journal-',dir=args.output.parent)
    try:
        with os.fdopen(fd,'wb') as output, args.stream.open('rb') as raw, args.index.open('rb') as index:
            count=materialize_events(raw,index,output)
            output.flush();os.fsync(output.fileno())
        # A hard-link publication is atomic and never replaces an existing
        # output; the temporary and destination share a directory/filesystem.
        os.link(temporary,args.output)
        print(json.dumps({'events':count,'output':str(args.output)}))
    finally:
        os.unlink(temporary)


if __name__=='__main__':main()
