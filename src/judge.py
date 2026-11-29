"""复用 Antigravity、Codex 或 DeepSeek Harness 进程进行视觉判分。"""

from __future__ import annotations

import atexit
import json
import math
import os
import queue
import re
import shutil
import subprocess
import threading
import time
from contextlib import closing, nullcontext
from importlib.util import find_spec
from pathlib import Path

from .codex_session import CodexSession
from .deepseek import DeepSeekSession

CONFIGURED_MODEL = os.environ.get("ZHIXUE_MODEL")
DEFAULT_MODEL = CONFIGURED_MODEL or "gemini-4-hydrogen"
DEFAULT_PROVIDER = os.environ.get("ZHIXUE_PROVIDER", "antigravity")
DEFAULT_REASONING_EFFORT = os.environ.get("ZHIXUE_REASONING_EFFORT", "low")
DEFAULT_SESSION_TURNS = max(2, int(os.environ.get("ZHIXUE_SESSION_TURNS", "15") or "15"))

_PROVIDER_ALIASES = {"agy": "antigravity", "dsh": "deepseek", "deepseek-harness": "deepseek"}
_PROVIDER_CLIS = {"antigravity": "agy", "codex": "codex"}
PROVIDER_CHOICES = ("auto", *_PROVIDER_CLIS, "deepseek", *_PROVIDER_ALIASES)

_MODEL_ALIASES = {
    "hydrogen4": "gemini-4-hydrogen",
    "hydrogen-4": "gemini-4-hydrogen",
    "gemini4-hydrogen": "gemini-4-hydrogen",
    "gemini-4": "gemini-4-hydrogen",
    "hydrogen4-low": "gemini-4-hydrogen-low",
    "hydrogen4-medium": "gemini-4-hydrogen-medium",
    "hydrogen4-high": "gemini-4-hydrogen-high",
    "hydrogen4-xhigh": "gemini-4-hydrogen-xhigh",
    "hydrogen-4-low": "gemini-4-hydrogen-low",
    "hydrogen-4-medium": "gemini-4-hydrogen-medium",
    "hydrogen-4-high": "gemini-4-hydrogen-high",
    "hydrogen-4-xhigh": "gemini-4-hydrogen-xhigh",
    "flash": "gemini-3.8-flash",
    "gemini-3.8": "gemini-3.8-flash",
}

_EFFORT_TIERS = ("low", "medium", "high", "xhigh")


def normalize_model(model: str) -> str:
    """将常见别名规范化为标准模型名。"""
    raw = (model or "").strip()
    if not raw or raw.lower() == "default":
        raw = DEFAULT_MODEL
    return _MODEL_ALIASES.get(raw.lower(), raw)


def resolve_antigravity_model(model: str, reasoning_effort: str | None = None) -> tuple[str, str]:
    """解析 Antigravity CLI 实际使用的 `(model_id, effort)`。"""
    norm = normalize_model(model)
    lower = norm.lower()

    # 若模型名已明确带档位后缀（例如 gemini-4-hydrogen-high），优先保留模型本身档位
    for tier in _EFFORT_TIERS:
        suffix = f"-{tier}"
        if lower.endswith(suffix) and (lower.startswith("gemini-4-hydrogen") or lower.startswith("gemini-3.8-flash")):
            return norm, (reasoning_effort or tier).lower()

    eff = (reasoning_effort or DEFAULT_REASONING_EFFORT).lower()
    if lower == "gemini-4-hydrogen":
        if eff in _EFFORT_TIERS:
            return f"gemini-4-hydrogen-{eff}", eff
        if eff == "max":
            return "gemini-4-hydrogen-xhigh", "xhigh"
        return "gemini-4-hydrogen-low", "low"

    if lower == "gemini-3.8-flash":
        tier = {"low": "low", "medium": "medium", "high": "high", "xhigh": "high", "max": "high"}.get(eff, "low")
        return f"gemini-3.8-flash-{tier}", eff

    return norm, eff


def active_model(model: str, reasoning_effort: str | None = None) -> str:
    """返回当前生效的规范化模型名。"""
    norm = normalize_model(model)
    if norm.lower().startswith(("gemini-4-hydrogen", "gemini-3.8-flash")):
        return resolve_antigravity_model(norm, reasoning_effort)[0]
    return norm


