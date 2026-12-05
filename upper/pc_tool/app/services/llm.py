"""本地大模型对话服务：把「44 条命令面板」换成「能思考的语音对话」。

设计要点（都对应当前板子的实际情况）：
1. 后端自动探测，不绑定某一种部署方式：
   - llama.cpp 的 `llama-server`（OpenAI 兼容 /v1/chat/completions，默认 8080）；
   - Ollama（/api/chat，默认 11434）；
   - 两者都没有 → 规则降级（只用命令词表拼回答），保证界面不报错。
2. 命令词表不再是一排按钮，而是「说到相关内容的快速回复语句」：
   识别出的话里命中某条命令词时，先给一句现成的确认语，再把原话交给模型思考。
3. 所有网络调用都在工作线程里，带超时；界面线程只读结果。
"""
from __future__ import annotations

import json
import re
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Callable, List, Optional, Tuple

DEFAULT_SYSTEM_PROMPT = (
    "你是园区安保巡检机器人的控制助手，运行在巡检小车上。"
    "回答要短（一到两句）、口语化、直接给结论，不要长篇解释。"
    "如果用户的话是要机器人执行动作（巡逻、前进、后退、左转、右转、回位、喊话等），"
    "先用一句话确认你的理解，再补一句正在做什么。不要编造硬件没有的能力。"
)

# ---- 快速回复词表：命中即给现成确认语（不是按钮，是"说到就回"） ----
QUICK_REPLIES: List[Tuple[str, str]] = [
    ("开始巡逻", "好的，开始巡逻，我会沿着设定路线前进。"),
    ("停止巡逻", "收到，巡逻已停止。"),
    ("暂停巡逻", "已暂停巡逻，原地等待指令。"),
    ("继续巡逻", "继续巡逻。"),
    ("返回岗位", "正在返回岗位。"),
    ("向前移动", "前进。"),
    ("后退", "后退。"),
    ("左转", "向左转。"),
    ("右转", "向右转。"),
    ("回中", "云台回中。"),
    ("原地左转", "原地左转。"),
    ("原地右转", "原地右转。"),
    ("汇报情况", "我先把当前状态汇报一下：画面正常，云台在线，随时可以出发。"),
    ("检查电量", "我正在读取电池电压，请稍等。"),
    ("设备自检", "开始自检：电机、传感器、摄像头逐项检查。"),
    ("播放警告", "正在播放警告语音。"),
    ("停止喊话", "喊话已停止。"),
]


@dataclass
class ChatReply:
    text: str = ""
    source: str = ""            # llama.cpp / ollama / rule
    quick_reply: str = ""       # 命中的现成确认语
    elapsed: float = 0.0
    error: str = ""
    # 按说话顺序排好的回答段（快速回复 + 模型补充）；无模型时只有一段
    segments: List[str] = field(default_factory=list)


def quick_reply_for(text: str) -> str:
    """在一句话里找命令词，返回现成确认语（没有就返回空串）。

    两级匹配：
    1) 先做**精确子串**匹配（用户正常说话/直接输入命令时走这条，最可靠）；
    2) 再做**保守的模糊匹配**——vosk 中文小模型对短句常常吐回一串按字分隔的
       "开 巡 巡 前 移"，精确子串命中不了。这里按"命令词有多少字出现在识别结果里"
       打分，只有分数 >= 0.6 且明显领先第二名时才采信，宁可不认也不乱认。
    """
    normalized = re.sub(r"\s+", "", text or "")
    if not normalized:
        return ""
    for phrase, reply in QUICK_REPLIES:
        if phrase in normalized:
            return reply
    # 模糊匹配：按命中字数比例打分
    scored = []
    for phrase, reply in QUICK_REPLIES:
        chars = [ch for ch in phrase]
        if not chars:
            continue
        hit = sum(1 for ch in chars if ch in normalized)
        scored.append((hit / float(len(chars)), reply))
    if not scored:
        return ""
    scored.sort(reverse=True)
    best_score, best_reply = scored[0]
    runner_up = scored[1][0] if len(scored) > 1 else 0.0
    if best_score >= 0.6 and best_score - runner_up >= 0.15:
        return best_reply
    return ""


