import unittest,struct
from core.protocol import c30d
from tests import test_c30d_v2 as v2


class SearchPIDTest(unittest.TestCase):
    def ready(self):
        helper=v2.ProtocolV2Test();link,wire=helper.link()
        body=bytes((1,12,2,0xDF,0x2E,0xE0))
        wire.inbox.extend(v2.packet(0x58,body)+v2.status());link.io_cycle()
        return link,wire

    def test_search_enable_uses_worker_queue_and_visual_invalid_heartbeat(self):
        link,wire=self.ready();before=len(wire.writes)
        link.set_search(True)
        self.assertEqual(len(wire.writes),before)
        link.io_cycle()
        self.assertIn(c30d.build_cmd_frame(0x16,1),wire.writes[before:])
        self.assertEqual(wire.writes[-1][0],0xAB)
        self.assertEqual(wire.writes[-1][5],0)
        link.hold();link.io_cycle()
        self.assertIn(c30d.build_cmd_frame(0x16,0),wire.writes)

    def test_pid_commands_reach_real_visual_command_ids(self):
        link,wire=self.ready();before=len(wire.writes)
        link.set_visual_pid(1,1.1,.05,.12)
        self.assertEqual(len(wire.writes),before)
        for _ in range(3):link.io_cycle()
        commands=[p for p in wire.writes[before:] if p[0]==0xC5]
        self.assertEqual([struct.unpack('>Bhhh',p[1:8]) for p in commands],
                         [(0x15,1,0,1100),(0x15,1,1,50),(0x15,1,2,120)])

    def test_manual_pose_revokes_search(self):
        link,wire=self.ready();link.set_search(True);link.io_cycle()
        link.set_pose(4,2);link.io_cycle()
        self.assertFalse(link._search)
        self.assertEqual(wire.writes[-1][0],0xAA)


if __name__=='__main__':unittest.main()
