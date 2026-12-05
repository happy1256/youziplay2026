"""API-only controls use fake widgets; no window, model, audio or network."""
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from app.ui.voice import VoicePage,reply_routes
from app.ui.settings import settings_fields


class Value:
    def __init__(self,value):self.value=value
    def get(self):return self.value
    def set(self,value):self.value=value


class Widget:
    def __init__(self,index=0):self.index=index;self.options={};self.config_calls=0
    def configure(self,**kwargs):self.options.update(kwargs);self.config_calls+=1
    def current(self,index=None):
        if index is not None:self.index=index
        return self.index


class ApiOnlyUiTest(unittest.TestCase):
    def page(self,api_only=True,allow_images=False,index=1):
        page=VoicePage.__new__(VoicePage)
        page.app=SimpleNamespace(config=SimpleNamespace(llm=SimpleNamespace(
            api_only=api_only,api_allow_images=allow_images)))
        page.dialog=SimpleNamespace(submit=Mock(return_value=True),set_reply_route=Mock())
        page.input_var=Value('今天有点累');page.with_image=Value(False)
        page.route=Widget(index);page._route_codes=('auto','local','api')
        for name in ('with_image_button','describe_button','image_note','control_frame','dialog_help'):
            setattr(page,name,Widget())
        page._action_error=''
        return page

    def test_only_api_choice_is_exposed_and_absent_flag_keeps_legacy_choices(self):
        cfg=self.page().app.config
        self.assertEqual(reply_routes(cfg),(('api','云端API（DeepSeek）'),))
        self.assertEqual([c for c,_ in reply_routes(SimpleNamespace(llm=SimpleNamespace()))],
                         ['auto','local','api'])

    def test_stale_local_selection_cannot_change_api_text_submission(self):
        page=self.page(index=1)
        page.send()
        page.dialog.submit.assert_called_once_with('今天有点累',with_image=False,route='api')
        self.assertEqual(page.input_var.get(),'')

    def test_selection_callback_always_sets_api_under_locked_policy(self):
        page=self.page(index=0);page._select_route()
        page.dialog.set_reply_route.assert_called_once_with('api')

    def test_unauthorized_image_is_explained_without_any_submission(self):
        page=self.page();page.with_image.set(True)
        page.send();page.describe_image()
        page.dialog.submit.assert_not_called()
        self.assertEqual(page.input_var.get(),'今天有点累')
        self.assertIn('API未开启画面接入',page._action_error)
        self.assertIn('本地检测状态',page._action_error)

    def test_authorized_image_still_uses_api_never_the_old_local_selection(self):
        page=self.page(allow_images=True,index=1);page.describe_image()
        page.dialog.submit.assert_called_once_with('请用一句中文描述当前画面。',with_image=True,route='api')

    def test_sync_removes_local_option_and_disables_attachment_with_explanation(self):
        page=self.page();page.with_image.set(True)
        page._sync_reply_controls('local')
        self.assertEqual(page.route.options['values'],['云端API（DeepSeek）'])
        self.assertEqual(page.route.options['state'],'disabled')
        self.assertEqual(page.route.current(),0)
        self.assertFalse(page.with_image.get())
        self.assertEqual(page.with_image_button.options['state'],'disabled')
        self.assertEqual(page.describe_button.options['text'],'画面接入说明')
        self.assertIn('本地检测状态',page.image_note.options['text'])
        self.assertIn('DeepSeek API',page.control_frame.options['text'])
        self.assertIn('统一使用DeepSeek',page.dialog_help.options['text'])
        calls=page.describe_button.config_calls
        page._sync_reply_controls('local')
        self.assertEqual(page.describe_button.config_calls,calls)

    def test_legacy_route_mapping_remains_valid_after_policy_change(self):
        page=self.page();page._sync_reply_controls('api')
        page.app.config.llm.api_only=False;page._sync_reply_controls('local')
        self.assertEqual(page.route.options['state'],'readonly')
        self.assertEqual(page.route.current(),1)
        self.assertEqual(page._selected_route(),'local')
        page.send()
        page.dialog.submit.assert_called_once_with('今天有点累',with_image=False,route='local')

    def test_api_settings_hide_only_inapplicable_model_and_fallback_fields(self):
        cfg=self.page().app.config
        fields={(section,key) for _,items in settings_fields(cfg) for section,key,*_ in items}
        self.assertFalse(any(section=='llm' and key.startswith('local_') for section,key in fields))
        for key in ('endpoint','model','api_fallback_local','timeout','max_tokens'):
            self.assertNotIn(('llm',key),fields)
        for section,key in (('llm','api_endpoint'),('llm','api_model'),('llm','api_thinking'),
                            ('llm','history_turns'),('llm','system_prompt'),('llm','asr_backend'),
                            ('tts','engine'),('tts','piper_endpoint')):
            self.assertIn((section,key),fields)
        cfg.llm.api_only=False
        legacy={(section,key) for _,items in settings_fields(cfg) for section,key,*_ in items}
        self.assertIn(('llm','local_thinking'),legacy)


if __name__=='__main__':unittest.main()
