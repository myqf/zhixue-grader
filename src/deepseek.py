"""Send a grading prompt and image attachments over DeepSeek Harness SDK stdio."""

from __future__ import annotations

import base64
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory


def _image_block(path: Path) -> dict[str, str]:
    data = path.read_bytes()
    if data.startswith(b"\xff\xd8\xff"):
        mime_type = "image/jpeg"
    elif data.startswith(b"\x89PNG\r\n\x1a\n"):
        mime_type = "image/png"
    elif data.startswith((b"GIF87a", b"GIF89a")):
        mime_type = "image/gif"
    elif data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        mime_type = "image/webp"
    elif data.startswith(b"BM"):
        import pymupdf

        data = pymupdf.Pixmap(data).tobytes("png")
        mime_type = "image/png"
    else:
        raise RuntimeError(f"DeepSeek Harness 无法识别图片格式：{path.name}")
    return {"type": "image", "data": base64.b64encode(data).decode("ascii"), "mimeType": mime_type}


class DeepSeekSession:
    """Reuse the SDK runtime, while each paper gets a fresh Harness session."""

    def __init__(self, model: str, effort: str | None, max_turns: int):
        self.model = model
        self.effort = effort
        self.max_turns = max(2, max_turns)
        self._resources = ExitStack()
        self._harness = None
        self._turns = 0

    def _start(self):
        from deepseek_harness import DeepSeekHarness

        directory = Path(self._resources.enter_context(TemporaryDirectory(prefix="zhixue-dsh-")))
        workspace = directory / "workspace"
        workspace.mkdir()
        self._harness = self._resources.enter_context(DeepSeekHarness(
            profile="sdk-minimal",
            dsh_home=str(directory / "home"),
            cwd=str(workspace),
            provider="deepseek-official",
            model=self.model,
            reasoning_effort=self.effort,
            request_timeout_seconds=180,
        ))

    def ask(self, prompt: str, images: list[Path]) -> str:
        content = [{"type": "text", "text": prompt}, *(_image_block(image) for image in images)]
        try:
            if self._harness is None or self._turns >= self.max_turns:
                self.close()
                self._start()
            result = self._harness.run(content)
            if result.finish_reason != "completed" or not result.final_response.strip():
                raise RuntimeError(f"DeepSeek Harness 未完成判分（{result.finish_reason}）。")
            self._turns += 1
            return result.final_response
        except BaseException:
            self.close()
            raise

    def close(self):
        self._harness = None
        self._turns = 0
        self._resources.close()
