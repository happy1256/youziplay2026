"""Pure geometric FIFO association: no camera, model, GUI or serial writes."""
from dataclasses import dataclass
import unittest

from app.services.face_tracks import FaceTracks


@dataclass
class Entry:
    box: tuple
    owner_id: str = ''
    name: str = ''
    recognized: bool = False
    vector: object = None
    geometry_id: int = 0
    first_seen: float = 0.
    is_primary: bool = False


SHAPE = (480, 640)


class FaceTracksTest(unittest.TestCase):
    def test_input_is_not_modified_and_current_fields_are_copied(self):
        tracker = FaceTracks()
        entry = Entry((100, 80, 60, 80), owner_id='resident-a', name='A', recognized=True)
        result = tracker.update([entry], 1., SHAPE)
        self.assertIsNot(result[0], entry)
        self.assertEqual(entry.geometry_id, 0)
        self.assertEqual(entry.first_seen, 0.)
        self.assertFalse(entry.is_primary)
        self.assertEqual(result[0].owner_id, 'resident-a')
        result[0].name = 'changed snapshot'
        self.assertEqual(entry.name, 'A')

    def test_larger_new_face_does_not_preempt_first_face(self):
        tracker = FaceTracks(max_age=1.)
        first = tracker.update([Entry((100, 100, 60, 80))], 1., SHAPE)[0]
        current = tracker.update([Entry((220, 40, 200, 260)), Entry((103, 100, 61, 80))], 1.1, SHAPE)
        self.assertEqual(current[0].geometry_id, first.geometry_id)
        self.assertEqual(current[0].first_seen, 1.)
        self.assertTrue(current[0].is_primary)
        self.assertFalse(current[1].is_primary)
        self.assertEqual(tracker.primary_id, first.geometry_id)

    def test_large_face_near_old_center_cannot_claim_small_id(self):
        tracker = FaceTracks(max_age=1.)
        first = tracker.update([Entry((100, 100, 60, 80))], 1., SHAPE)[0]
        current = tracker.update([Entry((60, 50, 140, 180))], 1.1, SHAPE)
        self.assertNotEqual(current[0].geometry_id, first.geometry_id)
        self.assertEqual(tracker.primary_id, first.geometry_id)
        self.assertFalse(current[0].is_primary)

    def test_jitter_retains_id_and_first_seen(self):
        tracker = FaceTracks()
        first = tracker.update([Entry((100, 80, 60, 80))], 1., SHAPE)[0]
        for step, box in enumerate([(102,81,60,80),(99,79,61,81),(101,78,59,82)], 1):
            current = tracker.update([Entry(box)], 1. + .1 * step, SHAPE)[0]
            self.assertEqual(current.geometry_id, first.geometry_id)
            self.assertEqual(current.first_seen, 1.)

    def test_short_missing_primary_is_reserved_but_not_output(self):
        tracker = FaceTracks(max_age=1.)
        first = tracker.update([Entry((40, 50, 50, 70))], 1., SHAPE)[0]
        second = tracker.update([Entry((200, 30, 150, 200))], 1.1, SHAPE)[0]
        self.assertNotEqual(first.geometry_id, second.geometry_id)
        self.assertEqual(tracker.primary_id, first.geometry_id)
        self.assertFalse(second.is_primary)
        result = tracker.update([Entry((42,50,50,70)), Entry((201,31,150,200))], 1.5, SHAPE)
        self.assertEqual(result[0].geometry_id, first.geometry_id)
        self.assertTrue(result[0].is_primary)

    def test_one_second_loss_expires_default_track_and_never_reuses_id(self):
        tracker = FaceTracks()
        first = tracker.update([Entry((40, 50, 50, 70))], 1., SHAPE)[0]
        self.assertEqual(tracker.update([], 2., SHAPE), [])
        self.assertIsNone(tracker.primary_id)
        current = tracker.update([Entry((40,50,50,70))], 2.1, SHAPE)[0]
        self.assertNotEqual(current.geometry_id, first.geometry_id)
        self.assertEqual(current.first_seen, 2.1)

    def test_after_primary_ttl_earliest_surviving_face_is_selected(self):
        tracker = FaceTracks(max_age=.8)
        a, b, c = (40,50,40,60), (200,50,40,60), (400,30,120,180)
        first = tracker.update([Entry(a)], 1., SHAPE)[0]
        two = tracker.update([Entry(a),Entry(b)], 1.2, SHAPE)
        second = two[1]
        tracker.update([Entry(c),Entry(b)], 1.3, SHAPE)
        self.assertEqual(tracker.primary_id, first.geometry_id)
        current = tracker.update([Entry(c),Entry(b)], 2.01, SHAPE)
        self.assertEqual(current[0].geometry_id, second.geometry_id)
        self.assertEqual(tracker.primary_id, second.geometry_id)
        self.assertTrue(current[0].is_primary)

    def test_equal_exposure_is_rejected_without_refreshing_ttl(self):
        tracker = FaceTracks()
        first = tracker.update([Entry((40,50,40,60))], 1., SHAPE)[0]
        self.assertEqual(tracker.update([Entry((200,20,200,250))], 1., SHAPE), [])
        self.assertEqual(tracker.last_source_at, 1.)
        self.assertEqual(tracker.live_ids, (first.geometry_id,))
        self.assertEqual(tracker.update([], 1.9, SHAPE), [])
        self.assertIsNone(tracker.primary_id)

    def test_older_exposure_cannot_change_current_tracks(self):
        tracker = FaceTracks()
        first = tracker.update([Entry((40,50,40,60))], 2., SHAPE)[0]
        self.assertEqual(tracker.update([], 1.5, SHAPE), [])
        self.assertEqual(tracker.primary_id, first.geometry_id)
        self.assertEqual(tracker.last_source_at, 2.)

    def test_one_to_one_association_survives_detection_order_change(self):
        tracker = FaceTracks()
        old = tracker.update([Entry((20,50,50,70)),Entry((250,60,50,70))], 1., SHAPE)
        new = tracker.update([Entry((251,61,50,70)),Entry((22,49,50,70))], 1.1, SHAPE)
        self.assertEqual([x.geometry_id for x in new], [x.geometry_id for x in old])
        self.assertEqual(len({x.geometry_id for x in new}), 2)
        self.assertEqual(new[0].box, (22,49,50,70))

    def test_crossing_ambiguity_creates_new_ids_and_quarantines_old_ids(self):
        tracker = FaceTracks()
        old = tracker.update([Entry((100,80,80,100)),Entry((140,80,80,100))], 1., SHAPE)
        old_ids = {x.geometry_id for x in old}
        crossing = tracker.update([Entry((118,80,80,100)),Entry((122,80,80,100))], 1.1, SHAPE)
        self.assertTrue(old_ids.isdisjoint(x.geometry_id for x in crossing))
        self.assertEqual(tracker.primary_id, old[0].geometry_id)
        after = tracker.update([Entry((145,80,80,100)),Entry((95,80,80,100))], 1.2, SHAPE)
        self.assertTrue(old_ids.isdisjoint(x.geometry_id for x in after))

    def test_two_near_identical_detections_cannot_both_claim_one_track(self):
        tracker = FaceTracks()
        first = tracker.update([Entry((100,80,80,100))], 1., SHAPE)[0]
        duplicate_boxes = tracker.update([Entry((98,80,80,100)),Entry((102,80,80,100))], 1.1, SHAPE)
        self.assertEqual(len({x.geometry_id for x in duplicate_boxes}), 2)
        self.assertNotIn(first.geometry_id, [x.geometry_id for x in duplicate_boxes])

    def test_missing_face_is_never_synthesized_in_output(self):
        tracker = FaceTracks()
        old = tracker.update([Entry((20,50,50,70)),Entry((250,60,50,70))], 1., SHAPE)
        current = tracker.update([Entry((252,60,50,70))], 1.1, SHAPE)
        self.assertEqual(len(current), 1)
        self.assertEqual(current[0].geometry_id, old[1].geometry_id)
        self.assertEqual(tracker.update([], 1.2, SHAPE), [])
        self.assertEqual(tracker.primary_id, old[0].geometry_id)

    def test_owner_identity_is_not_carried_from_prior_track(self):
        tracker = FaceTracks()
        first = tracker.update([Entry((100,80,80,100), owner_id='a', name='Alice', recognized=True)], 1., SHAPE)[0]
        now = tracker.update([Entry((101,80,80,100))], 1.1, SHAPE)[0]
        self.assertEqual(now.geometry_id, first.geometry_id)
        self.assertEqual(now.owner_id, '')
        self.assertEqual(now.name, '')
        self.assertFalse(now.recognized)
        self.assertIsNone(now.vector)

    def test_resolution_change_keeps_normalized_track_and_raw_box(self):
        tracker = FaceTracks()
        first = tracker.update([Entry((100,60,80,100))], 1., SHAPE)[0]
        raw_box = (200,120,160,200)
        now = tracker.update([Entry(raw_box)], 1.1, (960,1280))[0]
        self.assertEqual(now.geometry_id, first.geometry_id)
        self.assertEqual(now.box, raw_box)

    def test_invalid_entries_do_not_create_tracks_or_reuse_old_labels(self):
        tracker = FaceTracks()
        invalid = [Entry((0,0,0,20)),Entry((0,0,float('nan'),20)),Entry((900,0,10,20))]
        self.assertEqual(tracker.update(invalid, 1., SHAPE), [])
        self.assertIsNone(tracker.primary_id)
        self.assertEqual(tracker.live_ids, ())

    def test_invalid_timestamp_or_shape_does_not_mutate_state(self):
        tracker = FaceTracks()
        first = tracker.update([Entry((40,50,40,60))], 1., SHAPE)[0]
        for stamp, shape in [(float('nan'),SHAPE),(float('inf'),SHAPE),(2.,(0,640)),(2.,None)]:
            self.assertEqual(tracker.update([],stamp,shape), [])
            self.assertEqual(tracker.primary_id,first.geometry_id)
            self.assertEqual(tracker.last_source_at,1.)

    def test_reset_clears_reservation_without_reusing_geometry_id(self):
        tracker = FaceTracks()
        first = tracker.update([Entry((40,50,40,60))], 1., SHAPE)[0]
        tracker.reset()
        self.assertIsNone(tracker.primary_id)
        self.assertEqual(tracker.live_ids, ())
        self.assertIsNone(tracker.last_source_at)
        next_face = tracker.update([Entry((40,50,40,60))], 2., SHAPE)[0]
        self.assertNotEqual(first.geometry_id,next_face.geometry_id)


if __name__ == '__main__':unittest.main()
