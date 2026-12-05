"""Session facts use explicit user introductions, never model assertions."""
import unittest

from app.services.dialog_memory import ConversationMemory


class ConversationMemoryTest(unittest.TestCase):
    def test_introduction_survives_a_followup_with_mistaken_model_pronoun(self):
        memory = ConversationMemory()
        self.assertEqual(memory.factual_context(), '')
        self.assertTrue(memory.observe_turn('我叫小林，请记住我的名字。', '小林，你好。'))
        memory.observe_turn('我叫什么名字？', '我叫小林。')
        self.assertEqual(memory.user_name, '小林')
        self.assertEqual(memory.factual_context(), '本次会话用户姓名：小林。助手姓名：小杨。')

    def test_assistant_and_questions_cannot_create_a_user_name(self):
        memory = ConversationMemory()
        for user in ('你好', '我叫什么名字？', '我的名字是什么', '你叫什么名字？', '我叫张三吗？'):
            with self.subTest(user=user):
                self.assertFalse(memory.observe_turn(user, '我叫小杨。'))
                self.assertEqual(memory.user_name, '')

    def test_name_changes_only_after_another_explicit_introduction(self):
        memory = ConversationMemory()
        memory.observe_turn('我的名字是Alice。', '好的。')
        self.assertEqual(memory.user_name, 'Alice')
        self.assertFalse(memory.observe_turn('朋友叫张三。', '你叫张三。'))
        self.assertEqual(memory.user_name, 'Alice')
        self.assertTrue(memory.observe_turn('不是，我叫小李。', '收到。'))
        self.assertEqual(memory.user_name, '小李')

    def test_new_client_and_reset_have_no_previous_session_facts(self):
        first = ConversationMemory()
        first.observe_turn('我叫小林。', '你好。')
        second = ConversationMemory()
        self.assertEqual(second.factual_context(), '')
        first.reset()
        self.assertEqual(first.user_name, '')
        self.assertEqual(first.factual_context(), '')

    def test_name_fact_does_not_require_storing_old_conversation(self):
        memory = ConversationMemory(max_rounds=8)
        memory.observe_turn('我叫小林。', '小林，你好。')
        for _ in range(12):
            memory.observe_turn('今天聊聊工作。', '可以慢慢说。')
        self.assertEqual(memory.user_name, '小林')
        self.assertNotIn('工作', memory.factual_context())

    def test_quoted_hypothetical_or_unbounded_values_are_not_user_facts(self):
        for text in ('请翻译“我叫小林”。', '如果我叫小林，你会怎么回复？',
                     '比如我叫小林。', '"我叫小林"', "'我叫小林。'", '你说我叫张三。',
                     '我的名字是不是小林', '我叫A。',
                     '我叫abcdefghijklmn。', '我叫张三123。'):
            with self.subTest(text=text):
                memory = ConversationMemory()
                self.assertFalse(memory.observe_turn(text, ''))
                self.assertEqual(memory.factual_context(), '')

    def test_unpunctuated_request_and_spaced_chinese_keep_only_the_name(self):
        memory = ConversationMemory()
        self.assertTrue(memory.observe_turn('我 叫 小 林 请 记 住 我 的 名 字', '好的。'))
        self.assertEqual(memory.user_name, '小林')


if __name__ == '__main__':
    unittest.main()
