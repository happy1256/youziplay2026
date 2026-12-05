"""Small, session-only facts shared by local and API conversation requests.

Chat pairs stay in LocalAIClient's bounded history. This object stores no raw
conversation and reads/writes no database or file, so a new client starts empty.
Only an explicit user introduction may supply the user's name; model replies
cannot turn their own first-person wording into a fact about the user.
"""
from __future__ import annotations

import re
import threading
import unicodedata


_INTRODUCTION = re.compile(r'(?:我叫(?:做)?|我的名字是)\s*')
_NAME = re.compile(r'[A-Za-z\u3400-\u9fff]{2,12}')
_CLAUSE_BREAK = re.compile(r'[，,。！？!?；;\n]')
_TRAILING_REQUEST = re.compile(r'请|今年|来自|住在|很高兴|以后|现在|你可以|我来自')
_EXAMPLE_CONTEXT = re.compile(r'如果|假如|假设|比如|例如|举例|翻译|重复|台词|句子|不要记|别记|不代表')
_INTRODUCTION_LEADS = {'', '你好', '您好', '嗨', '嗯', '啊', '对了', '其实',
                       '请记住', '记住', '请记一下', '自我介绍一下', '介绍一下'}


def _explicit_user_name(text: str) -> str:
    if not isinstance(text, str):
        return ''
    value = unicodedata.normalize('NFKC', text).strip()
    # Vosk may separate Chinese characters with spaces. Do not join Latin
    # words, since that could silently change the user's stated spelling.
    value = re.sub(r'(?<=[\u3400-\u9fff])\s+(?=[\u3400-\u9fff])', '', value)
    for match in _INTRODUCTION.finditer(value):
        prefix = value[:match.start()]
        if _EXAMPLE_CONTEXT.search(prefix):
            continue
        # An introduction inside a quotation is an example, not a user fact.
        if prefix.count('"') % 2 or prefix.count("'") % 2 or prefix.count('“') > prefix.count('”'):
            continue
        # "你说我叫张三" is discussing someone else's statement, not the
        # explicit first-person introduction needed to replace session facts.
        if _CLAUSE_BREAK.split(prefix)[-1].strip() not in _INTRODUCTION_LEADS:
            continue
        tail = value[match.end():]
        clause = _CLAUSE_BREAK.split(tail, maxsplit=1)[0].strip()
        clause = _TRAILING_REQUEST.split(clause, maxsplit=1)[0].strip()
        if not _NAME.fullmatch(clause):
            continue
        if clause.startswith(('什么', '谁', '啥', '的', '不是', '是否')) or clause.endswith(('吗', '么', '呢', '嘛')):
            continue
        # A trailing question mark makes this a question about a name rather
        # than the unambiguous introduction needed for durable session facts.
        after = tail[len(_CLAUSE_BREAK.split(tail, maxsplit=1)[0]):].lstrip()
        if after.startswith(('?', '？')):
            continue
        return clause
    return ''


class ConversationMemory:
    """One client's explicit facts; max_rounds is its history capacity hint."""

    def __init__(self, max_rounds: int = 8) -> None:
        if type(max_rounds) is not int or not 1 <= max_rounds <= 32:
            raise ValueError('会话轮数应为1至32之间的整数')
        self.max_rounds = max_rounds
        self._lock = threading.RLock()
        self._user_name = ''

    @property
    def user_name(self) -> str:
        with self._lock:
            return self._user_name

    def reset(self) -> None:
        with self._lock:
            self._user_name = ''

    def observe_turn(self, user: str, assistant: str = '') -> bool:
        """Remember only explicit user facts; return whether the name changed.

        ``assistant`` is deliberately not parsed or retained. In particular,
        a model's mistaken "我叫小林" must never redefine the assistant or user.
        """
        name = _explicit_user_name(user)
        if not name:
            return False
        with self._lock:
            changed = name != self._user_name
            self._user_name = name
            return changed

    def factual_context(self, text: str = '') -> str:
        """Return a short role-labelled fact, independent of turn truncation."""
        with self._lock:
            if not self._user_name:
                return ''
            return '本次会话用户姓名：%s。助手姓名：小杨。' % self._user_name
