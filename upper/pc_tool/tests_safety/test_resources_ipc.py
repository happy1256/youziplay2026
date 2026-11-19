import os,tempfile,time,unittest
from pathlib import Path
from unittest.mock import patch
import numpy as np
from safety_yolov8.config import DEFAULTS
from safety_yolov8.resources import Quota

class ResourceTest(unittest.TestCase):
    def test_three_core_ai_pro_caps_worker_to_point_nine_core(self):
        with tempfile.TemporaryDirectory() as tmp:
            base=Path(tmp);cpu=base/'cpu';mem=base/'memory';cpu.mkdir();mem.mkdir()
            mounts=[(cpu,'cgroup',{'cpu','cpuacct'}),(mem,'cgroup',{'memory'})]
            with patch('safety_yolov8.resources.read_mounts',return_value=mounts),patch('os.sched_getaffinity',return_value={0,1,2},create=True):
                quota=Quota(dict(DEFAULTS),'test-yolo');quota.create()
            self.assertEqual((quota.cpu/'cpu.cfs_quota_us').read_text(),'90000')
            self.assertEqual((quota.cpu/'cpu.cfs_period_us').read_text(),'100000')
            self.assertEqual((quota.memory/'memory.limit_in_bytes').read_text(),str(DEFAULTS['setup_memory_mb']*1048576))
            quota.limit_runtime_memory()
            self.assertEqual((quota.memory/'memory.limit_in_bytes').read_text(),str(DEFAULTS['worker_memory_mb']*1048576))
    def test_no_cgroup_fails_closed(self):
        with patch('safety_yolov8.resources.read_mounts',return_value=[]):
            with self.assertRaises(RuntimeError):Quota(dict(DEFAULTS),'not-created').create()

@unittest.skipIf(os.name=='nt','flock/shared mmap integration is Linux-specific')
class SharedSlotTest(unittest.TestCase):
    def test_one_copy_shared_view_and_nonblocking_writer(self):
        from safety_yolov8.ipc import FrameSlot
        with tempfile.TemporaryDirectory() as tmp:
            writer=FrameSlot(tmp,640*480*3,True);reader=FrameSlot(tmp,640*480*3)
            frame=np.full((480,640,3),71,np.uint8)
            try:
                self.assertTrue(writer.offer(frame,1,10.))
                with reader.latest() as packet:
                    self.assertEqual(packet[1:],(1,10.));self.assertEqual(int(packet[0][0,0,0]),71)
                    start=time.monotonic();self.assertFalse(writer.offer(frame,2,11.))
                    self.assertLess(time.monotonic()-start,.05)
                packet=None
                with reader.latest() as packet:self.assertIsNone(packet)
                self.assertTrue(writer.offer(frame,2,11.))
            finally:reader.close();writer.close()

if __name__=='__main__':unittest.main()
