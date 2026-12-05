"""Provenance redaction and passive recorder semantics, no real devices."""
import unittest
from app.services.business_evidence import readable_evidence,technical_evidence
from scripts.competition_acceptance import summarize
from scripts.competition_replay import simulate

class CompetitionPresentationTests(unittest.TestCase):
    def test_provenance_distinguishes_clarification_and_export(self):
        text=readable_evidence({'evidence':{'question':'谁没到','status':'needs_clarification','summary':'请先选择场次'}})
        self.assertIn('需要补充条件',text);self.assertNotIn('导出完成',text)
    def test_details_hide_credentials_and_feature_vectors(self):
        text=technical_evidence({'api_key':'private','nested':{'password':'private2','embedding':[1,2]},'summary':'可见'})
        self.assertNotIn('private',text);self.assertIn('可见',text)
    def test_short_recording_is_not_a_completed_soak(self):
        rows=[dict(at=i,fresh=True,status_ok=True,performance={'ui_lag_ms':5}) for i in range(3)]
        report=summarize(rows,1800)
        self.assertFalse(report['collection_completed']);self.assertFalse(report['motion_requested_by_harness'])
        self.assertIn('mechanical_angle',report['unmeasured'])
    def test_latest_frame_simulation_bounds_waiting_queue(self):
        a=simulate('fifo');b=simulate('latest')
        self.assertEqual(b['pending_peak'],1);self.assertGreater(a['pending_peak'],b['pending_peak'])
        self.assertGreater(a['result_age_p95_ms'],b['result_age_p95_ms'])

if __name__=='__main__':unittest.main()
