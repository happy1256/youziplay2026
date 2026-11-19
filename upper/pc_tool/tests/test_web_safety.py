import io,json,unittest
from types import SimpleNamespace
from unittest.mock import Mock
from app.services.web import _Handler,state_snapshot,weapon_records

class WebSafetyTest(unittest.TestCase):
    def test_state_and_weapon_api_are_bounded_and_exclude_identity_fields(self):
        app=SimpleNamespace(safety=SimpleNamespace(status=lambda:{'stage':'ready','providers':['Ascend NPU']}))
        state=state_snapshot(SimpleNamespace(stats=lambda:{}),SimpleNamespace(snapshot=lambda:
            {'gimbal':None,'voice':'disabled','tracking':False}),app)
        self.assertEqual(state['safety']['providers'],['Ascend NPU'])
        data=SimpleNamespace(weapon_events=lambda *args:[dict(event_id='id',kind='weapon',name='knife',score=.9,
            event_time='now',snap_path='evidence.jpg',resident_private='must not appear')])
        h=object.__new__(_Handler);h.path='/api/weapons?limit=999&review=1'
        h.server=SimpleNamespace(weapons_provider=Mock(side_effect=lambda n,r:weapon_records(data,n,r)))
        h._send_json=Mock();h.do_GET()
        h.server.weapons_provider.assert_called_once_with(500,True)
        self.assertNotIn('resident_private',str(h._send_json.call_args))
        h.path='/api/weapons?limit=bad';h.send_error=Mock();h.do_GET()
        h.send_error.assert_called_once()

if __name__=='__main__':unittest.main()
