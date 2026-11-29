"""判分：支持 Antigravity（默认 Hydrogen 4）、Codex 官方 CLI 与本地网桥。

特性：
- 默认使用 Antigravity 官方 CLI + Gemini 4 Hydrogen（`gemini-4-hydrogen`）
- 在线批量 / 回评 / 离线并发可复用 `AgySession`（`--input-format stream-json`），
  跳过每份答卷近 30 秒的 CLI 冷启动开销，并校验每轮确实读取了目标答题卡图片
"""

from __future__ import annotations

import atexit
import base64
import json
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
from urllib.request import ProxyHandler, Request, build_opener, urlopen

BRIDGE = os.environ.get("ZHIXUE_BRIDGE", "http://127.0.0.1:8788/v1/chat/completions")
DEFAULT_MODEL = os.environ.get("ZHIXUE_MODEL", "gemini-4-hydrogen")
DEFAULT_PROVIDER = os.environ.get("ZHIXUE_PROVIDER", "antigravity")
DEFAULT_REASONING_EFFORT = os.environ.get("ZHIXUE_REASONING_EFFORT", "low")
DEFAULT_SESSION_TURNS = max(1, int(os.environ.get("ZHIXUE_SESSION_TURNS", "15") or "15"))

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


def _bridge_models_url() -> str:
    parts = urlsplit(BRIDGE)
    return urlunsplit((parts.scheme, parts.netloc, "/v1/models", "", ""))


def _urlopen(req_or_url, timeout: float):
    """支持测试 monkeypatch judge.urlopen，同时真实运行时绕过系统代理。"""
    if urlopen is not urllib.request.urlopen:
        return urlopen(req_or_url, timeout=timeout)
    return build_opener(ProxyHandler({})).open(req_or_url, timeout=timeout)


def _bridge_available() -> bool:
    """快速探测本地网桥 `/v1/models` 是否在线。"""
    try:
        _urlopen(_bridge_models_url(), timeout=2.0)
        return True
    except Exception:  # noqa: BLE001
        return False


def resolve_provider(provider: str = "auto") -> str:
    """解析模型通道：显式值严格校验自身；`auto` 按 bridge → codex → antigravity 顺序选择。"""
    provider = (provider or "auto").lower()
    if provider not in {"auto", "bridge", "codex", "antigravity"}:
        raise ValueError(f"未知 provider: {provider}（可选 auto/bridge/codex/antigravity）")
    if provider == "bridge":
        return "bridge"
    if provider == "codex":
        if shutil.which("codex"):
            return "codex"
        raise RuntimeError("未找到官方 Codex CLI：请确认 codex.exe 已安装并已登录")
    if provider == "antigravity":
        if shutil.which("agy"):
            return "antigravity"
        raise RuntimeError("未找到可确认的官方 Antigravity CLI：请安装/配置 agy.exe")

    if _bridge_available():
        return "bridge"
    if shutil.which("codex"):
        return "codex"
    if shutil.which("agy"):
        return "antigravity"
    raise RuntimeError("未找到可用的模型调用通道（bridge/codex/antigravity）")


_DEFAULT_RESOLVE_PROVIDER = resolve_provider


def select_provider(provider: str = "auto", model: str = "") -> str:
    """支持按模型系列优先直连 Antigravity，同时兼容单参 `resolve_provider` 的测试替身。"""
    if resolve_provider is not _DEFAULT_RESOLVE_PROVIDER:
        return resolve_provider(provider)
    norm = normalize_model(model).lower() if model else ""
    if (provider or "auto").lower() == "auto" and norm.startswith(("gemini-4", "hydrogen", "gemini", "claude")):
        if shutil.which("agy"):
            return "antigravity"
    return resolve_provider(provider)


def _prompt_content(prompt: str, images: list[Path]) -> str:
    # Official CLIs receive local paths; bridge calls use a separate multimodal body.
    image_lines = "\n".join(f"答卷图片：{p.resolve()}" for p in images)
    return f"{prompt}\n\n{image_lines}\n请调用工具读取上述本地图片并只输出要求的 JSON。"


def _run_official(cmd: list[str], input_text: str | None = None, timeout: int = 600) -> str:
    run_kwargs: dict = {
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
    }
    if input_text is None:
        run_kwargs["stdin"] = subprocess.DEVNULL
    else:
        run_kwargs["input"] = input_text

    # Windows 子进程的后代可能继承输出句柄。用临时文件避免等待管道关闭。
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        try:
            proc = subprocess.run(cmd, stdout=out, stderr=err, **run_kwargs)
        except FileNotFoundError as exc:
            raise RuntimeError(f"官方 CLI 不可用: {cmd[0]}") from exc
        out.seek(0)
        stdout = out.read().decode("utf-8", errors="replace").strip()
        if proc.returncode:
            err.seek(0)
            stderr = err.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"官方 CLI 失败（退出码 {proc.returncode}）：{(stderr or stdout)[-1000:]}")
        return stdout


def call_codex(model: str, prompt: str, images: list[Path], reasoning_effort: str) -> str:
    cmd = [
        "codex", "exec", "--skip-git-repo-check", "--ephemeral", "--model", model,
        "--config", f"model_reasoning_effort={reasoning_effort}",
    ]
    for image in images:
        cmd += ["--image", str(image)]
    return _run_official(cmd, prompt)


