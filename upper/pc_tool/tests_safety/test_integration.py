"""Synthetic-target merge tests. No production program or database is opened."""
import contextlib,importlib.util,io,json,os,tempfile,unittest
from pathlib import Path
from unittest.mock import patch

PACKAGE=Path(os.environ.get('SAFETY_INSTALLER_PATH',Path(__file__).resolve().parents[2]/'apply_upgrade.py'))
if not PACKAGE.is_file():raise unittest.SkipTest('Run from the full package, or set SAFETY_INSTALLER_PATH')
spec=importlib.util.spec_from_file_location('safety_installer_test',PACKAGE)
installer=importlib.util.module_from_spec(spec);spec.loader.exec_module(installer)

class MergeTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.base=Path(self.tmp.name);self.target=self.base/'target';self.package=self.base/'package'
        self.edits=json.loads((PACKAGE.parent/'integration-patches.json').read_text(encoding='utf-8'))
        self.source=(PACKAGE.parent/'pc_tool/app/main.py').read_text(encoding='utf-8')
        for e in reversed(self.edits['app/main.py']['edits']):self.source=self.source.replace(e['new'],e['old'])
        self.write(self.target/'app/main.py',self.source+'\n# unrelated local change survives\n')
        self.write(self.target/'opi_host/db.py',"SCHEMA = 'preserve'\n")
        self.write(self.target/'denseface.json','{"threshold": "unchanged"}')
        self.write(self.package/'integration-patches.json',json.dumps(self.edits))
        self.write(self.package/'pc_tool/app/main.py',"FORBIDDEN_BLIND_REPLACEMENT=1\n")
        self.write(self.package/'pc_tool/safety_yolov8/__init__.py','VERSION=1\n')
        self.write(self.package/'pc_tool/safety_yolov8.json','{"enabled":true}')
        self.write(self.package/'pc_tool/safety_classes.json','{"classes":[]}')
    def write(self,path,text):path.parent.mkdir(parents=True,exist_ok=True);path.write_text(text,encoding='utf-8')
    def run_merge(self,apply=False):
        with patch.object(installer,'ROOT',self.package),contextlib.redirect_stdout(io.StringIO()):
            return installer.main(['--target',str(self.target)]+(['--apply'] if apply else []))
    def files(self):return {p.relative_to(self.target).as_posix():p.read_bytes() for p in self.target.rglob('*') if p.is_file()}
    def test_preview_does_not_write(self):
        before=self.files();self.run_merge();self.assertEqual(before,self.files())
    def test_only_three_lines_are_added_and_existing_face_config_and_db_are_preserved(self):
        before=self.files();self.run_merge(True);after=self.files()
        result=after['app/main.py'].decode('utf-8').replace('\r\n','\n')
        original=before['app/main.py'].decode('utf-8').replace('\r\n','\n')
        for e in self.edits['app/main.py']['edits']:
            self.assertEqual(len(e['new'].splitlines())-len(e['old'].splitlines()),1)
            result=result.replace(e['new'],e['old'])
        self.assertEqual(result,original)
        for rel in ('denseface.json','opi_host/db.py'):self.assertEqual(before[rel],after[rel])
        self.assertTrue(list((self.target/'safety-upgrade-backups').glob('*/journal.json')))
    def test_reinstall_preserves_user_model_settings_and_does_not_duplicate_hooks(self):
        self.run_merge(True)
        config='{"weights":"/local/my-best.pt","enabled":false}'
        self.write(self.target/'safety_yolov8.json',config);self.run_merge(True)
        self.assertEqual((self.target/'safety_yolov8.json').read_text(),config)
        self.assertEqual((self.target/'app/main.py').read_text(encoding='utf-8').count('self.safety = attach_safety(self)'),1)
    def test_context_conflict_stops_before_any_write(self):
        self.write(self.target/'app/main.py','USER_CODE=1\n');before=self.files()
        with self.assertRaises(ValueError):self.run_merge(True)
        self.assertEqual(self.files(),before)

if __name__=='__main__':unittest.main()