def resolve_provider(provider: str = "auto", model: str | None = None) -> str:
    """在判分前选定直连通道。模型调用失败时仍使用该通道。"""
    provider = (provider or "auto").lower()
    provider = _PROVIDER_ALIASES.get(provider, provider)
    if provider == "auto":
        name = model.strip().lower() if model else ""
        if name.startswith("deepseek"):
            return resolve_provider("deepseek")
        if name.startswith(("gemini", "hydrogen", "claude")):
            return resolve_provider("antigravity")
        if name.startswith("gpt-"):
            return resolve_provider("codex")
        if shutil.which("codex"):
            return "codex"
        if shutil.which("agy"):
            return "antigravity"
        if find_spec("deepseek_harness") is not None and os.environ.get("DEEPSEEK_API_KEY", "").strip():
            return "deepseek"
        raise RuntimeError("找不到可用的直连通道，请配置 agy、codex 或 DeepSeek Harness。")
    if provider in _PROVIDER_CLIS:
        command = _PROVIDER_CLIS[provider]
        if not shutil.which(command):
            raise RuntimeError(f"未找到 {provider} CLI，请安装并登录，并将 {command} 加入 PATH。")
        return provider
    if provider == "deepseek":
        if find_spec("deepseek_harness") is None:
            raise RuntimeError("未安装 DeepSeek Harness Python SDK，请运行 setup.ps1 -WithDeepSeek。")
        if not os.environ.get("DEEPSEEK_API_KEY", "").strip():
            raise RuntimeError("DeepSeek Harness 通道需要在当前终端设置 DEEPSEEK_API_KEY。")
        return provider
    raise ValueError(f"未知 provider：{provider}。可选值为 {', '.join(PROVIDER_CHOICES)}。")


def provider_model(provider: str, model: str | None) -> str | None:
    if model and model.strip() and model.strip().lower() != "default":
        return normalize_model(model)
    if provider == "deepseek":
        return "deepseek-flash"
    if provider == "codex":
        return None
    return DEFAULT_MODEL


def model_label(provider: str, model: str | None, effort: str | None) -> str:
    selected_model = provider_model(provider, model)
    if provider in {"antigravity", "agy"}:
        return active_model(selected_model, effort)
    return selected_model or "Codex CLI 默认模型"


def _prompt_content(prompt: str, images: list[Path]) -> str:
    image_lines = "\n".join(f"答卷图片：{p.resolve()}" for p in images)
    return f"{prompt}\n\n{image_lines}\n请调用工具读取上述本地图片并只输出要求的 JSON。"


def _extract_json_text(raw: str, selected: str) -> str:
    text = raw.strip()
    try:
        envelope = json.loads(text)
        if isinstance(envelope, dict):
            if envelope.get("status") == "ERROR":
                raise RuntimeError(f"{selected} 返回错误：{envelope.get('error') or envelope}")
            for key in ("response", "result", "text", "content", "output"):
                value = envelope.get(key)
                if isinstance(value, str):
                    text = value.strip()
                    break
    except json.JSONDecodeError:
        pass
    text = re.sub(r"^\s*```(?:json)?\s*|\s*```\s*$", "", text, flags=re.IGNORECASE).strip()
    match = re.search(r"\{.*\}", text, re.S)
    if not match:
        raise RuntimeError(f"{selected} 未返回 JSON：{text[-500:]}")
    return match.group(0)


def _norm_path(p: str | Path) -> str:
    return os.path.normcase(os.path.abspath(str(p)))