class LlmClient:
    """最小的本地对话客户端：探测 → 调接口 → 失败降级。

    配置驱动（llm.enabled / endpoint / model / system_prompt / timeout / max_tokens）：
    - enabled=false：只给快速回复，绝不发网络请求；
    - endpoint 显式填写：只试这一个地址，探测失败立刻走规则；
    - endpoint 留空：按 ollama(11434) → llama.cpp(8080) 的顺序自动探测。
    两条路径都失败时返回规则回答，界面永远有话说。
    """

    def __init__(
        self,
        system_prompt: str = DEFAULT_SYSTEM_PROMPT,
        timeout: float = 60.0,
        max_tokens: int = 160,
        on_log: Optional[Callable[[str], None]] = None,
        enabled: bool = True,
        endpoint: str = "",
        model: str = "",
        probe_cache: float = 30.0,
    ) -> None:
        self.system_prompt = system_prompt or DEFAULT_SYSTEM_PROMPT
        self.timeout = float(timeout)
        self.max_tokens = int(max_tokens)
        self.enabled = bool(enabled)
        self.configured_endpoint = (endpoint or "").strip()
        self.configured_model = (model or "").strip()
        self.probe_cache = float(probe_cache)
        self._on_log = on_log or (lambda message: None)
        self._lock = threading.Lock()
        self.backend = ""          # llama.cpp / ollama / ""
        self.endpoint = ""
        self.model = ""
        self._history: List[dict] = []
        self._probed_at = 0.0
        self._last_probe_error = ""

    # ---------- 配置 ----------
    def apply_config(self, cfg) -> None:
        """设置页保存后热更新（不清历史对话）。"""
        self.enabled = bool(getattr(cfg, "enabled", True) and not getattr(cfg,'api_only',False))
        self.system_prompt = (getattr(cfg, "system_prompt", "") or DEFAULT_SYSTEM_PROMPT)
        self.timeout = float(getattr(cfg, "timeout", self.timeout))
        self.max_tokens = int(getattr(cfg, "max_tokens", self.max_tokens))
        endpoint = (getattr(cfg, "endpoint", "") or "").strip()
        model = (getattr(cfg, "model", "") or "").strip()
        if endpoint != self.configured_endpoint or model != self.configured_model:
            self.configured_endpoint = endpoint
            self.configured_model = model
            self._probed_at = 0.0  # 地址变了要重新探测
        self.backend = "" if not self.enabled else self.backend

    def _chat_endpoint(self, url: str) -> str:
        """把用户填的各种写法补全成 chat/completions（容错优先）。"""
        url = url.rstrip("/")
        if url.endswith("/chat/completions") or url.endswith("/api/chat"):
            return url
        if url.endswith("/v1"):
            return url + "/chat/completions"
        if url.endswith("/v1/models"):
            return url[: -len("/models")] + "/chat/completions"
        if ":11434" in url:
            return url + "/api/chat"
        return url + "/v1/chat/completions"

    # ---------- 探测 ----------
    @staticmethod
    def _http_json(url: str, payload: Optional[dict] = None, timeout: float = 3.0) -> Optional[dict]:
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        request = urllib.request.Request(
            url, data=data, headers={"Content-Type": "application/json"}, method="POST" if data else "GET"
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.loads(response.read().decode("utf-8", "replace"))
        except Exception:
            return None

    def probe(self, force: bool = False) -> str:
        """探测可用后端，返回后端名（空串=没有可用本地模型）。结果缓存 probe_cache 秒。"""
        if not self.enabled:
            self.backend = ""
            return ""
        if not force and self.backend and time.monotonic() - self._probed_at < self.probe_cache:
            return self.backend
        self._probed_at = time.monotonic()

        if self.configured_endpoint:
            return self._probe_configured()

        # Ollama：/api/tags 能列出模型
        tags = self._http_json("http://127.0.0.1:11434/api/tags")
        if tags and isinstance(tags.get("models"), list) and tags["models"]:
            self.backend = "ollama"
            self.endpoint = "http://127.0.0.1:11434/api/chat"
            self.model = self.configured_model or str(tags["models"][0].get("name", "qwen2.5:1.5b"))
            self._last_probe_error = ""
            self._on_log("本地模型：ollama / %s" % self.model)
            return self.backend
        # llama.cpp server：/v1/models
        models = self._http_json("http://127.0.0.1:8080/v1/models")
        if models and isinstance(models.get("data"), list) and models["data"]:
            self.backend = "llama.cpp"
            self.endpoint = "http://127.0.0.1:8080/v1/chat/completions"
            self.model = self.configured_model or str(models["data"][0].get("id", "local"))
            self._last_probe_error = ""
            self._on_log("本地模型：llama.cpp / %s" % self.model)
            return self.backend
        self.backend = ""
        self.endpoint = ""
        self.model = ""
        self._last_probe_error = "11434 / 8080 都没有监听"
        return ""

    def _probe_configured(self) -> str:
        """显式配置的地址：只认它，连不上就走规则（不偷偷连别的端口）。"""
        url = self.configured_endpoint
        is_ollama = ":11434" in url or url.rstrip("/").endswith("/api/chat")
        probe_url = url.rstrip("/")
        if probe_url.endswith("/api/chat"):
            probe_url = probe_url[: -len("/api/chat")] + "/api/tags"
        elif probe_url.endswith("/chat/completions"):
            probe_url = probe_url[: -len("/chat/completions")] + "/models"
        elif not probe_url.endswith("/models") and not probe_url.endswith("/api/tags"):
            probe_url = probe_url + ("/api/tags" if is_ollama else "/v1/models")
        data = self._http_json(probe_url, timeout=min(3.0, self.timeout))
        if data is None:
            self.backend = ""
            self._last_probe_error = "配置的地址 %s 不可达" % probe_url
            return ""
        self.backend = "ollama" if is_ollama else "llama.cpp"
        self.endpoint = self._chat_endpoint(url)
        self.model = self.configured_model
        if not self.model:
            if isinstance(data.get("models"), list) and data["models"]:
                self.model = str(data["models"][0].get("name", "local"))
            elif isinstance(data.get("data"), list) and data["data"]:
                self.model = str(data["data"][0].get("id", "local"))
            else:
                self.model = "local"
        self._last_probe_error = ""
        self._on_log("本地模型：%s / %s（配置地址）" % (self.backend, self.model))
        return self.backend

    def describe(self) -> str:
        if not self.enabled:
            return "大模型已关闭（只用快速回复）"
        backend = self.probe()
        if not backend:
            detail = ("；%s" % self._last_probe_error) if self._last_probe_error else ""
            return "未发现本地模型，走规则降级%s" % detail
        return "%s（%s）%s" % (backend, self.model, self.endpoint)

    # ---------- 对话 ----------
    def reset(self) -> None:
        with self._lock:
            self._history.clear()

    def respond(self, user_text: str, context: str = "") -> ChatReply:
        """双轨应答：先给命中命令词的现成确认语，再让模型补一句理解/动作。

        返回的 segments 已按"该说的顺序"排好：
        - 无模型：只有 [快速回复] 一段（或一条"没装模型"的说明）；
        - 有模型：["好的，开始巡逻…", "我会沿着设定路线前进，遇到人停下来识别。"]
        界面/播报层按 segments 依次显示与朗读，两段都有出声。
        """
        reply = self.chat(user_text, context)
        segments: List[str] = []
        if reply.quick_reply:
            segments.append(reply.quick_reply)
        if reply.source in ("llama.cpp", "ollama") and reply.text:
            if reply.text.strip() != reply.quick_reply.strip():
                segments.append(reply.text.strip())
        elif reply.text and not segments:
            segments.append(reply.text.strip())
        reply.segments = segments
        return reply

    def chat(self, user_text: str, context: str = "") -> ChatReply:
        started = time.monotonic()
        reply = ChatReply()
        if not (user_text or "").strip():
            reply.error = "空输入"
            return reply
        reply.quick_reply = quick_reply_for(user_text)
        backend = self.probe()
        if not backend:
            # 规则降级：有现成确认语就用，没有就说明没装模型
            reply.source = "rule"
            reply.text = reply.quick_reply or "这块需要本地模型来思考，当前还没启动模型服务。"
            reply.elapsed = time.monotonic() - started
            return reply
        system = self.system_prompt
        if context:
            system = system + "\n当前状态：" + context
        with self._lock:
            self._history.append({"role": "user", "content": user_text})
            messages = [{"role": "system", "content": system}] + self._history[-8:]
        try:
            if backend == "ollama":
                payload = {"model": self.model, "messages": messages, "stream": False,
                           "options": {"temperature": 0.6, "num_predict": self.max_tokens}}
                data = self._http_json(self.endpoint, payload, timeout=self.timeout)
                text = str(((data or {}).get("message") or {}).get("content", "")).strip()
            else:
                payload = {"model": self.model, "messages": messages, "temperature": 0.6,
                           "max_tokens": self.max_tokens, "stream": False}
                data = self._http_json(self.endpoint, payload, timeout=self.timeout)
                choices = (data or {}).get("choices") or []
                text = str(((choices[0] if choices else {}).get("message") or {}).get("content", "")).strip()
            if not text:
                raise RuntimeError("模型返回空")
            reply.text = text
            reply.source = backend
            with self._lock:
                self._history.append({"role": "assistant", "content": text})
        except Exception as exc:
            reply.error = str(exc)
            reply.source = "rule"
            reply.text = reply.quick_reply or "本地模型暂时没响应，请稍后再试。"
        reply.elapsed = time.monotonic() - started
        return reply
