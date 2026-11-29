import base64
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from src import cli, judge


def test_auto_prefers_bridge_without_checking_cli(monkeypatch):
    monkeypatch.setattr(judge, "_bridge_available", lambda: True)
    monkeypatch.setattr(judge.shutil, "which", lambda name: pytest.fail(f"unexpected CLI probe: {name}"))
    assert judge.resolve_provider("auto") == "bridge"


def test_auto_falls_back_to_codex_then_antigravity(monkeypatch):
    monkeypatch.setattr(judge, "_bridge_available", lambda: False)
    monkeypatch.setattr(judge.shutil, "which", lambda name: "x" if name == "codex" else None)
    assert judge.resolve_provider("auto") == "codex"

    monkeypatch.setattr(judge.shutil, "which", lambda name: "x" if name == "agy" else None)
    assert judge.resolve_provider("auto") == "antigravity"


def test_explicit_bridge_does_not_probe_availability(monkeypatch):
    monkeypatch.setattr(judge, "_bridge_available", lambda: pytest.fail("explicit bridge must not probe"))
    assert judge.resolve_provider("bridge") == "bridge"


def test_bridge_available_probes_v1_models(monkeypatch):
    seen = {}

    def fake_urlopen(url, timeout):
        seen["url"] = url
        seen["timeout"] = timeout
        return object()

    monkeypatch.setattr(judge, "urlopen", fake_urlopen)
    assert judge._bridge_available() is True
    assert seen == {
        "url": "http://127.0.0.1:8788/v1/models",
        "timeout": 2.0,
    }


def test_explicit_antigravity_missing_is_clear(monkeypatch):
    monkeypatch.setattr(judge.shutil, "which", lambda name: None)
    with pytest.raises(RuntimeError, match="Antigravity"):
        judge.resolve_provider("antigravity")


def test_call_bridge_sends_text_and_base64_images(monkeypatch):
    seen = {}

    class Response:
        def read(self):
            return json.dumps({
                "choices": [{"message": {"content": "```json\n{\"ok\": true}\n```"}}]
            }).encode()

    def fake_urlopen(request, timeout):
        seen["url"] = request.full_url
        seen["timeout"] = timeout
        seen["body"] = json.loads(request.data.decode())
        return Response()

    monkeypatch.setattr(judge, "urlopen", fake_urlopen)
    image = Path("tmp") / "test_bridge_answer.jpg"
    image.write_bytes(b"image-bytes")
    try:
        out = judge.call_bridge("gemini-3.8-flash", "score this", [image])
    finally:
        image.unlink(missing_ok=True)

    assert out == '{"ok": true}'
    assert seen["timeout"] == 180
    assert seen["body"]["model"] == "gemini-3.8-flash"
    assert seen["body"]["messages"][0] == {
        "role": "system",
        "content": "你是高中数学阅卷老师。只输出 JSON，不要解释。",
    }
    content = seen["body"]["messages"][1]["content"]
    assert content[0] == {"type": "text", "text": "score this"}
    assert content[1]["type"] == "image_url"
    assert content[1]["image_url"]["url"] == (
        "data:image/png;base64," + base64.b64encode(b"image-bytes").decode()
    )


def test_call_model_dispatches_bridge_and_extracts_json(monkeypatch):
    image = Path("tmp") / "test_bridge_dispatch.jpg"
    image.write_bytes(b"x")
    try:
        monkeypatch.setattr(judge, "resolve_provider", lambda provider: "bridge")
        monkeypatch.setattr(judge, "call_bridge", lambda model, prompt, images: "{\"1\": {\"score\": 2}}")

        assert judge.call_model("gemini-3.8-flash", "score", [image], "auto", "low") == (
            '{"1": {"score": 2}}'
        )
    finally:
        image.unlink(missing_ok=True)


def test_official_cli_returns_when_a_descendant_inherits_output():
    import sys

    sleeper = "import time; time.sleep(6)"
    script = (
        "import subprocess, sys; "
        f"subprocess.Popen([sys.executable, '-c', {sleeper!r}]); "
        "print('ready', flush=True)"
    )
    assert judge._run_official([sys.executable, "-c", script], timeout=3) == "ready"


def test_codex_command(monkeypatch):
    seen = {}

    def fake_run(cmd, input_text=None, timeout=600):
        seen["cmd"] = cmd
        seen["input_text"] = input_text
        return "{}"

    monkeypatch.setattr(judge, "_run_official", fake_run)
    img = Path("tmp") / "test_codex.jpg"
    img.write_bytes(b"x")
    try:
        out = judge.call_codex("gpt-6.1-terra", "score", [img], "medium")
    finally:
        img.unlink(missing_ok=True)
    assert out == "{}"
    assert seen["cmd"][0:2] == ["codex", "exec"]
    assert "--image" in seen["cmd"]
    assert seen["input_text"] == "score"
    assert any("model_reasoning_effort=medium" in x for x in seen["cmd"])


def test_three_commands_accept_bridge_provider():
    parser = cli.build_parser()
    for command in ("grade", "review", "batch"):
        args = parser.parse_args([command, "--provider", "bridge"])
        assert args.provider == "bridge"


def test_review_does_not_expose_workers_option():
    parser = cli.build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["review", "--workers", "4"])


def test_review_is_serial_and_does_not_use_workers(monkeypatch):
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
    monkeypatch.setattr(cli.api, "download", lambda url, path: Path("tmp") / f"{url}.jpg")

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
        provider="bridge",
        reasoning_effort="low",
        commit=True,
    )

    assert cli.cmd_review(args) == 0
    assert calls == [
        "collect", "grade-u1", "commit-i1",
        "collect", "grade-u2", "commit-i2",
    ]
    assert seen_snapshots == [set(), {"s1"}]