class AgySession:
    """常驻 `agy --input-format stream-json` 会话：一次启动、连续判多份卷子。"""

    def __init__(
        self,
        model: str = DEFAULT_MODEL,
        reasoning_effort: str | None = DEFAULT_REASONING_EFFORT,
        max_turns: int = DEFAULT_SESSION_TURNS,
        cwd: Path | None = None,
        init_timeout: float = 90.0,
        turn_timeout: float = 90.0,
    ) -> None:
        self.model, self.effort = resolve_antigravity_model(model, reasoning_effort)
        self.max_turns = max(2, int(max_turns))
        self.cwd = cwd
        self.init_timeout = init_timeout
        self.turn_timeout = turn_timeout

        self.proc: subprocess.Popen | None = None
        self._lines: queue.Queue[str | None] = queue.Queue()
        self._stderr_lines: list[str] = []
        self.turns = 0
        self.rubric_key: str | None = None
        self._lock = threading.Lock()
        self._closed = False
        atexit.register(self.close)

    def __enter__(self) -> "AgySession":
        return self

    def __exit__(self, *args) -> None:
        self.close()

    def _reader_loop(self, stream, target_queue: queue.Queue[str | None]) -> None:
        try:
            for line in stream:
                target_queue.put(line)
        except Exception:  # noqa: BLE001
            pass
        finally:
            target_queue.put(None)

    def _stderr_loop(self, stream, buf: list[str]) -> None:
        try:
            for line in stream:
                buf.append(line)
                if len(buf) > 50:
                    del buf[0]
        except Exception:  # noqa: BLE001
            pass

    def _start(self) -> None:
        self.close()
        self._closed = False
        self._lines = queue.Queue()
        self._stderr_lines = []
        self.turns = 0
        self.rubric_key = None

        cmd = [
            "agy",
            "-p", "",
            "--input-format", "stream-json",
            "--output-format", "stream-json",
            "--model", self.model,
            "--effort", self.effort,
            "--disable-slash-commands",
        ]
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(self.cwd) if self.cwd else None,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
        except FileNotFoundError as exc:
            raise RuntimeError("官方 CLI 不可用: agy") from exc

        self.proc = proc
        threading.Thread(target=self._reader_loop, args=(proc.stdout, self._lines), daemon=True).start()
        threading.Thread(target=self._stderr_loop, args=(proc.stderr, self._stderr_lines), daemon=True).start()

        deadline = time.monotonic() + self.init_timeout
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                self.close()
                raise RuntimeError("Antigravity CLI 会话初始化超时")
            try:
                line = self._lines.get(timeout=rem)
            except queue.Empty as exc:
                self.close()
                raise RuntimeError("Antigravity CLI 会话初始化超时") from exc
            if line is None:
                err = "".join(self._stderr_lines)[-600:]
                self.close()
                raise RuntimeError(f"Antigravity CLI 启动提前退出：{err or '无输出'}")
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            etype = ev.get("event")
            if etype == "init":
                return
            if etype == "result":
                res = ev.get("result") or {}
                err = res.get("error") or "".join(self._stderr_lines)[-600:]
                self.close()
                raise RuntimeError(f"Antigravity CLI 初始化失败：{err}")

    def has_rubric(self, rubric_key: str) -> bool:
        """当前常驻进程仍在生命周期内、未达轮次上限且已注入同一套评分标准。"""
        return (
            not self._closed
            and self.proc is not None
            and self.proc.poll() is None
            and 0 < self.turns < self.max_turns
            and self.rubric_key == rubric_key
        )

    def _ensure_alive(self) -> None:
        if self._closed or self.proc is None or self.proc.poll() is not None or self.turns >= self.max_turns:
            self._start()

    def ask(self, prompt: str, expected_images: list[Path] | None = None) -> str:
        with self._lock:
            self._ensure_alive()
            assert self.proc is not None and self.proc.stdin is not None
            payload = json.dumps({"event": "user", "message": {"role": "user", "content": prompt}}, ensure_ascii=False)
            try:
                self.proc.stdin.write(payload + "\n")
                self.proc.stdin.flush()
            except OSError as exc:
                self.close()
                raise RuntimeError(f"写入 Antigravity 会话失败：{exc}") from exc

            seen_reads: set[str] = set()
            seen_names: set[str] = set()
            deadline = time.monotonic() + self.turn_timeout
            while True:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    self.close()
                    raise RuntimeError("Antigravity 会话判分超时")
                try:
                    line = self._lines.get(timeout=rem)
                except queue.Empty as exc:
                    self.close()
                    raise RuntimeError("Antigravity 会话判分超时") from exc
                if line is None:
                    err = "".join(self._stderr_lines)[-600:]
                    self.close()
                    raise RuntimeError(f"Antigravity 会话意外断开：{err or 'EOF'}")
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue

                etype = ev.get("event")
                if etype == "step_update":
                    su = ev.get("step_update") or {}
                    if su.get("step_type") == "tool" and su.get("tool_name") in ("read_file", "view_file"):
                        params = (su.get("tool_info") or {}).get("parameters") or {}
                        p = (
                            params.get("Path")
                            or params.get("path")
                            or params.get("AbsolutePath")
                            or params.get("file_path")
                            or params.get("TargetFile")
                            or ""
                        )
                        if isinstance(p, str) and p:
                            seen_reads.add(_norm_path(p))
                            seen_names.add(Path(p).name.lower())
                elif etype == "result":
                    res = ev.get("result") or {}
                    status = str(res.get("status") or "").upper()
                    if status != "SUCCESS":
                        err = res.get("error") or res
                        self.close()
                        raise RuntimeError(f"Antigravity 判分失败：{err}")

                    if expected_images:
                        for img in expected_images:
                            norm_img = _norm_path(img)
                            if norm_img not in seen_reads and img.name.lower() not in seen_names:
                                self.close()
                                raise RuntimeError(f"模型未调用读图工具查看 {img.name}，已重置会话")

                    self.turns += 1
                    return str(res.get("response") or "").strip()

    def close(self) -> None:
        self._closed = True
        proc = self.proc
        self.proc = None
        self.rubric_key = None
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            proc.wait(timeout=5)
        except Exception:  # noqa: BLE001
            try:
                proc.kill()
                proc.wait(timeout=3)
            except Exception:  # noqa: BLE001
                pass


