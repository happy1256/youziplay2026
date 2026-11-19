"""Blink interaction over synthetic landmarks; no model, camera, GUI or network."""
import math
from types import SimpleNamespace
import unittest

from denseface_upgrade.liveness import BlinkChallenge, BlinkConfig, LEFT_EYE, RIGHT_EYE, eye_aspect_ratio


def sample(left=.30, right=None, width=30., offset=0., quality=True):
    right = left if right is None else right
    points = [[offset + 100., 100., 0.] for _ in range(478)]
    def eye(indices, cx, value):
        six = [(cx-width/2, 90.), (cx-width/4, 90.-value*width/2),
               (cx+width/4, 90.-value*width/2), (cx+width/2,90.),
               (cx+width/4,90.+value*width/2), (cx-width/4,90.+value*width/2)]
        for index, point in zip(indices, six):
            points[index] = [point[0] + offset, point[1], 0.]
    eye(LEFT_EYE, 70., left)
    eye(RIGHT_EYE, 130., right)
    points[1] = [100. + offset, 110., 0.]
    points[61] = [80. + offset, 145., 0.]
    points[291] = [120. + offset, 145., 0.]
    return SimpleNamespace(landmarks=points, box=(20.+offset,30.,160.,180.), quality={'ok':quality})


class BlinkTest(unittest.TestCase):
    def setUp(self):
        self.challenge = BlinkChallenge(started_at=0.)
        self.now = 0.
        self.sequence = 0

    def feed(self, value=.3, right=None, delay=.1, **kwargs):
        self.now += delay
        self.sequence += 1
        return self.challenge.update([sample(value, right, **kwargs)], self.sequence, 0., self.now)

    def calibrate(self):
        for _ in range(9):self.feed()
        self.assertEqual(self.challenge.stage, 'open')

    def test_ear_is_ratio_of_pixel_distances(self):
        s=sample(.28)
        ear,width=eye_aspect_ratio(s.landmarks,LEFT_EYE)
        self.assertAlmostEqual(ear,.28)
        self.assertAlmostEqual(width,30.)

    def test_complete_both_eye_open_close_open_passes(self):
        self.calibrate()
        self.feed(.08)
        self.assertFalse(self.feed(.30).passed)
        self.assertTrue(self.feed(.30).passed)
        self.assertIsNotNone(self.challenge.sample)

    def test_open_photo_never_passes(self):
        for _ in range(100):self.assertFalse(self.feed().passed)

    def test_closed_eyes_cannot_create_open_baseline(self):
        for _ in range(100):self.assertFalse(self.feed(.07).passed)
        self.assertIsNone(self.challenge.baseline)

    def test_one_eye_wink_does_not_pass(self):
        self.calibrate()
        for _ in range(5):self.feed(.06,.3)
        for _ in range(4):self.assertFalse(self.feed(.3).passed)

    def test_duplicate_exposure_never_advances_calibration(self):
        for index in range(1,10):
            self.challenge.update([sample()],1,0.,now=index*.1)
        self.assertIsNone(self.challenge.baseline)

    def test_duplicate_open_exposure_cannot_complete_reopening(self):
        self.calibrate()
        self.feed(.08)
        first=self.feed(.3)
        for _ in range(5):
            self.now += .01
            state=self.challenge.update([sample()],self.sequence,0.,now=self.now)
            self.assertFalse(state.passed)
        self.assertTrue(self.feed(.3).passed)

    def test_stale_result_restarts_partial_blink(self):
        self.calibrate();self.feed(.08)
        state=self.challenge.update([sample()],999,500.,self.now+.1)
        self.assertFalse(state.passed)
        self.assertIsNone(self.challenge.baseline)

    def test_missing_face_restarts_partial_blink(self):
        self.calibrate();self.feed(.08)
        self.now+=.1;self.sequence+=1
        self.challenge.update([],self.sequence,0.,self.now)
        self.assertEqual(self.challenge.stage,'calibrating')
        self.assertFalse(self.feed(.3).passed)

    def test_multiple_faces_restart_calibration(self):
        self.calibrate()
        self.challenge.update([sample(),sample(offset=200.)],100,0.,self.now+.1)
        self.assertIsNone(self.challenge.baseline)

    def test_face_switch_cannot_complete_someone_elses_blink(self):
        self.calibrate();self.feed(.08)
        result=self.feed(.30,offset=250.)
        self.assertFalse(result.passed)
        self.assertIsNone(self.challenge.baseline)

    def test_small_eye_span_rejected(self):
        for _ in range(10):self.feed(width=10.)
        self.assertIsNone(self.challenge.baseline)
        self.assertIn('像素不足',self.challenge.status.message)

    def test_gap_cannot_join_a_partial_blink(self):
        self.calibrate();self.feed(.08)
        self.assertFalse(self.feed(.3,delay=.6).passed)
        self.assertIsNone(self.challenge.baseline)

    def test_persistent_closure_requires_rearming(self):
        self.calibrate();self.feed(.06)
        for _ in range(11):self.feed(.06)
        self.assertEqual(self.challenge.stage,'rearm')
        self.assertFalse(self.feed(.30).passed)
        self.assertEqual(self.challenge.stage,'open')

    def test_timeout_even_with_no_face_or_repeated_frame(self):
        state=self.challenge.update([],None,float('inf'),15.1)
        self.assertEqual(state.stage,'timeout')

    def test_nonfinite_landmarks_and_quality_fail_closed(self):
        bad=sample();bad.landmarks[33][0]=float('nan')
        self.assertFalse(self.challenge.update([bad],1,0.,.1).passed)
        self.feed(quality=False)
        self.assertIsNone(self.challenge.baseline)


if __name__ == '__main__':unittest.main()
