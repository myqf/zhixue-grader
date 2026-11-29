"""Reuse the local Codex App Server across independent grading turns."""

from __future__ import annotations

import json
import queue
import subprocess
import threading
import time
from pathlib import Path


class CodexSession:
    def __init__(self, model: str | None, effort: str):
        self.model = model
        self.effort = effort
        self._process = None
        self._messages = None
        self._request_id = 0

    @staticmethod
    def _read_stdout(stream, messages):
        try:
            for line in stream:
                messages.put(line)
        finally:
            messages.put(None)

    def _send(self, message):
        self._process.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
        self._process.stdin.flush()

    def _read(self, deadline):
        try:
            line = self._messages.get(timeout=max(0, deadline - time.monotonic()))
        except queue.Empty as exc:
            raise RuntimeError("Codex App Server 等待超时") from exc
        if line is None:
            raise RuntimeError("Codex App Server 已退出")
        return json.loads(line)

    def _request(self, method, params, deadline, on_event=None):
        self._request_id += 1
        request_id = self._request_id
        self._send({"id": request_id, "method": method, "params": params})
        while True:
            message = self._read(deadline)
            if message.get("id") == request_id and "method" not in message:
                if "error" in message:
                    raise RuntimeError(f"Codex {method}：{message['error'].get('message', message['error'])}")
                return message["result"]
            if on_event is not None:
                on_event(message)

    def _start(self):
        if self._process is not None:
            return
        self._messages = queue.Queue()
        self._process = subprocess.Popen(
            ["codex", "app-server", "--listen", "stdio://"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            encoding="utf-8", errors="replace",
        )
        threading.Thread(target=self._read_stdout, args=(self._process.stdout, self._messages), daemon=True).start()
        self._request("initialize", {"clientInfo": {"name": "zhixue-grader", "version": "1"}}, time.monotonic() + 30)
        self._send({"method": "initialized", "params": {}})

    def ask(self, prompt: str, images: list[Path], schema: dict) -> str:
        try:
            self._start()
            deadline = time.monotonic() + 600
            thread = self._request("thread/start", {
                "model": self.model, "ephemeral": True, "sandbox": "read-only", "approvalPolicy": "never",
                "baseInstructions": "你负责根据给定评分细则批改图片中的一份答卷。直接查看图片内容，给出结构化分数。",
                "config": {"project_doc_max_bytes": 0},
            }, deadline)["thread"]["id"]
            messages = []
            finished = {}

            def record(message):
                params = message.get("params", {})
                if params.get("threadId") != thread:
                    return
                if message.get("method") == "item/completed" and params["item"].get("type") == "agentMessage":
                    messages.append(params["item"]["text"])
                if message.get("method") == "turn/completed":
                    finished.update(params["turn"])

            self._request("turn/start", {
                "threadId": thread, "effort": self.effort,
                "input": [{"type": "text", "text": prompt}, *({"type": "localImage", "path": str(p.resolve())} for p in images)],
                "outputSchema": schema,
            }, deadline, record)
            while not finished:
                record(self._read(deadline))
            self._request("thread/unsubscribe", {"threadId": thread}, time.monotonic() + 10)
            if finished["status"] != "completed" or not messages:
                raise RuntimeError(f"Codex 未完成判分：{finished.get('error') or finished['status']}")
            return messages[-1]
        except BaseException:
            self.close()
            raise

    def close(self):
        process, self._process = self._process, None
        if process is None:
            return
        try:
            process.stdin.close()
        except BrokenPipeError:
            pass
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=3)
        process.stdout.close()