GradingSession = AgySession | CodexSession | DeepSeekSession


def open_session(
    model: str | None = None,
    provider: str = DEFAULT_PROVIDER,
    reasoning_effort: str | None = None,
    max_turns: int = DEFAULT_SESSION_TURNS,
    cwd: Path | None = None,
) -> GradingSession:
    """为本次阅卷打开对应通道的可复用进程。"""
    selected = resolve_provider(provider, model)
    selected_model = provider_model(selected, model)
    if selected == "codex":
        return CodexSession(selected_model, reasoning_effort or DEFAULT_REASONING_EFFORT)
    if selected == "deepseek":
        return DeepSeekSession(selected_model, reasoning_effort, max_turns)
    return AgySession(
        model=selected_model,
        reasoning_effort=reasoning_effort,
        max_turns=max_turns,
        cwd=cwd,
    )


def _rubric_text(questions: list[dict]) -> tuple[str, str]:
    blocks = []
    for q in questions:
        blocks.append(
            f"第{q['number']}题（满分{q['max_score']}分）\n"
            f"题干：{q['prompt']}\n"
            f"标准答案：{q['standard_answer']}\n"
            f"评分要点：{'；'.join(q.get('scoring_points') or []) or '（无）'}"
        )
    keys = ", ".join(f'"{q["number"]}":{{"score":<0到{q["max_score"]}之间的数字>}}' for q in questions)
    return "\n\n".join(blocks), keys


def _checked_scores(text: str, questions: list[dict]) -> dict:
    scores = json.loads(text)
    for question in questions:
        number = str(question["number"])
        entry = scores.get(number) if isinstance(scores, dict) else None
        score = entry.get("score") if isinstance(entry, dict) else None
        try:
            finite = not isinstance(score, bool) and math.isfinite(float(score))
        except (TypeError, ValueError, OverflowError):
            finite = False
        if not finite:
            raise RuntimeError(f"模型未返回第 {number} 题的有效分数。")
    return scores


def _score_schema(questions: list[dict]) -> dict:
    score = {
        "type": "object",
        "properties": {"score": {"type": ["number", "null"]}},
        "required": ["score"],
        "additionalProperties": False,
    }
    properties = {str(q["number"]): score for q in questions}
    return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}


def grade_image(
    model: str | None,
    img: Path,
    questions: list[dict],
    provider: str = DEFAULT_PROVIDER,
    reasoning_effort: str | None = None,
    session: GradingSession | None = None,
) -> dict:
    """返回经校验的分数。调用方可为整批答卷提供一个会话。"""
    rubric, keys = _rubric_text(questions)
    scope = nullcontext(session) if session is not None else closing(open_session(model, provider, reasoning_effort))
    with scope as active:
        if isinstance(active, CodexSession):
            prompt = "根据下列评分细则独立批改附图。等价解法照常给分，错误或空白为 0 分，部分正确按步骤给分。图片无法辨认时 score 返回 null。\n\n"
            return _checked_scores(active.ask(prompt + rubric, [img], _score_schema(questions)), questions)

        prompt = (
            "根据下列评分细则独立批改答卷。等价解法照常给分，完全错误或空白为 0 分，部分正确按步骤给分。\n"
            "没读到图片或无法辨认时返回 {\"error\":\"无法读取答卷\"}。\n\n"
            + rubric
            + f"\n\n只输出一个纯 JSON 对象：{{{keys}}}"
        )
        if isinstance(active, DeepSeekSession):
            return _checked_scores(_extract_json_text(active.ask(prompt, [img]), "deepseek"), questions)

        rubric_key = f"{hash(rubric)}:{keys}"
        if active.has_rubric(rubric_key):
            prompt = (
                f"继续批改下一份独立学生答卷。必须先调用工具读取本地图片：{img.resolve()}\n"
                "严格按本会话第1轮的题干、标准答案与评分要点独立评分，严禁参考前序学生的分数或作答。\n"
                f"极速输出，只输出一个纯 JSON 对象：{{{keys}}}"
            )
        else:
            prompt = _prompt_content(prompt, [img])
        raw = active.ask(prompt, expected_images=[img])
        scores = _checked_scores(_extract_json_text(raw, "antigravity"), questions)
        active.rubric_key = rubric_key
        return scores


def clamp(score, max_score: int) -> int:
    try:
        v = float(score)
    except (TypeError, ValueError):
        return 0
    return max(0, min(max_score, int(round(v))))
