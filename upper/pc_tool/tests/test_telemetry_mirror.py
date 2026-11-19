import json
from pathlib import Path
import tempfile
import time
import unittest
from links.telemetry import FrameMirror

class MirrorTest(unittest.TestCase):
    def test_atomic_mirror_keeps_raw_frames_with_original_receive_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'telemetry.json';mirror=FrameMirror(path)
            self.addCleanup(mirror.close)
            before=time.monotonic();mirror.add(b'\x55\x01\xbb')
            mirror.flush('/dev/fake',force=True)
            data=json.loads(path.read_text())
            self.assertEqual(data['frames'][0]['raw'],'5501bb')
            self.assertGreaterEqual(data['frames'][0]['received_at'],before)
            mirror.flush('/dev/fake',force=True)
            self.assertEqual(data['frames'],json.loads(path.read_text())['frames'])
            mirror.close()

    def test_bad_log_directory_cannot_break_control(self):
        with tempfile.TemporaryDirectory() as tmp:
            file=Path(tmp)/'file';file.write_text('busy')
            mirror=FrameMirror(file/'telemetry.json');mirror.add(b'raw')
            self.addCleanup(mirror.close)
            mirror.flush('/dev/fake',force=True)
            self.assertTrue(mirror.error)
            mirror.close()

if __name__=='__main__':unittest.main()
