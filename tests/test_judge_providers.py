import base64
import sys
from types import SimpleNamespace

import pytest

from src import cli, judge
from src import deepseek


def test_auto_falls_back_to_available_direct_provider(monkeypatch):
    monkeypatch.setattr(judge.shutil, "which", lambda name: "x" if name == "codex" else None)
    assert judge.resolve_provider("auto") == "codex"

    monkeypatch.setattr(judge.shutil, "which", lambda name: "x" if name == "agy" else None)
    assert judge.resolve_provider("auto") == "antigravity"

    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-only")
    monkeypatch.setattr(judge, "find_spec", lambda name: object())
    monkeypatch.setattr(judge.shutil, "which", lambda name: None)
    assert judge.resolve_provider("auto") == "deepseek"
    assert judge.resolve_provider("auto", model="deepseek-flash") == "deepseek"


def test_deepseek_reports_missing_setup(monkeypatch):
    monkeypatch.setattr(judge, "find_spec", lambda name: None)
    with pytest.raises(RuntimeError, match="SDK"):
        judge.resolve_provider("dsh")
    monkeypatch.setattr(judge, "find_spec", lambda name: object())
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    with pytest.raises(RuntimeError, match="DEEPSEEK_API_KEY"):
        judge.resolve_provider("deepseek")


def test_explicit_antigravity_missing_is_clear(monkeypatch):
    monkeypatch.setattr(judge.shutil, "which", lambda name: None)
    with pytest.raises(RuntimeError, match="agy"):
        judge.resolve_provider("antigravity")


def test_deepseek_sdk_sends_inline_images_with_detected_mime_type(monkeypatch, tmp_path):
    seen = {}

    class Harness:
        def __init__(self, **options):
            seen.update(options)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            seen["closed"] = True

        def run(self, content):
            seen["content"] = content
            return SimpleNamespace(finish_reason="completed", final_response='{"1":{"score":2}}')

    monkeypatch.setitem(sys.modules, "deepseek_harness", SimpleNamespace(DeepSeekHarness=Harness))
    image = tmp_path / "answer.jpg"
    image.write_bytes(b"\x89PNG\r\n\x1a\n")

    assert deepseek.call_deepseek("deepseek-flash", "评分", [image], None) == '{"1":{"score":2}}'
    assert seen["closed"]
    assert seen["profile"] == "sdk-minimal"
    assert seen["provider"] == "deepseek-official"
    assert seen["model"] == "deepseek-flash"
    assert seen["content"] == [
        {"type": "text", "text": "评分"},
        {"type": "image", "data": base64.b64encode(image.read_bytes()).decode(), "mimeType": "image/png"},
    ]


def test_official_cli_returns_when_a_descendant_inherits_output():
    sleeper = "import time; time.sleep(6)"
    script = (
        "import subprocess, sys; "
        f"subprocess.Popen([sys.executable, '-c', {sleeper!r}]); "
        "print('ready', flush=True)"
    )
    assert judge._run_official([sys.executable, "-c", script], timeout=3) == "ready"


@pytest.mark.parametrize("model", [None, "gpt-6.1-terra"])
def test_codex_command(monkeypatch, tmp_path, model):
    seen = {}

    def fake_run(cmd, input_text=None, timeout=600):
        seen["cmd"] = cmd
        seen["input_text"] = input_text
        return "{}"

    monkeypatch.setattr(judge, "_run_official", fake_run)
    img = tmp_path / "test_codex.jpg"
    img.write_bytes(b"x")
    out = judge.call_codex(model, "score", [img], "medium")
    assert out == "{}"
    assert seen["cmd"][0:2] == ["codex", "exec"]
    assert "--image" in seen["cmd"]
    assert ("--model" in seen["cmd"]) == bool(model)
    assert seen["cmd"][-2:] == ["--", "-"]
    assert seen["input_text"] == "score"
    assert any("model_reasoning_effort=medium" in x for x in seen["cmd"])


