"""Shared-exposure enrollment must not trigger extra MediaPipe inference."""
from contextlib import ExitStack
from types import SimpleNamespace
import threading
import unittest
from unittest.mock import MagicMock, Mock, patch

import numpy as np

from app.services.enroll import (EnrollmentCancelled, capture_dense_frames, enroll_owner)
from app.ui.enroll import EnrollPage
from denseface_upgrade.runtime import DenseRuntime
from tests.test_blink_enrollment import Clock


DESCRIPTOR = 'mp478-sface128-test'


def observation(index, **changes):
    frame = np.full((4,4,3), index, dtype=np.uint8)
    sample = SimpleNamespace(quality=SimpleNamespace(ok=True, reason='test quality'),
        source_frame=frame, pipeline_descriptor=DESCRIPTOR, vector=np.eye(128)[0],
        face=np.zeros((112,112,3)), landmarks=np.zeros((478,3)))
    result = dict(frame=frame, samples=[sample], age_ms=20., stale=False, exposure=index)
    result.update(changes)
    return result


def adapter(observations):
    pending = list(observations)
    last = pending[-1]
    def reader():
        nonlocal last
        if pending:last = pending.pop(0)
        return tuple(last[key] for key in ('frame','samples','age_ms','stale','exposure'))
    pipeline = SimpleNamespace(prepare=Mock(), extract=Mock(),
                              encode=Mock(side_effect=lambda sample: sample.vector))
    return SimpleNamespace(_dense=SimpleNamespace(pipeline=pipeline, config={}, descriptor=DESCRIPTOR),
                           latest_enrollment_sample=Mock(side_effect=reader))


