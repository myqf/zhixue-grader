import csv
import io
import json
import socket
from pathlib import Path
from types import SimpleNamespace

import pytest

from src import api, cli, judge


def test_default_model_and_provider_use_hydrogen4():
    assert judge.DEFAULT_MODEL == "gemini-4-hydrogen"
    assert judge.DEFAULT_PROVIDER == "antigravity"
    assert judge.normalize_model("hydrogen4") == "gemini-4-hydrogen"
    assert judge.normalize_model("Hydrogen-4") == "gemini-4-hydrogen"
    assert judge.normalize_model("hydrogen4-medium") == "gemini-4-hydrogen-medium"
    assert judge.resolve_antigravity_model("hydrogen4", "low") == ("gemini-4-hydrogen-low", "low")
    assert judge.resolve_antigravity_model("gemini-4-hydrogen-high", None) == ("gemini-4-hydrogen-high", "high")
    assert judge.resolve_antigravity_model("gemini-4-hydrogen", "max") == ("gemini-4-hydrogen-xhigh", "xhigh")


def test_auto_selects_by_model_family(monkeypatch):
    monkeypatch.setattr(judge.shutil, "which", lambda name: "C:/agy.exe" if name == "agy" else "C:/codex.exe")
    assert judge.resolve_provider("auto", model="hydrogen4") == "antigravity"
    assert judge.resolve_provider("auto", model="gpt-6-luna") == "codex"


def test_clean_html_answer_extracts_embedded_latex():
    raw = (
        '解：<bdo class="substruct-mark red" contenteditable="false">'
        '<img data-latex="B%3D%5C%7Bx%5Cmid%20x%5Cle%20-2%5C%7D" src="https://example.com/a.png"/></bdo>'
        '<br/><p>所以 &nbsp; A &cup; B &ge; 0</p>'
    )
    cleaned = api.clean_html_answer(raw)
    assert "B=\\{x\\mid x\\le -2\\}" in cleaned
    assert "<bdo" not in cleaned
    assert "<img" not in cleaned
    assert "≥" in cleaned
    assert "∪" in cleaned


