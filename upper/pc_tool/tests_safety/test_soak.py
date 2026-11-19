import importlib.util,unittest
from pathlib import Path
spec=importlib.util.spec_from_file_location('soak',Path(__file__).resolve().parents[1]/'scripts/soak_safety.py')
soak=importlib.util.module_from_spec(spec);spec.loader.exec_module(soak)

class SoakTest(unittest.TestCase):
    def rows(self):
        return [dict(at=i*60,pid=1,providers=['Ascend NPU'],processed=i,restarts=0,rss_kb=90000,fds=12) for i in range(40)]
    def test_stable_memory_passes_and_restart_or_sustained_growth_fails(self):
        rows=self.rows();self.assertTrue(soak.evaluate(rows)['passed'])
        rows[-1]['pid']=2;self.assertFalse(soak.evaluate(rows)['passed'])
        rows=self.rows()
        for i,row in enumerate(rows):row['rss_kb']+=i*4000
        self.assertFalse(soak.evaluate(rows)['passed'])

if __name__=='__main__':unittest.main()
