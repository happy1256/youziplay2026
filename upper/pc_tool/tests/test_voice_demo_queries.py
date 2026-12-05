import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from core.config import Config
from app.services.backend_summary import voice_demo_summary
from app.services.local_dialog import ConversationService


class VoiceDemoQueryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'demo.db'
        now = datetime.now()
        morning = now.replace(hour=3, minute=57, second=0, microsecond=0).isoformat()
        today = now.replace(hour=1, minute=0, second=0, microsecond=0).isoformat()
        yesterday = (now - timedelta(days=1)).isoformat()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executescript('''CREATE TABLE owners(owner_id TEXT PRIMARY KEY,name TEXT,created_at TEXT);
                CREATE TABLE events(event_time TEXT,kind TEXT,owner_id TEXT,name TEXT,stranger_id TEXT);
                CREATE TABLE strangers(stranger_id TEXT,created_at TEXT,last_seen TEXT);''')
            db.executemany('INSERT INTO owners VALUES(?,?,?)', [
                ('a','shu',today), ('b','li',today), ('c','wang',today), ('d','zhao',today)])
            db.executemany('INSERT INTO events VALUES(?,?,?,?,?)', [
                (morning,'owner','a','shu',None),
                (today,'owner','b','li',None),
                (today,'stranger',None,None,'s1'),
                (today,'stranger',None,None,'s1'),
                (today,'unrecognized',None,None,'s2'),
                (yesterday,'owner','c','wang',None)])
            db.executemany('INSERT INTO strangers VALUES(?,?,?)', [
                ('s1',today,today), ('s2',today,today)])
        config = Config()
        self.service = ConversationService(SimpleNamespace(config=config,
            data=SimpleNamespace(store=SimpleNamespace(path=self.path))))

    def test_live_counts_and_deduplicated_strangers(self):
        self.assertEqual(voice_demo_summary(self.path, 'passage')['count'], 2)
        self.assertEqual(voice_demo_summary(self.path, 'strangers_today')['count'], 2)
        result = voice_demo_summary(self.path, 'not_arrived')
        self.assertEqual((result['total'], result['not_arrived']), (4, 2))

    def test_person_morning_and_alert_query(self):
        result = voice_demo_summary(self.path, 'person_morning', 'shu')
        self.assertTrue(result['event_time'].endswith('03:57:00'))
        self.assertEqual(voice_demo_summary(self.path, 'alerts_today')['count'], 0)

    def test_query_phrases_route_to_database_not_model(self):
        queries = [
            ('\u4eca\u5929\u4e00\u5171\u6709\u591a\u5c11\u4eba\u5237\u8138\u8fdb\u95e8\u4e86\uff1f',
             '\u4eca\u65e5\u4f4f\u6237\u901a\u884c\u51712\u4eba\u6b21'),
            ('\u4eca\u5929\u8bc6\u522b\u5230\u591a\u5c11\u4e2a\u964c\u751f\u4eba\uff1f',
             '\u4eca\u65e5\u5171\u6293\u62cd2\u4f4d\u964c\u751f\u4eba'),
            ('\u5e2e\u6211\u67e5\u4e00\u4e0bshu\u4eca\u65e9\u6765\u8fc7\u6ca1\u6709\uff1f',
             '03:57\u5237\u8138\u8fdb\u5165'),
            ('\u4eca\u5929\u6709\u4ec0\u4e48\u5f02\u5e38\u544a\u8b66\u5417\uff1f',
             '\u4eca\u65e5\u65e0\u5f02\u5e38\u544a\u8b66'),
            ('\u73b0\u5728\u8fd8\u6709\u591a\u5c11\u4eba\u6ca1\u5230\uff1f',
             '\u8fd8\u67092\u4f4d\u672a\u4ea7\u751f\u4eca\u65e5\u901a\u884c\u8bb0\u5f55'),
        ]
        for query, expected in queries:
            with self.subTest(query=query):
                answer = self.service._voice_demo_answer(query)
                self.assertIn(expected, answer)


if __name__ == '__main__':
    unittest.main()