class EnrollmentReuseTest(unittest.TestCase):
    def clocked(self):
        clock = Clock()
        stack = ExitStack()
        stack.enter_context(patch('app.services.enroll.time.monotonic',clock.monotonic))
        stack.enter_context(patch('app.services.enroll.time.sleep',clock.sleep))
        self.addCleanup(stack.close)
        return clock

    def test_capture_preserves_exact_source_objects_without_extra_inference(self):
        self.clocked(); rows = [observation(i) for i in range(3)]
        vision = adapter(rows)
        frames, samples = capture_dense_frames(vision,3,.01)
        for frame, sample, row in zip(frames,samples,rows):
            self.assertIs(frame,row['frame'])
            self.assertIs(sample,row['samples'][0])
            self.assertIs(sample.source_frame,frame)
        vision._dense.pipeline.prepare.assert_not_called()
        vision._dense.pipeline.extract.assert_not_called()
        vision._dense.pipeline.encode.assert_not_called()

    def test_same_exposure_is_not_reencoded_or_accepted_twice(self):
        self.clocked(); vision = adapter([observation(1)])
        with self.assertRaises(TimeoutError):
            capture_dense_frames(vision,2,.01,.2,reference=np.eye(128)[0])
        self.assertEqual(vision._dense.pipeline.encode.call_count,1)

    def test_nonconsecutive_duplicate_exposure_is_rejected(self):
        self.clocked(); a,b = observation(1),observation(2)
        vision = adapter([a,b,a])
        with self.assertRaises(TimeoutError):
            capture_dense_frames(vision,3,.01,.2,reference=np.eye(128)[0])
        self.assertEqual(vision._dense.pipeline.encode.call_count,2)

    def test_missing_stale_old_multi_and_bad_quality_are_skipped(self):
        self.clocked(); bad = observation(5)
        bad['samples'][0].quality.ok=False
        rows=[observation(0,frame=None),observation(1,stale=True),observation(2,age_ms=301.),
              observation(3,samples=[]),observation(4,samples=observation(4)['samples']*2),
              bad,observation(6)]
        vision=adapter(rows)
        frames,_samples=capture_dense_frames(vision,1,0.,1.)
        self.assertIs(frames[0],rows[-1]['frame'])
        vision._dense.pipeline.prepare.assert_not_called()

    def test_provenance_and_descriptor_must_match_before_encoding(self):
        for field,value in [('source_frame',np.zeros((4,4,3))),('pipeline_descriptor','different')]:
            with self.subTest(field=field):
                row=observation(1);setattr(row['samples'][0],field,value)
                vision=adapter([row])
                with self.assertRaisesRegex(ValueError,'来源不一致'):
                    capture_dense_frames(vision,1,reference=np.eye(128)[0])
                vision._dense.pipeline.encode.assert_not_called()

    def test_reference_accepts_same_person_without_prepare(self):
        self.clocked();vision=adapter([observation(1)])
        _frames,samples=capture_dense_frames(vision,1,reference=np.eye(128)[0])
        vision._dense.pipeline.encode.assert_called_once_with(samples[0])
        vision._dense.pipeline.prepare.assert_not_called()

    def test_cancel_before_reader_and_during_sample_interval(self):
        clock=self.clocked();vision=adapter([observation(1),observation(2)])
        with self.assertRaises(EnrollmentCancelled):
            capture_dense_frames(vision,cancelled=lambda:True)
        vision.latest_enrollment_sample.assert_not_called()
        with self.assertRaises(EnrollmentCancelled):
            capture_dense_frames(vision,2,.8,cancelled=lambda:clock.now>.1)
        self.assertLess(clock.now,.16)

    def test_ui_dense_branch_forwards_prepared_samples(self):
        page=object.__new__(EnrollPage);page._enroll_stop=threading.Event();page._done=Mock()
        page.app=SimpleNamespace(_closing=False,vision=SimpleNamespace(_dense=object()),
            camera=Mock(),data=SimpleNamespace(store=Mock(),refresh=Mock()),post=lambda fn,**kw:fn())
        frames,samples=[object()]*3,[object()]*3
        with patch('app.ui.enroll.capture_dense_frames',return_value=(frames,samples)) as capture, \
             patch('app.ui.enroll.capture_frames') as legacy, \
             patch('app.ui.enroll.enroll_owner',return_value={}) as save:
            page._work('1','A','','',False)
        capture.assert_called_once();legacy.assert_not_called()
        self.assertIs(save.call_args.kwargs['prepared_samples'],samples)
        self.assertIs(save.call_args.args[4],frames)

    def prepared_runtime(self):
        rows=[observation(i) for i in range(3)]
        runtime=object.__new__(DenseRuntime);runtime.config={};runtime.descriptor=DESCRIPTOR
        runtime.matcher=Mock()
        runtime.pipeline=SimpleNamespace(extract=Mock(),encode=Mock(side_effect=lambda sample:sample.vector))
        store=Mock();store.path='test.sqlite';store.archive.side_effect=['a.jpg','b.jpg','c.jpg']
        store.connect.return_value=MagicMock()
        return runtime,store,[r['frame'] for r in rows],[r['samples'][0] for r in rows]

    def test_runtime_reuses_samples_and_preserves_atomic_save(self):
        runtime,store,frames,samples=self.prepared_runtime()
        with patch('denseface_upgrade.runtime.DenseStore'),patch('opi_host.vision_embedding.embedding',return_value=np.ones(512)):
            result=runtime.enroll(store,'1','A',frames,prepared_samples=samples)
        runtime.pipeline.extract.assert_not_called()
        self.assertEqual(runtime.pipeline.encode.call_count,3)
        self.assertEqual(result['samples'],3)
        self.assertEqual(result['photo_path'],'b.jpg')

    def test_runtime_rejects_count_source_model_and_quality_before_database(self):
        for fault in ('count','source','descriptor','quality'):
            with self.subTest(fault=fault):
                runtime,store,frames,samples=self.prepared_runtime()
                if fault=='count':samples=samples[:-1]
                if fault=='source':samples[0].source_frame=frames[0].copy()
                if fault=='descriptor':samples[0].pipeline_descriptor='other'
                if fault=='quality':samples[0].quality.ok=False
                with patch('denseface_upgrade.runtime.DenseStore') as dense:
                    with self.assertRaises(ValueError):runtime.enroll(store,'1','A',frames,prepared_samples=samples)
                dense.assert_not_called();store.connect.assert_not_called()
                runtime.pipeline.extract.assert_not_called()

    def test_runtime_still_rejects_identical_images_and_mixed_people(self):
        for fault in ('duplicate','mixed'):
            with self.subTest(fault=fault):
                runtime,store,frames,samples=self.prepared_runtime()
                if fault=='duplicate':frames[1][:]=frames[0]
                else:samples[1].vector=np.eye(128)[1]
                with patch('denseface_upgrade.runtime.DenseStore') as dense:
                    with self.assertRaises(ValueError):runtime.enroll(store,'1','A',frames,prepared_samples=samples)
                dense.assert_not_called();store.connect.assert_not_called()

    def test_enroll_owner_forwards_samples_and_maps_cancellation(self):
        runtime=Mock();vision=SimpleNamespace(_dense=runtime);samples=[object()]
        enroll_owner(Mock(),vision,'1','A',[],prepared_samples=samples)
        self.assertIs(runtime.enroll.call_args.kwargs['prepared_samples'],samples)
        runtime.enroll.side_effect=InterruptedError('采集已取消')
        with self.assertRaises(EnrollmentCancelled):
            enroll_owner(Mock(),vision,'1','A',[],prepared_samples=samples)


if __name__=='__main__':unittest.main()
