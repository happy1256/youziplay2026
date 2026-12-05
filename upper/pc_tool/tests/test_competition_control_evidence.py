"""Timing truthfulness, bounded evidence and deliberate motion rearming.

These tests use only fake transports/cameras. They never move real hardware.
"""
from pathlib import Path
import struct
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from app.services.acceptance_evidence import AcceptanceEvidence
from app.services.acceptance import AcceptanceControl
from app.services.control import ControlService
from app.services.vision import VisionService, FaceEntry
from core.config import Config
from core.protocol import c30d
from links.base import LinkConfig
from links.gimbal_serial import GimbalLink, GimbalParams
from tests.test_c30d_v2 import Wire, hello, packet, status


def neutral_status(sequence=11):
    return packet(0x55, struct.pack('>BBhhHHBH', sequence, 1, 0, 0, 1500, 1500, 0x51, 12000))


class CompetitionControlEvidenceTest(unittest.TestCase):
    def setUp(self):
        self.now=100.

    def ready_link(self):
        evidence=AcceptanceEvidence(clock=lambda:self.now)
        link=GimbalLink(LinkConfig(port='fake'),GimbalParams(auto_scan=False),
                        clock=lambda:self.now,evidence=evidence)
        wire=Wire();link._transport=wire
        link.on_connected();wire.inbox.extend(hello()+status());link.io_cycle()
        self.assertTrue(link.ready())
        return link,wire,evidence

    def test_bounded_events_have_cursor_gap_and_do_not_skip_page(self):
        evidence=AcceptanceEvidence(capacity=32,clock=lambda:self.now)
        for i in range(80):evidence.record('sample',sample=i)
        snapshot=evidence.snapshot(limit=10,after_id=1)
        self.assertEqual(snapshot['evicted'],48)
        self.assertEqual(snapshot['cursor_gap'],47)
        self.assertEqual([r['id'] for r in snapshot['events']],list(range(49,59)))
        self.assertEqual(snapshot['next_cursor'],58)
        self.assertTrue(snapshot['has_more'])
        self.assertEqual(evidence.snapshot(limit=10,after_id=58)['events'][0]['id'],59)

    def test_snapshot_keeps_full_requested_batch_and_detaches_mutable_data(self):
        evidence=AcceptanceEvidence(clock=lambda:self.now)
        values={'box':[1,2,3,4]}
        evidence.record('frame',value=values)
        values['box'][0]=999
        for i in range(39):evidence.record('frame',sample=i)
        first=evidence.snapshot(limit=40)
        self.assertEqual(len(first['events']),40)
        self.assertEqual(first['events'][0]['value']['box'][0],1)
        first['events'][0]['value']['box'][0]=555
        self.assertEqual(evidence.snapshot(limit=40)['events'][0]['value']['box'][0],1)

    def test_metrics_are_finite_nearest_rank_and_not_mechanical_claims(self):
        evidence=AcceptanceEvidence(clock=lambda:self.now)
        for value in range(1,101):evidence.record('metric',metrics={'delay':value})
        evidence.record('metric',metrics={'delay':float('inf')},invalid=float('nan'))
        result=evidence.snapshot()
        self.assertEqual(result['metrics_ms']['delay'],{'samples':100,'p50':50.,'p95':95.,'max':100.})
        self.assertIsNone(result['events'][-1]['invalid'])
        self.assertIsNone(result['mechanical_stop_at'])
        self.assertFalse(result['mechanical_angle_measured'])
        self.assertEqual(result['capture_timestamp_kind'],'software_capture_completion')
        for invalid in (True,-1,513,'20'):
            with self.assertRaises(ValueError):evidence.snapshot(limit=invalid)

    def test_visual_wire_records_source_and_actual_write_completion(self):
        link,wire,evidence=self.ready_link()
        actual_write=wire.write
        def slow_write(payload):
            result=actual_write(payload)
            if payload[0]==c30d.ERR_FRAME_HEAD:self.now+=.012
            return result
        wire.write=slow_write
        link.set_visual_error(40,10,source_id=8,source_at=99.9,
                              source_evidence={'capture_id':90,'detection_completed_at':99.96})
        link.io_cycle()
        row=[r for r in evidence.snapshot()['events'] if r['kind']=='visual_wire_completed'][-1]
        self.assertEqual((row['source_id'],row['capture_id']),(8,90))
        self.assertAlmostEqual(row['write_completed_at'],100.012)
        self.assertAlmostEqual(row['metrics']['serial_write_ms'],12.)
        self.assertAlmostEqual(row['metrics']['capture_to_wire_ms'],112.)
        self.assertAlmostEqual(row['metrics']['detection_to_wire_ms'],52.)

    def test_failed_visual_write_never_records_successful_latency(self):
        link,wire,evidence=self.ready_link()
        def fail(payload):raise OSError('fake transport failure')
        wire.write=fail
        link.set_visual_error(40,10,source_at=self.now,source_id=1)
        link.io_cycle()
        row=[r for r in evidence.snapshot()['events'] if r['kind']=='visual_wire_failed'][-1]
        self.assertNotIn('capture_to_wire_ms',row['metrics'])

    def test_stop_feedback_is_observation_after_read_not_mechanical_ack(self):
        link,wire,evidence=self.ready_link()
        link.stop_motion()
        wire.inbox.extend(neutral_status())
        original=wire.read
        def delayed_read(size):
            self.now+=.02
            return original(size)
        wire.read=delayed_read
        link.io_cycle()
        observed=link.snapshot()['stop_observation']
        self.assertAlmostEqual(observed['neutral_status_observed_at'],100.02)
        self.assertEqual(observed['ack_kind'],'periodic_status_not_command_ack')
        self.assertIsNone(observed['mechanical_stop_at'])
        row=[r for r in evidence.snapshot()['events'] if r['kind']=='stop_feedback_observed'][-1]
        self.assertAlmostEqual(row['metrics']['stop_wire_to_neutral_status_ms'],20.)
        self.assertAlmostEqual(link._status_at,100.02)

    def test_reconnect_requires_deliberate_restart_even_with_new_face(self):
        link,wire,_evidence=self.ready_link()
        link.set_visual_error(40,10,source_at=self.now,source_id=1);link.io_cycle()
        link.on_connected();wire.inbox.extend(hello()+status());link.io_cycle()
        self.assertTrue(link.ready())
        before=len(wire.writes)
        self.now+=.02
        self.assertFalse(link.set_visual_error(-80,10,source_at=self.now,source_id=2))
        link.io_cycle()
        self.assertTrue(link.motion_rearm_required)
        self.assertFalse(any(p[0]==c30d.ERR_FRAME_HEAD and p[5]&1 for p in wire.writes[before:]))
        link.resume_tracking()
        self.assertTrue(link.set_visual_error(-80,10,source_at=self.now,source_id=3))
        link.io_cycle()
        self.assertFalse(link.motion_rearm_required)
        self.assertEqual(wire.writes[-1],c30d.build_error_frame(-80,10))

    def test_mcu_boot_revokes_motion_and_never_replays_fresh_auto_publish(self):
        link,wire,_evidence=self.ready_link()
        link.set_visual_error(40,10,source_at=self.now,source_id=1)
        boot=bytearray(status());boot[11]=0x91;boot[-2]=c30d.checksum(boot[1:-2])
        wire.inbox.extend(boot);link.io_cycle()
        self.assertTrue(link.motion_rearm_required)
        self.assertEqual(link.snapshot()['motion_rearm_reason'],'mcu_reset')
        wire.inbox.extend(hello()+status());link.io_cycle()
        self.assertFalse(link.set_visual_error(50,10,source_at=self.now+.01,source_id=2))

    def test_repeated_configuration_keeps_only_latest_values(self):
        link,wire,_evidence=self.ready_link()
        link.firmware_version='1.24'
        for i in range(100):
            link.set_visual_pid(0,.1+i*.001,0,0)
            link.set_visual_pid(1,.2+i*.001,0,0)
            link.params.microstep_pulses=(52,56,50,50)
            link.queue_microstep_config()
        self.assertEqual(len(link._commands),10)
        self.assertEqual(link._commands[0],c30d.build_cmd_frame(c30d.CMD_VIS_PID,0,0,199))
        self.assertEqual(link._commands[3],c30d.build_cmd_frame(c30d.CMD_VIS_PID,1,0,299))
        self.assertEqual(link.snapshot()['visual_slot_capacity'],1)

    def test_control_safety_timeout_is_independent_of_preview_retention(self):
        cfg=Config();cfg.vision.detect_max_age_ms=2000
        with patch('app.services.control.GimbalLink') as factory:
            service=ControlService(cfg);service.start_gimbal()
            self.assertEqual(factory.call_args.kwargs['params'].target_timeout,.25)

    def test_failed_stop_is_reported_as_undelivered_and_can_be_retried(self):
        service=ControlService(Config());calls=[]
        def stop():calls.append(1);return len(calls)>1
        service.gimbal=SimpleNamespace(tracking=False,stop_motion=stop)
        service.stop_tracking()
        self.assertFalse(service._stop_delivered)
        service.stop_tracking()
        self.assertTrue(service._stop_delivered)
        self.assertEqual(len(calls),2)

    def test_geometry_and_identity_trace_have_distinct_timestamps(self):
        vision=VisionService(Config().vision,Path('.'))
        now=time.monotonic()
        entry=FaceEntry((10,20,50,60),geometry_id=12,is_primary=True)
        identity=FaceEntry((10,20,50,60),geometry_id=12,is_owner=True,score=.8,owner_id='fixture-student')
        identity.dense_state='owner'
        vision._publish([identity],(480,640),source_at=now-.1)
        vision._publish_tracking([entry],(480,640),now-.05,frame_id=77,detected_at=now-.01)
        entries,age,stale,sequence,shape,trace=vision.latest_tracking_trace_sample()
        self.assertEqual((sequence,trace['source_id'],trace['capture_id']),(1,1,77))
        self.assertFalse(stale);self.assertEqual(shape,(480,640))
        # Binary floating-point subtraction can place an exact 50ms delta a
        # few nanoseconds below 50; this does not change the capture timestamp.
        self.assertGreaterEqual(age,49.99)
        self.assertEqual(trace['source_at'],now-.05)
        self.assertEqual(trace['detection_completed_at'],now-.01)
        self.assertEqual(trace['identity_samples'][0]['source_at'],now-.1)
        self.assertTrue(trace['identity_samples'][0]['is_owner'])
        self.assertEqual(trace['identity_samples'][0]['completed_at'],vision._published_at)
        self.assertEqual(len(trace['identity_samples'][0]['owner_ref']),16)
        self.assertNotIn('name',trace['identity_samples'][0])
        self.assertNotIn('vector',trace['identity_samples'][0])

    def test_read_only_health_and_evidence_dispatch_never_start_motion(self):
        service=ControlService(Config())
        endpoint=AcceptanceControl.__new__(AcceptanceControl)
        endpoint.app=SimpleNamespace(control=service,competition_snapshot=lambda:{'motion':'not_started'})
        self.assertEqual(endpoint.dispatch({'op':'health'}),{'ok':True,'health':{'motion':'not_started'}})
        result=endpoint.dispatch({'op':'evidence','limit':0})
        self.assertTrue(result['ok']);self.assertFalse(result['evidence']['events'])
        self.assertFalse(service.tracking)
        endpoint.app=SimpleNamespace(control=service)
        with self.assertRaisesRegex(ValueError,'健康检查'):endpoint.dispatch({'op':'health'})

    def test_rearm_requirement_ends_tracking_before_reading_camera(self):
        service=ControlService(Config());calls=[]
        service.gimbal=SimpleNamespace(tracking=False,motion_rearm_required=True,
            stop_motion=lambda:calls.append('stop') or True)
        service._track_loop(None,None)
        self.assertEqual(calls,['stop'])
        self.assertTrue(service._track_stop.is_set())
        self.assertFalse(service.gimbal.tracking)


if __name__=='__main__':unittest.main()
