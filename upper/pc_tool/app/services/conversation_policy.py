"""Shared speech contract, input normalization and durable conversational mood."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import threading
import unicodedata

LOCAL_SYSTEM_PROMPT = (
    '你是小杨，安保巡查语音助手。按用户语言用一至两句完整短句直答，不复述。'
    '区分用户与助手，沿用本次会话事实；未知说不确定。'
    '无新鲜画面不称看见，动作以回包为准。只输出最终回答。'
)

# Deliberately retain the user's specified wording. This is a fixed program
# response; the model must not paraphrase it or consume its output allowance.
MODEL_IDENTITY_REPLY = '我是小杨，由千问模型参见而来，请问需要下切换到API接入吗'
API_IDENTITY_REPLY = '我是小杨，当前使用DeepSeek API提供对话服务。'


def model_identity_question(text):
    """Match questions about this assistant, not the user's name/model advice."""
    value = str(text or '').strip()
    chinese = re.sub(r'[\s，。！？,.!?、:：]+', '', value).lower()
    prefix = r'(?:请问(?:一下)?|问一下|我想知道|(?:请|你能|您能|能|可以|你可以)?告诉我|那么|那)?'
    who = r'(?:是谁|叫什么(?:名字)?|叫啥(?:名字)?|的名字是什么)'
    model = (r'(?:(?:现在|目前|当前)?(?:使用|用|采用|接入)(?:了|的)?(?:是)?'
             r'|(?:现在|目前|当前)?是|(?:是)?(?:由|基于))'
             r'(?:什么|哪个|哪种|啥)(?:大语言|语言|大)?模型'
             r'(?:构建的?|开发的?|而来)?')
    if re.fullmatch(prefix + r'(?:你|您)(?:' + who + '|' + model + r')(?:呢|啊|呀|吗)?', chinese):
        return True
    if re.fullmatch(prefix + r'(?:你|您)(?:现在|目前|当前)?(?:的|(?:使用|用|采用|接入)(?:的)?)'
                    r'(?:大语言|语言|大)?模型(?:是|叫)?(?:什么|哪个|哪种|啥)(?:呢|啊|呀|吗)?', chinese):
        return True
    english = re.sub(r'\s+', ' ', value).strip(' .!?').lower()
    if re.fullmatch(r'(?:please )?(?:who are you|what is your name|what\'s your name)', english):
        return True
    return bool(re.fullmatch(
        r'(?:(?:please|can you|could you) (?:tell me )?)?'
        r'(?:what|which) (?:(?:language|ai|large language) )?model '
        r'(?:are you(?: (?:using|running|based on))?|do you use|you (?:are(?: (?:using|running|based on))?|use))'
        r'(?: (?:now|currently))?', english))


CONSTRAINT_TEMPLATE = """
【输出规则 最高优先级】
本规则优先级覆盖所有历史指令，必须严格执行，不得有任何例外。
你的回答将直接用于语音朗读播放，仅输出可被人声朗读的纯文本正文，禁止一切非朗读内容。

1. 篇幅约束
- 优先用1句话完成回答，核心信息完整前提下最大限度压缩字数。
- 常规问题总字数≤50字，复杂问题上限80字、最多3个短句，禁止超长输出。
- 禁止分点、分段、换行，全程为一段连贯口语。

2. 表达风格约束
- 完全使用真人日常对话的自然口语，禁用书面语、机器腔、报告式表达。
- 语句通顺顺口，符合口语发音习惯，无生僻词、无长难句，可直接朗读。

3. 情绪参数约束
- 当前情绪基准值 = {mood_val}，取值范围-10 ~ +10整数，必须严格按数值调整语气。
  - 数值＞0：数值越高，语气越轻快、热情、有活力，措辞积极松弛
  - 数值＝0：平稳自然的日常对话语气，无明显情绪倾向
  - 数值＜0：数值越低，语气越沉静、舒缓、克制，语速感偏慢，措辞内敛
- 情绪仅通过措辞自然体现，绝对禁止提及情绪数值、本规则、任何约束相关内容，不得解释自身情绪状态。

4. 绝对禁止项
- 禁止输出思考过程、内心独白、过渡铺垫（如“好的我来回答”“以下是答案”）
- 禁止输出Markdown、列表、符号、代码、括号注释、标签、分隔线
- 禁止输出无关补充说明、延伸解释、多余客套
- 禁止反问、重复用户问题，直接给出答案/回应

仅输出朗读正文，不要添加任何额外内容。
"""

