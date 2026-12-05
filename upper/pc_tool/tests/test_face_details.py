import json,tempfile,threading,time,unittest
from pathlib import Path
from unittest.mock import patch
import numpy as np
from PIL import Image
from app.services.face_details import FaceDetailsService,prepare_detail_images,resolve_snapshot
from app.services.data import DataFacade
from core.config import Config
from opi_host.db import Store

class FaceDetailsTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name);self.store=Store(self.root)
        self.photo=self.root/'snaps/登记照.png';self.photo.parent.mkdir(exist_ok=True)
        Image.new('RGB',(80,100),'blue').save(self.photo)
        self.store.save_owner('resident','住户甲',np.ones(512,np.float32),gender='男',phone='123',photo_path='snaps/登记照.png')
        self.service=FaceDetailsService(self.store.path,self.root)

    def test_enrollment_photo_is_available_without_any_recent_event(self):
        for i in range(205):self.store.add_event('system',name='other')
        detail=self.service.load('owner','resident')
        self.assertIn(('姓名','住户甲'),detail['fields'])
        self.assertEqual(detail['images'][0]['path'],'snaps/登记照.png')
        images=prepare_detail_images(detail,self.root)
        self.assertIsNotNone(images[0]['image']);self.assertEqual(images[0]['error'],'')
        self.assertNotIn('embedding',json.dumps(detail,ensure_ascii=False))

    def test_owner_event_combines_specific_snapshot_and_current_profile(self):
        self.store.add_event('owner',owner_id='resident',name='住户甲',score=.75,snap_path='snaps/event.png')
        event=self.store.recent_events(1)[0]
        detail=self.service.load('event',event['id'])
        self.assertIn(('相似度','0.75'),detail['fields'])
        self.assertIn(('编号','resident'),detail['fields'])
        self.assertEqual([image['label'] for image in detail['images']],['本次识别快照','住户登记照'])
        images=prepare_detail_images(detail,self.root)
        self.assertIsNone(images[0]['image']);self.assertTrue(images[0]['error'])
        self.assertIsNotNone(images[1]['image'])

    def test_unrecognized_event_still_has_viewable_information(self):
        self.store.add_event('unrecognized',score=.2,snap_path='snaps/登记照.png')
        detail=self.service.load('event',self.store.recent_events(1)[0]['id'])
        self.assertIn(('对象','未确认身份'),detail['fields'])
        self.assertTrue(any('尚未合并' in value for _,value in detail['fields']))

    def test_missing_records_do_not_create_an_empty_database(self):
        with self.assertRaises(ValueError):self.service.load('owner','not-exists')
        with self.assertRaises(ValueError):self.service.load('event','1 OR 1=1')
        missing=self.root/'missing.db'
        with self.assertRaises(FileNotFoundError):FaceDetailsService(missing,self.root).load('owner','a')
        self.assertFalse(missing.exists())

    def test_photo_paths_are_confined_even_for_absolute_and_symlink_paths(self):
        self.assertEqual(resolve_snapshot(self.root,'snaps/登记照.png'),self.photo.resolve())
        self.assertEqual(resolve_snapshot(self.root,str(self.photo)),self.photo.resolve())
        with self.assertRaises(ValueError):resolve_snapshot(self.root,'../outside.jpg')

    def test_cache_refresh_is_immediate_and_stranger_list_reads_no_sql_on_ui(self):
        cfg=Config();cfg.storage.output_dir=str(self.root);cfg.base_dir=self.root
        facade=DataFacade(cfg);facade._reload();before=facade.cache_revision
        facade.start();self.addCleanup(facade.stop)
        self.store.update_owner_profile('resident','新姓名','男','456');facade.refresh()
        deadline=time.monotonic()+2
        while time.monotonic()<deadline:
            rows=facade.owner_records()
            if rows and rows[0]['name']=='新姓名':break
            time.sleep(.01)
        self.assertEqual(rows[0]['name'],'新姓名');self.assertGreater(facade.cache_revision,before)
        with patch.object(facade.store,'stranger_summaries',side_effect=AssertionError('UI performed SQL')):
            facade.stranger_summaries()

if __name__=='__main__':unittest.main()
