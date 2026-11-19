"""Enrollment boundary checks: shared camera, no writes before pass, cancellation."""
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

import numpy as np

from app.services.enroll import EnrollmentCancelled, capture_dense_frames, capture_frames, check_blink, enroll_owner
from app.ui.enroll import EnrollPage
from denseface_upgrade.runtime import DenseRuntime
from tests.test_blink_liveness import sample


class Clock:
    def __init__(self):self.now=0.
    def monotonic(self):return self.now
    def sleep(self,seconds):self.now+=seconds


class BlinkEnrollmentTest(unittest.TestCase):
    def test_shared_landmarks_pass_without_extra_detection_or_camera_read(self):
        clock=Clock();pipeline=SimpleNamespace(prepare=Mock())
        camera=Mock()
        def reader():
            seq=int(round(clock.now*10))
            ear=.07 if seq in (10,11) else .30
            return [sample(ear)],0.,False,seq,(480,640)
        vision=SimpleNamespace(_dense=SimpleNamespace(pipeline=pipeline),latest_landmark_sample=reader)
        notes=[]
        with patch('app.services.enroll.time.monotonic',clock.monotonic),patch('app.services.enroll.time.sleep',clock.sleep):
            result=check_blink(vision,camera,on_status=notes.append)
        self.assertIsNotNone(result)
        pipeline.prepare.assert_not_called()
        camera.latest_sample.assert_not_called()
        self.assertTrue(any('通过' in note for note in notes))

    def test_stale_landmark_stream_times_out_without_camera_fallback(self):
        clock=Clock();pipeline=SimpleNamespace(prepare=Mock())
        vision=SimpleNamespace(_dense=SimpleNamespace(pipeline=pipeline),
            latest_landmark_sample=lambda:([],float('inf'),True,None,(0,0)))
        with patch('app.services.enroll.time.monotonic',clock.monotonic),patch('app.services.enroll.time.sleep',clock.sleep):
            with self.assertRaises(TimeoutError):check_blink(vision,Mock(),timeout=.4)
        pipeline.prepare.assert_not_called()

    def test_old_adapter_fallback_does_not_redetect_one_exposure(self):
        clock=Clock();pipeline=SimpleNamespace(prepare=Mock(return_value=[sample()]))
        camera=SimpleNamespace(latest_sample=lambda:(np.zeros((4,4,3)),0.,1))
        vision=SimpleNamespace(_dense=SimpleNamespace(pipeline=pipeline))
        with patch('app.services.enroll.time.monotonic',clock.monotonic),patch('app.services.enroll.time.sleep',clock.sleep):
            with self.assertRaises(TimeoutError):check_blink(vision,camera,timeout=.3)
        self.assertEqual(pipeline.prepare.call_count,1)

    def test_cancel_is_checked_before_observing_or_encoding(self):
        vision=SimpleNamespace(_dense=Mock(),latest_landmark_sample=Mock())
        with self.assertRaises(EnrollmentCancelled):check_blink(vision,Mock(),cancelled=lambda:True)
        vision.latest_landmark_sample.assert_not_called()

    def test_capture_wait_is_promptly_cancelled(self):
        clock=Clock();camera=SimpleNamespace(latest_sample=lambda:(None,float('inf'),None))
        with patch('app.services.enroll.time.monotonic',clock.monotonic),patch('app.services.enroll.time.sleep',clock.sleep):
            with self.assertRaises(EnrollmentCancelled):
                capture_frames(camera,timeout=15,cancelled=lambda:clock.now>.2)
        self.assertLess(clock.now,.3)

    def test_capture_rejected_exposure_is_validated_only_once(self):
        clock=Clock();frame=np.zeros((4,4,3))
        camera=SimpleNamespace(latest_sample=lambda:(frame,0.,1))
        validator=Mock(return_value=False)
        with patch('app.services.enroll.time.monotonic',clock.monotonic),patch('app.services.enroll.time.sleep',clock.sleep):
            with self.assertRaises(TimeoutError):capture_frames(camera,timeout=.2,validator=validator)
        validator.assert_called_once_with(frame)

    def test_failure_before_blink_pass_never_captures_or_saves(self):
        page=object.__new__(EnrollPage)
        page._enroll_stop=threading.Event();page._done=Mock()
        page.app=SimpleNamespace(_closing=False,vision=Mock(),camera=Mock(),
            data=SimpleNamespace(store=Mock(),refresh=Mock()),post=lambda fn,**kw:fn())
        with patch('app.ui.enroll.check_blink',side_effect=TimeoutError('眨眼检查超时')), patch('app.ui.enroll.capture_frames') as capture, patch('app.ui.enroll.enroll_owner') as save:
            page._work('1','name','','',True)
        capture.assert_not_called();save.assert_not_called()
        self.assertIn('超时',page._done.call_args[0][0])

    def test_clean_sample_must_match_person_who_blinked(self):
        frame=np.zeros((4,4,3))
        s=SimpleNamespace(quality=SimpleNamespace(ok=True),source_frame=frame,pipeline_descriptor='test')
        pipeline=SimpleNamespace(prepare=Mock(),encode=Mock(return_value=np.eye(128)[1]))
        vision=SimpleNamespace(_dense=SimpleNamespace(pipeline=pipeline,config={},descriptor='test'),
            latest_enrollment_sample=lambda:(frame,[s],0.,False,1))
        with self.assertRaisesRegex(ValueError,'不一致'):
            capture_dense_frames(vision,reference=np.eye(128)[0])
        pipeline.prepare.assert_not_called()

    def test_enroll_cancel_before_feature_extraction_does_not_touch_store(self):
        runtime=object.__new__(DenseRuntime);runtime.pipeline=Mock()
        store=Mock()
        with self.assertRaises(InterruptedError):runtime.enroll(store,'1','name',[],cancelled=lambda:True)
        runtime.pipeline.extract.assert_not_called();store.connect.assert_not_called()

    def test_enroll_cancel_after_features_precedes_schema_or_identity_writes(self):
        runtime=object.__new__(DenseRuntime)
        s=SimpleNamespace(quality=SimpleNamespace(ok=True),vector=np.eye(128)[0])
        runtime.pipeline=SimpleNamespace(extract=Mock(return_value=[s]));runtime.config={}
        calls=[0]
        def cancelled():
            calls[0]+=1
            return calls[0]>=5
        frames=[np.full((4,4,3),i,dtype=np.uint8) for i in range(3)]
        with patch('denseface_upgrade.runtime.DenseStore') as dense:
            with self.assertRaises(InterruptedError):runtime.enroll(Mock(),'1','name',frames,cancelled=cancelled)
        dense.assert_not_called()

    def test_late_cancel_after_atomic_transaction_begins_reports_saved_result(self):
        runtime=object.__new__(DenseRuntime)
        s=SimpleNamespace(quality=SimpleNamespace(ok=True),vector=np.eye(128)[0],
                          face=np.zeros((112,112,3)),landmarks=np.zeros((478,3)))
        runtime.pipeline=SimpleNamespace(extract=Mock(return_value=[s]))
        runtime.config={};runtime.descriptor='test-sface128';runtime.matcher=Mock()
        store=Mock();store.path='test.sqlite';store.archive.side_effect=['a.jpg','b.jpg','c.jpg']
        connection=MagicMock();store.connect.return_value=connection
        committed=[False]
        def execute(sql,*args):
            if sql=='BEGIN IMMEDIATE':committed[0]=True
        connection.__enter__.return_value.execute.side_effect=execute
        frames=[np.full((4,4,3),i,dtype=np.uint8) for i in range(3)]
        with patch('denseface_upgrade.runtime.DenseStore'), patch('opi_host.vision_embedding.embedding',return_value=np.ones(512)):
            result=runtime.enroll(store,'1','name',frames,cancelled=lambda:committed[0])
        self.assertTrue(committed[0]);self.assertEqual(result['photo_path'],'b.jpg')
        self.assertEqual(result['samples'],3)
        store.add_event.assert_called_once()

    def test_event_logging_failure_after_commit_does_not_report_identity_failure(self):
        runtime=object.__new__(DenseRuntime)
        s=SimpleNamespace(quality=SimpleNamespace(ok=True),vector=np.eye(128)[0],
                          face=np.zeros((112,112,3)),landmarks=np.zeros((478,3)))
        runtime.pipeline=SimpleNamespace(extract=Mock(return_value=[s]))
        runtime.config={};runtime.descriptor='test-sface128';runtime.matcher=Mock()
        store=Mock();store.path='test.sqlite';store.archive.side_effect=['a.jpg','b.jpg','c.jpg']
        store.connect.return_value=MagicMock()
        store.add_event.side_effect=OSError('event writer temporarily unavailable')
        frames=[np.full((4,4,3),i,dtype=np.uint8) for i in range(3)]
        with patch('denseface_upgrade.runtime.DenseStore'), patch('opi_host.vision_embedding.embedding',return_value=np.ones(512)):
            with self.assertLogs('guard.denseface.runtime',level='ERROR'):
                result=runtime.enroll(store,'1','name',frames)
        self.assertEqual(result['samples'],3)
        self.assertEqual(result['photo_path'],'b.jpg')


if __name__ == '__main__':unittest.main()
