import struct
import unittest
from core.protocol import c30d
from tests import test_c30d_v2 as v2
from tests.test_c30d_v2 import packet, hello, status


def observation(schema=1):
    body = struct.pack('>BBBBH', schema, 10, 0x11, 90, 150)
    body += struct.pack('>hhhHhhHHHhh', 500,450,396,1544,-150,0x5758,75,0,15,-9000,9000)
    body += struct.pack('>hhhHhhHHHhh', -200,-180,-198,1478,200,-42,75,0,15,-4500,6000)
    body += struct.pack('>HHHBB', 12000,42,2,1,0x51)
    return packet(0x57,body)


class ObservationTest(unittest.TestCase):
    def test_bytewise_signed_fields_and_no_invented_feedback(self):
        parser=c30d.UplinkAssembler()
        events=[]
        frame=observation()
        self.assertEqual(len(frame),61)
        for value in frame: events += parser.feed(bytes((value,)))
        self.assertEqual(len(events),1)
        event=events[0]
        self.assertEqual(event.axes[0].pwm_us,1544)
        self.assertEqual(event.axes[0].planned_speed_dps,-15)
        self.assertEqual(event.axes[1].estimated_deg,-1.98)
        self.assertEqual(event.axes[1].target_deg,-2)
        self.assertEqual(event.axes[0].error_px,0x5758)
        self.assertEqual(event.axes[0].kp,.75)
        self.assertEqual(event.rx_frames,42)
        self.assertTrue(event.as_dict()['axes'][0]['at_limit'])
        for axis in event.as_dict()['axes']:
            for name in ('measured_deg','current_ma','temperature_c','servo_connected'):
                self.assertIsNone(axis[name])

    def test_corrupt_observation_resynchronizes(self):
        bad=bytearray(observation()); bad[-2]^=1
        events=c30d.UplinkAssembler().feed(bytes(bad)+observation()+status())
        self.assertEqual([type(e).__name__ for e in events],['ServoObservation','StatusFrame'])

    def test_unknown_schema_is_skipped(self):
        events=c30d.UplinkAssembler().feed(observation(2)+status())
        self.assertEqual([type(e).__name__ for e in events],['StatusFrame'])

    def test_snapshot_freshness_and_reconnect(self):
        helper=v2.ProtocolV2Test()
        link,wire=helper.link()
        wire.inbox.extend(observation())
        link.io_cycle()
        self.assertFalse(link.ready())
        self.assertFalse(link.snapshot()['observation_fresh'])
        wire.inbox.extend(hello(caps=0xDF)+status())
        link.io_cycle()
        self.assertTrue(link.snapshot()['observation_fresh'])
        helper.now+=.9
        self.assertFalse(link.snapshot()['observation_fresh'])
        link.on_connected()
        self.assertIsNone(link.snapshot()['observation'])


if __name__=='__main__': unittest.main()