def call_bridge(model: str, prompt: str, images: list[Path]) -> str:
    """通过本地网桥调用模型（多模态直传，无冷启动开销）。"""
    content: list[dict] = [{"type": "text", "text": prompt}]
    for img in images:
        b64 = base64.b64encode(img.read_bytes()).decode()
        content.append({
            "type": "image_url",
            "image_url": {"url": f"data:image/png;base64,{b64}"},
        })
    body = {
        "model": normalize_model(model),
        "temperature": 0,
        "messages": [
            {"role": "system", "content": "你是高中数学阅卷老师。只输出 JSON，不要解释。"},
            {"role": "user", "content": content},
        ],
    }
    req = Request(
        BRIDGE,
        data=json.dumps(body, ensure_ascii=False).encode(),
        headers={"Content-Type": "application/json"},
    )
    raw = json.loads(_urlopen(req, timeout=180).read().decode())
    text = raw["choices"][0]["message"]["content"].strip()
    return re.sub(r"^\s*```(?:json)?\s*|\s*```\s*$", "", text, flags=re.IGNORECASE).strip()


def call_antigravity(model: str, prompt: str, images: list[Path], reasoning_effort: str | None = None) -> str:
    """单轮调用官方 Antigravity CLI（无会话复用）。"""
    resolved_model, resolved_effort = resolve_antigravity_model(model, reasoning_effort)
    content = _prompt_content(prompt, images)
    cmd = [
        "agy",
        f"--print={content}",
        "--model", resolved_model,
        "--effort", resolved_effort,
        "--output-format", "json",
        "--disable-slash-commands",
    ]
    return _run_official(cmd)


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
        self.max_turns = max(1, int(max_turns))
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


def open_session(
    model: str = DEFAULT_MODEL,
    provider: str = DEFAULT_PROVIDER,
    reasoning_effort: str | None = DEFAULT_REASONING_EFFORT,
    max_turns: int = DEFAULT_SESSION_TURNS,
    cwd: Path | None = None,
) -> AgySession | None:
    """若当前通道为 `antigravity` 且 `max_turns > 1`，创建可复用的常驻会话。"""
    if max_turns <= 1:
        return None
    if select_provider(provider, model=model) != "antigravity":
        return None
    return AgySession(
        model=model,
        reasoning_effort=reasoning_effort,
        max_turns=max_turns,
        cwd=cwd,
    )


def call_model(
    model: str,
    prompt: str,
    images: list[Path],
    provider: str = DEFAULT_PROVIDER,
    reasoning_effort: str | None = DEFAULT_REASONING_EFFORT,
    session: AgySession | None = None,
) -> str:
    selected = select_provider(provider, model=model)
    eff = reasoning_effort or DEFAULT_REASONING_EFFORT
    if selected == "bridge":
        raw = call_bridge(model, prompt, images)
    elif selected == "codex":
        raw = call_codex(normalize_model(model), prompt, images, eff)
    elif session is not None:
        raw = session.ask(_prompt_content(prompt, images), expected_images=images)
    else:
        raw = call_antigravity(model, prompt, images, reasoning_effort)
    return _extract_json_text(raw, selected)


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


def grade_image(
    model: str,
    img: Path,
    questions: list[dict],
    provider: str = DEFAULT_PROVIDER,
    reasoning_effort: str | None = DEFAULT_REASONING_EFFORT,
    session: AgySession | None = None,
) -> dict:
    """返回 `{题号: {"score": 分数}}`。复用会话时仅首轮发送完整评分细则。"""
    rubric, keys = _rubric_text(questions)
    rubric_key = f"{hash(rubric)}:{keys}"

    if session is not None and session.has_rubric(rubric_key):
        prompt = (
            f"继续批改下一份独立学生答卷。必须先调用工具读取本地图片：{img.resolve()}\n"
            "严格按本会话第1轮的题干、标准答案与评分要点独立评分，严禁参考前序学生的分数或作答。\n"
            f"极速输出，只输出一个纯 JSON 对象：{{{keys}}}"
        )
        raw = session.ask(prompt, expected_images=[img])
        return json.loads(_extract_json_text(raw, "antigravity"))

    prompt = (
        "这是学生答题卡的扫描图。请逐题对照标准答案评分。\n"
        "评分规则：\n"
        "- 与标准答案等价（写法不同也算对）→ 满分\n"
        "- 完全错误 / 未作答 → 0 分\n"
        "- 解答题按步骤给分，允许部分分\n"
        "- 极速输出：绝对不要输出任何给分理由或分析，只输出题号与得分数！\n"
        "- 若后续在同一会话中继续发来新图片路径，每份均为不同学生的独立答卷，须重新读图独立给分。\n\n"
        + rubric
        + f"\n\n只输出一个纯 JSON 对象：{{{keys}}}"
    )
    if session is not None:
        selected = select_provider(provider, model=model)
        if selected == "antigravity":
            raw = session.ask(_prompt_content(prompt, [img]), expected_images=[img])
            session.rubric_key = rubric_key
            return json.loads(_extract_json_text(raw, selected))

    return json.loads(call_model(model, prompt, [img], provider, reasoning_effort))


def clamp(score, max_score: int) -> int:
    try:
        v = float(score)
    except (TypeError, ValueError):
        return 0
    return max(0, min(max_score, int(round(v))))
