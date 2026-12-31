"""No-device diagnostic self test, available in both frozen applications."""
import argparse
import json
import os
from pathlib import Path
import struct
import tempfile
import time
import unittest
from unittest.mock import patch


class Tests(unittest.TestCase):
    def test_headers(self):
        from utils.rip_trace import header_fields
        for h in [834, 1251, 1254]:
            old=struct.pack('<8I',0x5555,600,300,5315,h,21259,2,4)+bytes(16)
            new=struct.pack('<6I',600,300,21259,h,2,4)+bytes(256)
            for fmt,data in [('old',old),('new',new)]:
                d=header_fields(data,fmt)
                self.assertEqual(d['height'],h)
                self.assertEqual(d['width'],21259)
                self.assertAlmostEqual(d['y_nominal_mm'],h*25.4/300)
                self.assertEqual(bytes.fromhex(d['raw_header_hex']),data)

    def test_relay_shadow(self):
        from utils.rip_trace import RelayTrace
        rows=[];t=RelayTrace(None);header=struct.pack('<8I',0x5555,300,300,4,3,4,1,1)+bytes(16)
        with patch('utils.rip_trace.emit',side_effect=lambda stage,**kw:rows.append(dict(stage=stage,**kw))):
            t.call('header',header,'old',60,0)
            t.call('body',0,b'abcdefghijkl')
            # Exercise forward completion racing the observer's post-queue bookkeeping.
            t.call('sent',header)
            t.call('queued',header,0)
            t.call('queued',b'abcdefghijkl',0)
            t.call('complete',0)
            t.call('sent',b'abcdefghijkl')
            t.call('stop',None)
        self.assertTrue(rows[-1]['equal_at_snapshot'])
        self.assertEqual(rows[-1]['sent_bytes'],60)
        self.assertEqual(rows[-1]['pending_frames'],0)
        self.assertEqual(sum(r['stage']=='prn_locally_sent' for r in rows),1)

    def test_logger_failure_and_disable(self):
        from utils.rip_trace import emit,RelayTrace
        with patch('utils.clock_trace.event',side_effect=OSError('diagnostic disk failure')):
            emit('test')
            t=RelayTrace(None);t.call('header',b'bad','new',0,0)
        with patch.dict(os.environ,DAODAI_RIP_TRACE='0'):
            t=RelayTrace(None);t.call('queued',b'abc',0)
            self.assertEqual(t.enqueued,0)

    def test_publication_and_archive(self):
        import numpy as np
        from PIL import Image
        import utils.rip_trace as trace
        rows=[]
        with tempfile.TemporaryDirectory(prefix='rip_trace_') as tmp, \
             patch('utils.rip_trace.emit',side_effect=lambda stage,**kw:rows.append(dict(stage=stage,**kw))), \
             patch('utils.rip_trace.endpoint_snapshot'):
            p=Path(tmp)/'1.tif';im=np.arange(45,dtype=np.uint8).reshape(3,5,3)
            with trace.publication(p,output_number=1):Image.fromarray(im).save(p,dpi=(300,300))
            trace.archive_tags(p,output_number=1)
            self.assertTrue(np.array_equal(np.asarray(Image.open(p)),im))
            p.unlink()
            deadline=time.monotonic()+2
            while time.monotonic()<deadline and not any(r.get('status')=='absent' for r in rows):time.sleep(.02)
            self.assertTrue(any(r.get('status')=='absent' for r in rows))
            self.assertTrue(any(r['stage']=='tiff_archive_tags' and r['height']==3 for r in rows))
            with self.assertRaises(OSError):
                with trace.publication(p,output_number=2):raise OSError('test write failure')
            self.assertTrue(any(r['stage']=='tiff_write_error' for r in rows))


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--verify-rip-trace',action='store_true')
    parser.add_argument('--result',type=Path,required=True);args=parser.parse_args()
    suite=unittest.defaultTestLoader.loadTestsFromTestCase(Tests)
    result=unittest.TextTestRunner(verbosity=2).run(suite)
    args.result.parent.mkdir(parents=True,exist_ok=True)
    args.result.write_text(json.dumps(dict(passed=result.wasSuccessful(),tests=result.testsRun,
        errors=[str(x) for x in result.errors],failures=[str(x) for x in result.failures],hardware=False),indent=2),encoding='utf-8')
    if not result.wasSuccessful():raise SystemExit(1)

if __name__=='__main__':main()
