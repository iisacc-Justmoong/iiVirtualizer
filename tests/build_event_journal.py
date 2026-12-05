#!/usr/bin/env python3
"""Verify indexed event reconstruction without starting a VM."""
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'tools'))
from build_event_journal import indexed_record, materialize_events


class EventJournalTests(unittest.TestCase):
    """The raw stream remains the authoritative payload for every index row."""
    def setUp(self):
        self.events=[{'job':'build-1','kind':'started','os':'Linux'},
                     {'job':'build-1','kind':'chunk','data':'YWJj','offset':0},
                     {'job':'build-1','kind':'log','data':'7ZWc6riA'},
                     {'job':'build-1','kind':'complete','steps':0}]
        self.raw=bytearray(b'boot noise\n')
        self.records=[]
        for event in self.events:
            self.raw.extend(b'serial prefix ')
            record=b'IIVB1 '+json.dumps(event,ensure_ascii=False,separators=(',',':')).encode()
            self.records.append(json.loads(indexed_record(record,len(self.raw))))
            self.raw.extend(record+b'\n')
        self.raw.extend(b'partial unindexed diagnostic')

    def rebuild(self,records=None,raw=None):
        rows=b''.join((json.dumps(row)+'\n').encode() for row in (self.records if records is None else records))
        output=io.BytesIO()
        materialize_events(io.BytesIO(self.raw if raw is None else raw),io.BytesIO(rows),output)
        return output.getvalue()

    def test_exact_full_journal_from_raw_events(self):
        expected=b''.join((json.dumps(event)+'\n').encode() for event in self.events)
        self.assertEqual(self.rebuild(),expected)
        for row in self.records:
            raw=self.raw[row['offset']:row['offset']+row['length']]
            self.assertEqual(hashlib.sha256(raw).hexdigest(),row['sha256'])

    def test_corruption_truncation_and_index_order_are_rejected(self):
        rows=[dict(row) for row in self.records];rows[1]['sha256']='0'*64
        with self.assertRaises(ValueError):self.rebuild(rows)
        rows=[dict(row) for row in self.records];rows[1]['offset']=rows[0]['offset']
        with self.assertRaises(ValueError):self.rebuild(rows)
        rows=[dict(row) for row in self.records];rows[1]['length']=True
        with self.assertRaises(ValueError):self.rebuild(rows)
        rows=[dict(row) for row in self.records];rows[1]['unexpected']=1
        with self.assertRaises(ValueError):self.rebuild(rows)
        changed=bytearray(self.raw);changed[self.records[1]['offset']+10]^=1
        with self.assertRaises(ValueError):self.rebuild(raw=changed)
        with self.assertRaises(ValueError):self.rebuild(raw=self.raw[:self.records[-1]['offset']+2])

    def test_complete_rows_cannot_be_omitted_from_the_index(self):
        """Every complete event in the saved stream must have an index row."""
        for records in ([],self.records[1:],self.records[:-1],self.records[:1]+self.records[2:]):
            with self.subTest(records=records):
                with self.assertRaises(ValueError):self.rebuild(records)
        extra=bytearray(self.raw)
        extra.extend(b'\nIIVB1 {"kind":"missing"}\n')
        with self.assertRaises(ValueError):self.rebuild(raw=extra)

    def test_long_console_noise_and_unfinished_final_line(self):
        """Long diagnostics remain bounded and an incomplete final line is ignored."""
        event=b'IIVB1 '+json.dumps(self.events[0],separators=(',',':')).encode()
        # Marker boundaries can fall within the reader's bounded chunks.
        for length in (65532,65534,65535,65536,131071,150001):
            with self.subTest(noise_bytes=length):
                noise=b'x'*length
                raw=noise+event+b'\n'+b'IIVB1 {"incomplete":'
                row=json.loads(indexed_record(event,len(noise)))
                self.assertEqual(self.rebuild([row],raw),
                                 (json.dumps(self.events[0])+'\n').encode())

    def test_oversized_complete_event_is_rejected(self):
        """A complete event beyond the runner's size contract cannot be restored."""
        raw=b'IIVB1 '+b'x'*65536+b'\n'
        with self.assertRaises(ValueError):self.rebuild([],raw)

    def test_multiple_markers_on_one_line_follow_the_first_marker_rule(self):
        """A marker inside an event payload does not start a second event."""
        event=b'IIVB1 '+json.dumps({'kind':'IIVB1 inner'}).encode()
        raw=b'noise '+event+b'\n'
        row=json.loads(indexed_record(event,len(b'noise ')))
        self.assertEqual(self.rebuild([row],raw),b'{"kind": "IIVB1 inner"}\n')

    def test_cli_creates_new_output_only_after_verification(self):
        with tempfile.TemporaryDirectory(dir=WORK) as directory:
            root=Path(directory);raw=root/'stream.bin';index=root/'events.index.jsonl';output=root/'events.jsonl'
            raw.write_bytes(self.raw)
            index.write_bytes(b''.join((json.dumps(row)+'\n').encode() for row in self.records))
            args=[sys.executable,'-B',str(ROOT/'tools/build_event_journal.py'),
                  '--stream',str(raw),'--index',str(index),'--output',str(output)]
            done=subprocess.run(args,capture_output=True,text=True,timeout=15)
            self.assertEqual(done.returncode,0,done.stderr)
            self.assertEqual(output.read_bytes(),self.rebuild())
            done=subprocess.run(args,capture_output=True,text=True,timeout=15)
            self.assertNotEqual(done.returncode,0)
            self.assertEqual(output.read_bytes(),self.rebuild())
            damaged=root/'bad.index';damaged.write_text('{"offset": -1}\n')
            bad_output=root/'bad-events.jsonl'
            done=subprocess.run(args[:6]+[str(damaged),'--output',str(bad_output)],capture_output=True,text=True,timeout=15)
            self.assertNotEqual(done.returncode,0)
            self.assertFalse(bad_output.exists())
            missing=root/'missing.index'
            missing.write_bytes(b''.join((json.dumps(row)+'\n').encode() for row in self.records[:-1]))
            done=subprocess.run(args[:6]+[str(missing),'--output',str(bad_output)],capture_output=True,text=True,timeout=15)
            self.assertNotEqual(done.returncode,0)
            self.assertFalse(bad_output.exists())
            self.assertEqual(sorted(p.name for p in root.iterdir()),
                             ['bad.index','events.index.jsonl','events.jsonl','missing.index','stream.bin'])


if __name__=='__main__':
    WORK=Path(sys.argv.pop(1))
    unittest.main()