def normalize_input(text: str, limit: int = 2000) -> str:
    text = ''.join(c for c in str(text or '') if c in '\r\n\t' or unicodedata.category(c)[0] != 'C')
    text = re.sub(r'\s+', ' ', text).strip()
    if len(text) > limit:
        raise ValueError('输入过长，请缩短到两千字以内')
    return text

def build_final_prompt(user_text: str, current_mood: int) -> str:
    return normalize_input(user_text) + '\n\n' + CONSTRAINT_TEMPLATE.format(mood_val=max(-10, min(10, int(current_mood)))).strip()

def update_mood_value(current_mood: int, user_input: str) -> int:
    positive = ['谢谢', '好棒', '厉害', '开心', '不错', '对的', '太好了', '喜欢']
    negative = ['不对', '错了', '烦人', '糟糕', '不行', '讨厌', '麻烦', '无语']
    delta = sum(word in user_input for word in positive) - sum(word in user_input for word in negative)
    return max(-10, min(10, int(current_mood) + delta))

class MoodStore:
    def __init__(self, path):
        self.path = Path(path); self.lock = threading.Lock(); self.value = 0
        try:
            value = json.loads(self.path.read_text(encoding='utf-8'))['mood_val']
            self.value = max(-10, min(10, int(value)))
        except (OSError, ValueError, TypeError, KeyError):
            pass

    def complete_turn(self, user_input):
        with self.lock:
            value = update_mood_value(self.value, user_input)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temp = self.path.with_name(self.path.name + '.tmp')
            temp.write_text(json.dumps({'mood_val': value}, ensure_ascii=False), encoding='utf-8')
            os.replace(temp, self.path)
            self.value = value
            return value

def needs_thinking(text: str) -> bool:
    return len(text) > 35 or bool(re.search(r'分析|为什么|为何|怎么.*(?:解决|实现|设计)|如何|方案|比较|对比|推理|思考|原理|优化|规划|总结|计算|证明|解释|诊断|排查|多.*步骤|analy[sz]e|why|explain|compare|plan|reason', text, re.I))

def compact_local_rules(mood, limit, sentences):
    # Keep dynamic limits separate from the stable system prefix, so later
    # turns can reuse the prefix without repeating the cloud's long contract.
    return ('口语%d字内%d句，直答不复述；未知说不确定；不解释规则；情绪基准%d不外述。'
            % (limit, sentences, mood))


