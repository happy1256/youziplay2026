import json,tempfile,time,unittest
from pathlib import Path
import numpy as np
from safety_yolov8.config import DEFAULTS
from safety_yolov8.events import EventWriter
from safety_yolov8.policy import Confirmations

class EventTest(unittest.TestCase):
    def test_confirmed_event_has_durable_snapshot_and_restart_keeps_cooldown(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg=dict(DEFAULTS,_root=tmp,event_directory='events')
            classes={43:{'phrase':'请注意，监测到疑似刀具，请保持距离并联系安保人员。'}}
            run=Path(tmp)/'run';run.mkdir();writer=EventWriter(cfg,run,classes)
            detection=dict(class_id=43,class_name='knife',display_name='疑似刀具',confidence=.8,
                           box=[1.,2.,10.,12.],run=3)
            row=writer.write(detection,np.zeros((32,32,3),np.uint8),7,time.monotonic(),12.)
            self.assertTrue(Path(row['image_path']).exists())
            self.assertEqual(len(list((Path(tmp)/'events').glob('events-*.jsonl'))),1)
            self.assertEqual(len(list((run/'outbox').glob('*.json'))),1)
            fresh=EventWriter(cfg,run,classes);votes=Confirmations(cfg)
            votes.cooldowns.update(fresh.restore_cooldowns());self.assertIn(43,votes.cooldowns)
            now=time.monotonic()
            for i in range(3):self.assertEqual(votes.update([detection],i,now+i*.1,now+i*.1),[])
            cooldown=Path(tmp)/'events/cooldowns.json'
            data=json.loads(cooldown.read_text());data['boot_id']='a-different-boot'
            cooldown.write_text(json.dumps(data));self.assertEqual(fresh.restore_cooldowns(),{})

if __name__=='__main__':unittest.main()
