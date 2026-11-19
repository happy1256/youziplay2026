import gc
import tempfile
import unittest
from datetime import datetime,timedelta
from pathlib import Path
from core.config import Config
from app.services.data import DataFacade


class WeaponDataTest(unittest.TestCase):
    def test_migration_preserves_old_events_and_unique_weapon_events(self):
        tmp=tempfile.TemporaryDirectory()
        def cleanup():
            gc.collect();tmp.cleanup()
        self.addCleanup(cleanup)
        cfg=Config();cfg.base_dir=Path(tmp.name)
        data=DataFacade(cfg)
        self.assertTrue(data.add_event('system',name='existing'))
        self.assertTrue(data.add_event('weapon',name='疑似刀具',score=.9,event_id='unique'))
        data.add_event('weapon',name='疑似刀具',score=.9,event_id='unique')
        self.assertEqual(len(data.weapon_events()),1);self.assertTrue(data.has_event('unique'))
        self.assertEqual(data.security_stats(1)['weapon_events'],1)
        with data.store.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM events WHERE kind='system'").fetchone()[0],1)
            db.execute("UPDATE events SET event_time=? WHERE event_id='unique'",
                       ((datetime.now()-timedelta(days=8)).isoformat(),))
        data.cleanup_retention(force=True)
        self.assertEqual(data.weapon_events(),[])
        gc.collect()

if __name__=='__main__':unittest.main()