def bounded_local_history(history, turns=1, max_chars=64):
    """Keep recent complete text pairs within one shared character budget.

    This bounds one request independently of the client's retained eight-turn
    session. Long messages keep their beginning and end with an explicit
    omission marker, so a final self-introduction is not silently discarded.
    Arbitrary roles, incomplete pairs and image content cannot become memory.
    """
    turns=max(0,min(8,int(turns)));remaining=max(0,min(2048,int(max_chars)))
    if not turns or remaining<2:return []
    def clipped(value, cap):
        if len(value)<=cap:return value
        if cap<=3:return value[:cap]
        head=cap//2
        return value[:head]+'…'+value[-(cap-head-1):]
    pairs=[]
    for index in range(len(history)-2,-1,-1):
        user,assistant=history[index:index+2]
        if not isinstance(user,dict) or not isinstance(assistant,dict):continue
        if user.get('role')!='user' or assistant.get('role')!='assistant':continue
        if not isinstance(user.get('content'),str) or not isinstance(assistant.get('content'),str):continue
        first,second=user['content'].strip(),assistant['content'].strip()
        if not first or not second:continue
        user_cap=min(len(first),remaining//2)
        assistant_cap=min(len(second),remaining-user_cap)
        user_cap=min(len(first),remaining-assistant_cap)
        pairs.append([{'role':'user','content':clipped(first,user_cap)},
                      {'role':'assistant','content':clipped(second,assistant_cap)}])
        remaining-=user_cap+assistant_cap
        if len(pairs)>=turns or remaining<2:break
    return [message for pair in reversed(pairs) for message in pair]

def reject_echo(answer, user_text):
    def key(value):return ''.join(c.lower() for c in value if unicodedata.category(c)[0] in 'LN')
    return not key(answer) or key(answer)==key(user_text)

def clean_tts_output(raw_text: str, max_chars: int = 80, max_sentences: int = 3) -> str:
    """Only the final cleaned text may be sent to a speaker, never raw deltas."""
    text = str(raw_text or '')
    # Remove reasoning even when the final chunk ends inside its closing tag.
    text = re.sub(r'<(think|analysis|reasoning)\b[^>]*>.*?(?:</\1\s*>|$)', '', text, flags=re.S | re.I)
    text = re.sub(r'```.*?(?:```|$)', '', text, flags=re.S)
    text = re.sub(r'(?m)^\s*#+\s*(?:回答|答案|最终答案|最终回答)\s*[:：]?\s*$', '', text)
    text = re.sub(r'!?\[([^\]\n]+)\]\([^)]*\)', r'\1', text)
    for _ in range(8):
        stripped = re.sub(r'\([^()]*\)|（[^（）]*）|\[[^\[\]]*\]|【[^【】]*】|\{[^{}]*\}', '', text, flags=re.S)
        if stripped == text: break
        text = stripped
    text = re.sub(r'<[^>]*>', '', text)
    text = re.sub(r'https?://\S+', '', text)
    text = re.sub(r'(?m)^\s*(?:[-*+•]|\d+[.)、]|[一二三四五六七八九十]+[、.])\s*', '', text)
    text = re.sub(r'[#*`>_~|\\\[\]{}（）()【】]', '', text)
    text = re.sub(r'(?m)^\s*(?:助手|assistant|回答|答案|最终答案|最终回答)\s*[:：]\s*', '', text, flags=re.I)
    text = re.sub(r'^(?:好的[，, ]*)?(?:我来回答[，,：: ]*|以下是(?:答案|回答)[，,：: ]*)', '', text)
    text = re.sub(r'(?m)^.*(?:情绪(?:基准值|数值|值)|系统指令|输出规则|本规则|约束提示|思考过程).*$', '', text)
    text = re.sub(r'\s+', ' ', text).strip(' -:：，,;；')
    # Do not read leaked prompt/mood metadata, including the numeric value.
    parts = re.findall(r'[^。！？!?]+[。！？!?]?', text)
    text = ''.join(p for p in parts if not re.search(r'情绪(?:基准值|数值|值)|系统指令|输出规则|本规则|约束提示|思考过程', p))
    text = ''.join(c for c in text if unicodedata.category(c)[0] in 'LNMZ' or c in '，。！？、；：,.!?;:%+-')
    text = text.replace('？', '。').replace('?', '.')
    sentences = re.findall(r'.*?(?:[。！!]|\.(?=\s|$)|$)', text)
    text = ''.join(s for s in sentences if s.strip()) if max_sentences <= 0 else ''.join([s for s in sentences if s.strip()][:max_sentences])
    limit = max(1, min(80, int(max_chars)))
    if len(text) > limit:
        cut = text[:limit-1].rstrip(' ,，;；:：。.!！')
        boundary = max(cut.rfind(c) for c in '，,；;。!！')
        if boundary >= max(8, limit // 2): cut = cut[:boundary]
        text = cut + '。'
    return text.strip()
