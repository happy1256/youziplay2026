"""Automatic route/session policy tests; no model, network or device calls."""
import unittest

from app.services.conversation_policy import (
    LOCAL_SYSTEM_PROMPT, MODEL_IDENTITY_REPLY, bounded_local_history,
    compact_local_rules, model_identity_question,
)
from app.services.dialog_routing import preferred_backend


class IdentityPolicyUpgradeTest(unittest.TestCase):
    def test_fixed_identity_reply_keeps_requested_wording(self):
        self.assertEqual(MODEL_IDENTITY_REPLY,
                         '我是小杨，由千问模型参见而来，请问需要下切换到API接入吗')
        self.assertIn('区分用户与助手', LOCAL_SYSTEM_PROMPT)
        self.assertIn('动作以回包为准', LOCAL_SYSTEM_PROMPT)

    def test_model_and_assistant_identity_questions_are_recognized(self):
        for text in ('你是谁？', '你叫什么名字', '请问，你目前使用的是什么模型？',
                     '你使用的什么模型', '你用的是哪个大模型呀', '你的名字是什么',
                     '你基于什么模型', '你是由什么模型构建的',
                     '请问一下你使用了什么模型', '你能告诉我你用的模型是什么吗', '你的模型叫什么',
                     'What model are you using?', 'Which model do you use?',
                     'Who are you?', 'Can you tell me what model you are?'):
            with self.subTest(text=text):self.assertTrue(model_identity_question(text))

    def test_personal_names_comparisons_and_model_advice_are_not_identity(self):
        for text in ('我叫什么名字？', '你知道我叫什么名字吗', '我的名字是什么',
                     '你觉得DeepSeek的回答怎么样', '比较千问和DeepSeek哪个模型好',
                     '你推荐什么模型', 'What is my name?', 'Which model should I use?',
                     'Compare the model you use with DeepSeek.'):
            with self.subTest(text=text):self.assertFalse(model_identity_question(text))


class ExtendedHistoryUpgradeTest(unittest.TestCase):
    def test_eight_complete_turns_are_retained_in_order(self):
        history=[{'role':role,'content':str(i)+' '+role} for i in range(10)
                 for role in ('user','assistant')]
        self.assertEqual(bounded_local_history(history,8,2048),history[-16:])
        self.assertEqual(len(history),20)

    def test_tight_character_budget_keeps_roles_and_end_of_self_introduction(self):
        history=[{'role':'user','content':'前面的描述'*100+'我叫小林'},
                 {'role':'assistant','content':'我记住了小林。'+'其他描述'*100}]
        result=bounded_local_history(history,3,80)
        self.assertEqual([m['role'] for m in result],['user','assistant'])
        self.assertLessEqual(sum(len(m['content']) for m in result),80)
        self.assertIn('我叫小林',result[0]['content'])
        self.assertIn('我记住了小林',result[1]['content'])
        self.assertIn('…',result[0]['content'])

    def test_nontext_unpaired_and_nonmapping_items_do_not_enter_history(self):
        wanted=[{'role':'user','content':'我叫小林'}, {'role':'assistant','content':'小林你好。'}]
        history=[None,{'role':'system','content':'not history'},
                 {'role':'user','content':[{'type':'image_url','image_url':{'url':'private'}}]},
                 {'role':'assistant','content':'image reply'},*wanted,
                 {'role':'user','content':'pending'}]
        self.assertEqual(bounded_local_history(history,8,2048),wanted)
        self.assertEqual(bounded_local_history(history,8,1),[])

    def test_budget_and_turn_caps_are_bounded_even_for_extreme_configuration(self):
        history=[{'role':role,'content':'长'*500} for i in range(20)
                 for role in ('user','assistant')]
        result=bounded_local_history(history,100,100000)
        self.assertLessEqual(len(result),16)
        self.assertLessEqual(sum(len(m['content']) for m in result),2048)

    def test_compact_limits_remain_configurable(self):
        rules=compact_local_rules(-3,20,1)
        self.assertIn('20字内1句',rules)
        self.assertIn('情绪基准-3不外述',rules)
        self.assertLess(len(rules),55)
        self.assertIn('40字内2句',compact_local_rules(0,40,2))


class AutomaticRouteUpgradeTest(unittest.TestCase):
    def test_simple_chat_and_questions_remain_local(self):
        for text in ('今天有点累', '一加一等于几', '为什么会下雨', '分析一下这个问题',
                     '用一句话解释人脸识别', '我叫什么名字'):
            with self.subTest(text=text):self.assertEqual(preferred_backend(text),'local')

    def test_complex_and_long_requests_go_directly_to_api(self):
        for text in ('比较两个方案的优缺点和风险，给我建议',
                     '请逐步推导并解决这个问题', '设计一个考勤系统实施方案',
                     'Compare A and B and recommend based on risks and costs.', '字'*161):
            with self.subTest(text=text):self.assertEqual(preferred_backend(text),'api')

    def test_explicit_route_and_offline_request_take_priority(self):
        self.assertEqual(preferred_backend('请用DeepSeek回答',route='local'),'local')
        self.assertEqual(preferred_backend('不要用云端',route='api'),'api')
        self.assertEqual(preferred_backend('只用本地，详细分析这个方案'+('字'*200)),'local')
        with self.assertRaises(ValueError):preferred_backend('hello','invalid')

    def test_only_complex_contextual_followup_uses_long_history_route(self):
        self.assertEqual(preferred_backend('继续完善这个方案',history_chars=1000),'api')
        self.assertEqual(preferred_backend('继续完善这个方案',history_chars=200),'local')
        self.assertEqual(preferred_backend('我叫什么名字',history_chars=1000),'local')
        self.assertEqual(preferred_backend('你好',history_chars=1000),'local')
        self.assertEqual(preferred_backend('只用本地继续完善这个方案',history_chars=1000),'local')


if __name__=='__main__':unittest.main()
