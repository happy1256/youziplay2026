import unittest
from app.services.tracking import LostTargetRecovery

class RecoveryTest(unittest.TestCase):
    def test_waits_full_second_then_searches_with_timeout(self):
        s=LostTargetRecovery()
        self.assertEqual(s.update(10,False),'waiting')
        self.assertEqual(s.update(10.999,False),'waiting')
        self.assertEqual(s.update(11,False),'searching')
        self.assertEqual(s.update(19,False),'search_timeout')
        self.assertEqual(s.update(20,False),'search_timeout')
    def test_reappearance_cancels_search_and_next_loss_waits_again(self):
        s=LostTargetRecovery();s.update(0,False);s.update(1,False)
        self.assertEqual(s.update(1.2,True),'tracking')
        self.assertEqual(s.update(2,False),'waiting')
    def test_stale_or_missing_camera_cannot_request_search(self):
        s=LostTargetRecovery();s.update(0,False)
        self.assertEqual(s.update(3,False,False),'vision_unavailable')
        self.assertEqual(s.update(4,False),'waiting')

if __name__=='__main__':unittest.main()