def test_cookie_header_does_not_clobber_jsessionid_with_other_marking_cookie(tmp_path, monkeypatch):
    state = tmp_path / "state.json"
    state.write_text(
        json.dumps({
            "cookies": [
                {"name": "JSESSIONID", "value": "wrong_root", "domain": "www.zhixue.com", "path": "/"},
                {"name": "JSESSIONID", "value": "right_marking", "domain": "pt-ali-bj.zhixue.com", "path": "/marking"},
                {"name": "SERVERID", "value": "node123", "domain": "pt-ali-bj.zhixue.com", "path": "/marking"},
                {"name": "tlsysSessionId", "value": "tl_ok", "domain": "pt-ali-bj.zhixue.com", "path": "/"},
            ]
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(api, "STATE", state)
    monkeypatch.setattr(api, "_COOKIE_CACHE", None)
    header = api.cookie_header(api.HOST)
    assert "JSESSIONID=right_marking" in header
    assert "SERVERID=node123" in header
    assert "tlsysSessionId=tl_ok" in header
    assert "wrong_root" not in header
    assert api.cookie_header("https://pt-ali-bj-re.zhixue.com") == ""


def test_marking_post_uses_the_saved_host_and_its_cookie(tmp_path, monkeypatch):
    state = tmp_path / "state.json"
    origin = "https://pt-ali-bj-re.zhixue.com"
    state.write_text(json.dumps({"cookies": [
        {"name": "JSESSIONID", "value": "legacy", "domain": "pt-ali-bj.zhixue.com", "path": "/marking"},
        {"name": "JSESSIONID", "value": "new", "domain": "pt-ali-bj-re.zhixue.com", "path": "/marking"},
    ]}), encoding="utf-8")
    monkeypatch.setattr(api, "STATE", state)
    monkeypatch.setattr(api, "_COOKIE_CACHE", None)
    monkeypatch.setattr(api, "config", lambda: {"marking_origin": origin})

    def request(url, **kwargs):
        assert url == origin + "/marking/test"
        assert kwargs["headers"]["Cookie"] == "JSESSIONID=new"
        return 200, {}, b'{"code": 200}'

    monkeypatch.setattr(api, "_request_raw", request)
    assert api.post("/marking/test", {}) == {"code": 200}



def test_api_does_not_monkeypatch_global_socket():
    assert socket.create_connection.__module__ == "socket"


class _FakeStdin:
    def __init__(self, on_write):
        self.messages = []
        self._on_write = on_write
        self.closed = False

    def write(self, data):
        self.messages.append(data)
        self._on_write(data)

    def flush(self):
        pass

    def close(self):
        self.closed = True


class _FakeProc:
    def __init__(self, responses_by_turn):
        self.responses_by_turn = list(responses_by_turn)
        self.turn = 0
        self.stderr = io.StringIO("")
        self._rc = None
        self.r_pipe_lines = []
        self._cond_idx = 0
        import queue
        self._q = queue.Queue()
        self._q.put(json.dumps({"event": "init", "init": {"model": "gemini-4-hydrogen-low"}}) + "\n")
        self.stdin = _FakeStdin(self._handle_write)
        self.stdout = self._iter_stdout()

    def _iter_stdout(self):
        while True:
            item = self._q.get()
            if item is None:
                return
            yield item

    def _handle_write(self, line):
        ev = json.loads(line)
        assert ev["event"] == "user"
        if self.turn < len(self.responses_by_turn):
            events = self.responses_by_turn[self.turn]
            self.turn += 1
            for item in events:
                self._q.put(json.dumps(item) + "\n")

    def poll(self):
        return self._rc

    def wait(self, timeout=None):
        self._rc = 0
        self._q.put(None)
        return 0

    def kill(self):
        self._rc = -9
        self._q.put(None)


def test_agy_session_reuses_rubric_verifies_read_and_rotates(monkeypatch, tmp_path):
    img1 = tmp_path / "stu1.jpg"
    img2 = tmp_path / "stu2.jpg"
    img3 = tmp_path / "stu3.jpg"
    for p in (img1, img2, img3):
        p.write_bytes(b"jpgdata")

    created_procs = []

    def fake_popen(cmd, **kwargs):
        if len(created_procs) == 0:
            proc = _FakeProc([
                [
                    {"event": "step_update", "step_update": {"step_type": "tool", "tool_name": "read_file", "tool_info": {"parameters": {"Path": str(img1)}}}},
                    {"event": "result", "result": {"status": "SUCCESS", "response": '{"12":{"score":13}}'}},
                ],
                [
                    {"event": "step_update", "step_update": {"step_type": "tool", "tool_name": "read_file", "tool_info": {"parameters": {"Path": str(img2)}}}},
                    {"event": "result", "result": {"status": "SUCCESS", "response": '{"12":{"score":9}}'}},
                ],
            ])
        else:
            proc = _FakeProc([
                [
                    {"event": "step_update", "step_update": {"step_type": "tool", "tool_name": "read_file", "tool_info": {"parameters": {"Path": str(img3)}}}},
                    {"event": "result", "result": {"status": "SUCCESS", "response": '{"12":{"score":15}}'}},
                ],
            ])
        created_procs.append(proc)
        return proc

    monkeypatch.setattr(judge.subprocess, "Popen", fake_popen)
    qs = [{"number": 12, "max_score": 15, "prompt": "P12", "standard_answer": "A", "scoring_points": ["pt1"], "topic_key": "12,-1"}]

    with judge.AgySession(model="hydrogen4", reasoning_effort="low", max_turns=2) as sess:
        r1 = judge.grade_image("hydrogen4", img1, qs, provider="antigravity", reasoning_effort="low", session=sess)
        r2 = judge.grade_image("hydrogen4", img2, qs, provider="antigravity", reasoning_effort="low", session=sess)
        # Turn limit 2 reached -> has_rubric must be False so turn 3 starts fresh process with full rubric!
        assert sess.has_rubric(sess.rubric_key) is False
        r3 = judge.grade_image("hydrogen4", img3, qs, provider="antigravity", reasoning_effort="low", session=sess)

    assert r1 == {"12": {"score": 13}}
    assert r2 == {"12": {"score": 9}}
    assert r3 == {"12": {"score": 15}}
    assert len(created_procs) == 2

    m1 = json.loads(created_procs[0].stdin.messages[0])["message"]["content"]
    m2 = json.loads(created_procs[0].stdin.messages[1])["message"]["content"]
    m3 = json.loads(created_procs[1].stdin.messages[0])["message"]["content"]
    assert "pt1" in m1
    assert "第12题（满分15分）" in m1
    assert "pt1" not in m2  # Turn 2 skips full rubric
    assert "第12题（满分15分）" not in m2
    assert "pt1" in m3      # New session Turn 1 sends full rubric again!


def test_agy_session_rejects_turn_without_image_read(monkeypatch, tmp_path):
    img = tmp_path / "stu_unread.jpg"
    img.write_bytes(b"jpgdata")

    def fake_popen(cmd, **kwargs):
        return _FakeProc([
            [
                # No read_file tool event emitted!
                {"event": "result", "result": {"status": "SUCCESS", "response": '{"12":{"score":10}}'}},
            ]
        ])

    monkeypatch.setattr(judge.subprocess, "Popen", fake_popen)
    with judge.AgySession(model="hydrogen4", max_turns=5) as sess:
        with pytest.raises(RuntimeError, match="未调用读图工具"):
            sess.ask(f"查看 {img}", expected_images=[img])


def test_cmd_grade_dry_run_limits_to_one_writes_log_and_cleans_images(monkeypatch, tmp_path):
    imgs_dir = tmp_path / "images"
    imgs_dir.mkdir()
    over_log = tmp_path / "over.csv"

    monkeypatch.setattr(cli, "IMGS", imgs_dir)
    monkeypatch.setattr(cli, "OVER_LOG", over_log)
    monkeypatch.setattr(cli, "ROOT", tmp_path)
    monkeypatch.setattr(cli.api, "topic_default", lambda: "12,-1")
    monkeypatch.setattr(cli, "_questions", lambda t: ([{"number": 12, "max_score": 15, "prompt": "p", "standard_answer": "a", "scoring_points": [], "topic_key": "12,-1"}], {}))
    monkeypatch.setattr(cli.api, "progress", lambda t, s: {"done": 1, "total": 10, "rate": 10, "my_avg": 8.0, "school_avg": 8.0})
    monkeypatch.setattr(cli.api, "next_paper", lambda t: {
        "detail": {"userCode": "58600001", "topicImageIds": ["https://img/1.jpg"]},
        "item": {"id": '["item-1"]'},
    })

    def fake_download(url, dest: Path):
        dest.write_bytes(b"fakejpg")
        return dest

    monkeypatch.setattr(cli.api, "download", fake_download)
    monkeypatch.setattr(cli.judge, "open_session", lambda **kw: None)
    monkeypatch.setattr(cli.judge, "grade_image", lambda *a, **kw: {"12": {"score": 11}})

    args = SimpleNamespace(topic="", limit=0, model="hydrogen4", provider="antigravity", reasoning_effort=None, session_turns=15, submit=False)
    rc = cli.cmd_grade(args)
    assert rc == 0
    assert list(imgs_dir.glob("*")) == []  # Image cleaned up!
    rows = list(csv.DictReader(over_log.open(encoding="utf-8-sig")))
    assert len(rows) == 1
    assert rows[0]["student"] == "58600001"
    assert rows[0]["result"] == "preview"
    assert rows[0]["model"] == "gemini-4-hydrogen-low"


@pytest.mark.parametrize("provider,adapter,model", [
    ("agy", judge.AgySession, "gemini-4-hydrogen-low"),
    ("codex", judge.CodexSession, None),
    ("dsh", judge.DeepSeekSession, "deepseek-flash"),
])
@pytest.mark.parametrize("submit,response,expected", [
    (False, '{"12":{"score":11}}', []),
    (True, '{"12":{"score":11}}', [({"12,-1": 11}, "item-1")]),
    (True, '{"notice":"no grade"}', []),
])
def test_direct_providers_share_submit_flow(monkeypatch, tmp_path, provider, adapter, model, submit, response, expected):
    images_dir = tmp_path / "images"
    images_dir.mkdir()
    monkeypatch.setattr(cli, "IMGS", images_dir)
    monkeypatch.setattr(cli, "ROOT", tmp_path)
    monkeypatch.setattr(cli, "OVER_LOG", tmp_path / "scores.csv")
    monkeypatch.setattr(cli.time, "sleep", lambda _: None)
    monkeypatch.setattr(cli.api, "topic_default", lambda: "12,-1")
    question = {"number": 12, "max_score": 15, "prompt": "试题", "standard_answer": "答案", "topic_key": "12,-1"}
    monkeypatch.setattr(cli, "_questions", lambda topic: ([question], {}))
    monkeypatch.setattr(cli.api, "progress", lambda *args: {})
    monkeypatch.setattr(cli.api, "marking_message", lambda *args: "空队列")
    papers = iter([{"detail": {"userCode": "student", "topicImageIds": ["image"]}, "item": {"id": '"item-1"'}}])
    monkeypatch.setattr(cli.api, "next_paper", lambda topic: next(papers, {}))

    def fake_download(url, path):
        path.write_bytes(b"image")
        return path

    calls = []

    def score(session, prompt, images=None, schema=None, *, expected_images=None):
        assert session.model == model
        if provider != "codex":
            assert session.max_turns == 2
        assert "标准答案：答案" in prompt
        assert (images or expected_images)[0].read_bytes() == b"image"
        calls.append(session)
        return response

    monkeypatch.setattr(cli.api, "download", fake_download)
    monkeypatch.setattr(judge, "CONFIGURED_MODEL", None)
    monkeypatch.setattr(judge.shutil, "which", lambda command: command)
    monkeypatch.setattr(judge, "find_spec", lambda name: object())
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-only")
    monkeypatch.setattr(adapter, "ask", score)
    commits = []
    monkeypatch.setattr(cli.api, "commit", lambda scores, item_id: commits.append((scores, item_id)) or {"code": 200})

    flags = ["--submit"] if submit else []
    assert cli.main(["grade", "--provider", provider, "--limit", "1", "--session-turns", "1", *flags]) == 0
    assert calls and all(session is calls[0] for session in calls)
    assert commits == expected
    assert not list(images_dir.iterdir())


def test_cmd_grade_stops_on_repeated_stuck_student(monkeypatch, tmp_path):
    imgs_dir = tmp_path / "images"
    imgs_dir.mkdir()
    monkeypatch.setattr(cli, "IMGS", imgs_dir)
    monkeypatch.setattr(cli, "OVER_LOG", tmp_path / "over.csv")
    monkeypatch.setattr(cli, "ROOT", tmp_path)
    monkeypatch.setattr(cli.time, "sleep", lambda _: None)
    monkeypatch.setattr(cli.api, "topic_default", lambda: "12,-1")
    monkeypatch.setattr(cli, "_questions", lambda t: ([{"number": 12, "max_score": 15, "prompt": "p", "standard_answer": "a", "scoring_points": [], "topic_key": "12,-1"}], {}))
    monkeypatch.setattr(cli.api, "progress", lambda t, s: {"done": 0, "total": 10, "rate": 0, "my_avg": 0, "school_avg": 0})
    monkeypatch.setattr(cli.judge, "open_session", lambda **kw: None)

    calls = {"n": 0}
    def fake_next(t):
        calls["n"] += 1
        return {"detail": {"userCode": "58600002", "topicImageIds": []}, "item": {"id": '["item-2"]'}}

    monkeypatch.setattr(cli.api, "next_paper", fake_next)
    args = SimpleNamespace(topic="", limit=10, model="hydrogen4", provider="antigravity", reasoning_effort=None, session_turns=15, submit=True)
    rc = cli.cmd_grade(args)
    assert rc == 0
    assert calls["n"] == 6  # 1 initial seen + 5 consecutive_same stops cleanly!


def test_api_post_detects_session_timeout_header_and_empty_body(monkeypatch):
    monkeypatch.setattr(api, "cookie_header", lambda *args: "JSESSIONID=x")
    monkeypatch.setattr(api, "_request_raw", lambda *a, **kw: (200, {"sessionstatus": "timeout"}, b""))
    with pytest.raises(api.AuthExpired, match="sessionstatus=timeout"):
        api.post("/marking/test", {})

    monkeypatch.setattr(api, "_request_raw", lambda *a, **kw: (200, {}, b"   "))
    with pytest.raises(api.AuthExpired, match="空响应"):
        api.post("/marking/test", {})
