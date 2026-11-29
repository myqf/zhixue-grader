"""Send a grading prompt and image attachments over DeepSeek Harness SDK stdio."""

from __future__ import annotations

import base64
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


def call_deepseek(
    model: str, prompt: str, images: list[Path], reasoning_effort: str | None,
) -> str:
    from deepseek_harness import DeepSeekHarness

    content = [{"type": "text", "text": prompt}, *(_image_block(image) for image in images)]
    with TemporaryDirectory(prefix="zhixue-dsh-") as work_dir:
        workspace = Path(work_dir) / "workspace"
        workspace.mkdir()
        with DeepSeekHarness(
            profile="sdk-minimal",
            dsh_home=str(Path(work_dir) / "home"),
            cwd=str(workspace),
            provider="deepseek-official",
            model=model,
            reasoning_effort=reasoning_effort,
            request_timeout_seconds=180,
        ) as harness:
            result = harness.run(content)
    if result.finish_reason != "completed" or not result.final_response.strip():
        raise RuntimeError(f"DeepSeek Harness 未完成判分（{result.finish_reason}）。")
    return result.final_response