def test_codex_reuses_server_with_independent_grading_threads(monkeypatch, tmp_path):
    session = judge.CodexSession("gpt-6.2-sol", "low")
    events = []
    requests = []
    thread_index = 0

    def request(method, parameters, deadline, on_event=None):
        nonlocal thread_index
        requests.append((method, parameters))
        if method == "thread/start":
            thread_index += 1
            return {"thread": {"id": str(thread_index)}}
        if method == "turn/start":
            thread = parameters["threadId"]
            events.extend([
                {"method": "item/completed", "params": {"threadId": thread, "item": {
                    "type": "agentMessage", "text": '{"12":{"score":2}}',
                }}},
                {"method": "turn/completed", "params": {"threadId": thread, "turn": {"status": "completed"}}},
            ])
        return {}

    monkeypatch.setattr(session, "_start", lambda: None)
    monkeypatch.setattr(session, "_request", request)
    monkeypatch.setattr(session, "_read", lambda deadline: events.pop(0))
    question = {"number": 12, "prompt": "题目", "standard_answer": "答案", "max_score": 3}
    for name in ("first.png", "second.png"):
        assert judge.grade_image(None, tmp_path / name, [question], "codex", session=session) == {"12": {"score": 2}}

    assert [method for method, _ in requests] == ["thread/start", "turn/start", "thread/unsubscribe"] * 2
    turns = [params for method, params in requests if method == "turn/start"]
    assert [params["threadId"] for params in turns] == ["1", "2"]
    assert all(params["effort"] == "low" and params["outputSchema"]["required"] == ["12"] for params in turns)
    assert [params["input"][1]["path"] for params in turns] == [str(tmp_path / "first.png"), str(tmp_path / "second.png")]


@pytest.mark.parametrize("provider", ["agy", "codex", "deepseek", "dsh", "auto"])
def test_three_commands_accept_direct_providers(provider):
    parser = cli.build_parser()
    for command in ("grade", "review", "batch"):
        args = parser.parse_args([command, "--provider", provider])
        assert args.provider == provider


def test_review_does_not_expose_workers_option():
    parser = cli.build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["review", "--workers", "4"])


@pytest.mark.parametrize("provider", ["antigravity", "codex", "deepseek"])
def test_review_is_serial_and_does_not_use_workers(monkeypatch, tmp_path, provider):
    questions = [{"number": 10, "max_score": 2, "topic_key": "10,-1"}]
    papers = [
        {"student": "s1", "old": {"10,-1": 0}, "url": "u1", "item_id": "i1"},
        {"student": "s2", "old": {"10,-1": 1}, "url": "u2", "item_id": "i2"},
    ]
    calls = []
    remaining = list(papers)
    seen_snapshots = []

    monkeypatch.setattr(cli.api, "topic_default", lambda: "10,-1")
    monkeypatch.setattr(cli, "_questions", lambda topic: questions)
    def fake_collect(topic, want, qnum, seen):
        assert want == 1
        calls.append("collect")
        seen_snapshots.append(set(seen))
        if not remaining:
            return []
        paper = remaining.pop(0)
        seen.add(paper["student"])
        return [paper]

    monkeypatch.setattr(cli, "_collect", fake_collect)
    monkeypatch.setattr(cli.api, "download", lambda url, path: tmp_path / f"{url}.jpg")
    monkeypatch.setattr(cli.judge, "open_session", lambda **kwargs: None)

    def fake_grade(model, img, qs, provider, reasoning_effort):
        calls.append(f"grade-{img.stem}")
        return {"10": {"score": 2, "reason": "ok"}}

    monkeypatch.setattr(cli.judge, "grade_image", fake_grade)
    monkeypatch.setattr(cli.api, "commit", lambda scores, item_id: calls.append(f"commit-{item_id}") or {"result": "success"})
    monkeypatch.setattr(cli, "_append_log", lambda *args, **kwargs: None)
    monkeypatch.setattr(cli, "ThreadPoolExecutor", lambda *args, **kwargs: pytest.fail("review must be serial"))

    args = SimpleNamespace(
        topic="",
        count=2,
        model="gemini-3.8-flash",
        provider=provider,
        reasoning_effort="low",
        commit=True,
    )

    assert cli.cmd_review(args) == 0
    assert calls == [
        "collect", "grade-u1", "commit-i1",
        "collect", "grade-u2", "commit-i2",
    ]
    assert seen_snapshots == [set(), {"s1"}]
