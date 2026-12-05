"""Session, routing and thinking regressions use fake transports only."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from core.config import Config
from app.services.local_dialog import LocalAIClient


IDENTITY = '我是小杨，由千问模型参见而来，请问需要下切换到API接入吗'


class SessionUpgradeTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.cfg = Config()
        self.cfg.base_dir = Path(directory.name)
        self.cfg.llm.api_enabled = True
        self.cfg.llm.endpoint = 'http://127.0.0.1:8080/local/chat/completions'
        self.cfg.llm.api_endpoint = 'https://api.example.test/cloud/chat/completions'
        self.cfg.llm.local_fallback_api = False
        self.cfg.llm.api_fallback_local = False
        self.client = LocalAIClient(self.cfg)
        self.client._api_key = lambda: 'synthetic-test-key'
        self.calls = []

    def transport(self, request, timeout, publish, stopped, *args):
        self.calls.append((request.full_url, json.loads(request.data)))
        answer = '可以慢慢说。'
        if publish:
            publish(answer)
        return answer

    def test_identity_is_exact_and_bypasses_models_even_in_api_image_mode(self):
        with patch.object(self.client, '_read_reply', side_effect=AssertionError('fixed reply must not call a model')) as call:
            for route, image in (('auto', None), ('local', None), ('api', None), ('api', 'synthetic-image')):
                with self.subTest(route=route, image=bool(image)):
                    shown = []
                    backends = []
                    answer = self.client.stream('请问你使用什么模型？', image=image, route=route,
                                                on_delta=shown.append, on_backend=backends.append)
                    self.assertEqual(answer, IDENTITY)
                    self.assertEqual(shown, [IDENTITY])
                    self.assertEqual(backends, ['fixed'])
                    self.assertEqual(self.client.last_metrics['backend'], 'fixed')
                    self.assertGreater(len(answer), 20)
            call.assert_not_called()

    def test_identity_does_not_require_api_credentials(self):
        self.client._api_key = lambda: ''
        with patch.object(self.client, '_read_reply', side_effect=AssertionError('no model expected')):
            self.assertEqual(self.client.stream('你是什么模型？', route='api'), IDENTITY)

    def test_yes_switches_only_while_a_current_confirmation_is_pending(self):
        with patch('app.services.local_dialog.time.monotonic', return_value=100.):
            self.assertEqual(self.client.conversation_control('你用什么模型？'), IDENTITY)
        with patch('app.services.local_dialog.time.monotonic', return_value=110.):
            self.assertEqual(self.client.conversation_control('切换吧'), '已切换到API模式。')
        self.assertEqual(self.client.session_route, 'api')
        self.assertEqual(self.client._api_confirmation_until, 0.)
        with patch.object(self.client, '_read_reply', side_effect=self.transport):
            self.client.stream('今天可以聊聊工作。')
        self.assertIn('/cloud/', self.calls[-1][0])

    def test_a_stale_yes_is_an_ordinary_utterance(self):
        with patch('app.services.local_dialog.time.monotonic', return_value=100.):
            self.client.conversation_control('你使用什么模型？')
        with patch('app.services.local_dialog.time.monotonic', return_value=131.):
            self.assertIsNone(self.client.conversation_control('是的'))
        self.assertEqual(self.client.session_route, 'auto')
        with patch.object(self.client, '_read_reply', side_effect=self.transport):
            self.client.stream('是的')
        self.assertIn('/local/', self.calls[-1][0])

    def test_refusal_and_unrelated_reply_each_clear_switch_confirmation(self):
        for following in ('不用', '今天我有点累。'):
            with self.subTest(following=following):
                self.client.reset_context()
                with patch('app.services.local_dialog.time.monotonic', return_value=100.):
                    self.client.conversation_control('你使用什么模型？')
                    self.client.conversation_control(following)
                    self.assertIsNone(self.client.conversation_control('是的'))
                self.assertEqual(self.client.session_route, 'auto')

    def test_unavailable_api_confirmation_does_not_switch_or_disclose_key(self):
        self.client._api_key = lambda: ''
        self.client.conversation_control('你用什么模型？')
        answer = self.client.conversation_control('是的')
        self.assertEqual(answer, 'API尚未就绪，继续使用当前模式。')
        self.assertEqual(self.client.session_route, 'auto')
        self.assertNotIn('synthetic-test-key', answer + self.client.last_note)

    def test_session_route_persists_and_can_return_to_local_then_auto(self):
        self.client.conversation_control('切换到API模式')
        with patch.object(self.client, '_read_reply', side_effect=self.transport):
            self.client.stream('今天有点累。')
            self.client.conversation_control('切回本地模式')
            self.client.stream('请深入分析这个方案。')
            self.client.conversation_control('恢复自动')
            self.client.stream('请深入分析这个方案。')
        self.assertEqual(['/cloud/' in url for url, _ in self.calls], [True, False, True])
        self.assertEqual(self.client.session_route, 'auto')

    def test_eight_rounds_are_retained_and_available_to_cloud(self):
        with patch.object(self.client, '_read_reply', side_effect=self.transport):
            for number in range(10):
                self.client.stream('第%d个工作话题。' % number, route='local')
            self.assertEqual(len(self.client.history), 16)
            self.assertEqual(self.client.history[0], {'role': 'user', 'content': '第2个工作话题。'})
            self.assertEqual([item['role'] for item in self.client.history], ['user', 'assistant'] * 8)
            previous = [dict(item) for item in self.client.history]
            self.client.stream('请用云端继续说明。', route='api')
        payload = self.calls[-1][1]
        self.assertEqual(payload['messages'][1:-1], previous)
        self.assertEqual(len(self.client.history), 16)

    def test_name_query_is_direct_even_after_original_introduction_has_scrolled_out(self):
        with patch.object(self.client, '_read_reply', side_effect=self.transport) as call:
            self.assertEqual(self.client.stream('我叫小林，请记住我的名字。'), '记住了，你叫小林。')
            for number in range(10):
                self.client.stream('第%d个工作话题。' % number, route='local')
            self.assertNotIn('我叫小林', json.dumps(self.client.history, ensure_ascii=False))
            count = call.call_count
            self.assertEqual(self.client.stream('我叫什么名字？', route='api'), '你叫小林。')
            self.assertEqual(call.call_count, count)
        self.assertEqual(self.client.memory.user_name, '小林')

    def test_new_client_and_reset_clear_old_context_name_mode_and_pending_confirmation(self):
        self.client.stream('我叫小林。')
        self.client.conversation_control('切换到API')
        self.client.conversation_control('你使用什么模型？')
        old_session = self.client.session_id
        self.client.reset_context()
        self.assertEqual(self.client.history, [])
        self.assertEqual(self.client.memory.factual_context(), '')
        self.assertEqual(self.client.session_route, 'auto')
        self.assertEqual(self.client._api_confirmation_until, 0.)
        self.assertNotEqual(self.client.session_id, old_session)
        self.assertEqual(self.client.stream('我叫什么名字？'), '这次会话你还没有告诉我名字。')
        fresh = LocalAIClient(self.cfg)
        self.assertEqual(fresh.history, [])
        self.assertEqual(fresh.memory.user_name, '')
        self.assertEqual(fresh.session_route, 'auto')
        self.assertNotEqual(fresh.session_id, self.client.session_id)

    def test_local_only_overrides_ui_and_session_api_and_never_falls_back(self):
        self.client.session_route = 'api'
        self.cfg.llm.local_fallback_api = True
        with patch.object(self.client, '_read_reply', side_effect=self.transport):
            for route in ('api', 'auto'):
                self.client.stream('请只用本地回答，今天有点累。', route=route)
        self.assertTrue(all('/local/' in url for url, _ in self.calls))
        with patch.object(self.client, '_read_reply', side_effect=TimeoutError('synthetic local timeout')) as call:
            with self.assertRaisesRegex(RuntimeError, '本地模型'):
                self.client.stream('请只用本地回答，今天有点累。', route='api')
        self.assertEqual(call.call_count, 1)

    def test_local_thinking_has_a_bounded_budget_and_never_persists_or_publishes_reasoning(self):
        secret_reasoning = 'synthetic private internal reasoning'

        class Response:
            headers = {'Content-Type': 'text/event-stream'}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def __iter__(self):
                for delta in ({'reasoning_content': secret_reasoning}, {'content': '可以慢慢说。'}):
                    yield ('data: ' + json.dumps({'choices': [{'delta': delta}]}) + '\n\n').encode()
                yield b'data: [DONE]\n\n'

        visible = []
        progress = []
        with patch('app.services.local_dialog.urllib.request.urlopen', return_value=Response()) as call:
            answer = self.client.stream('今天有点累。', route='local', on_delta=visible.append,
                                        on_reasoning=lambda: progress.append(True))
        request = call.call_args.args[0]
        payload = json.loads(request.data)
        self.assertEqual(payload['chat_template_kwargs']['enable_thinking'], True)
        self.assertEqual(payload['reasoning_budget_tokens'], 32)
        self.assertEqual(payload['max_tokens'], 160)
        self.assertGreaterEqual(payload['max_tokens'] - payload['reasoning_budget_tokens'], 32)
        self.assertEqual(answer, '可以慢慢说。')
        self.assertTrue(progress)
        self.assertEqual(self.client.last_metrics['reasoning_chars'], len(secret_reasoning))
        self.assertNotIn(secret_reasoning, str(visible) + str(self.client.history) + str(self.client.last_metrics))
        self.assertIsNone(request.get_header('Authorization'))


if __name__ == '__main__':
    unittest.main()
