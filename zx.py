"""智学网智能改卷 —— 统一入口。

用法见 AGENTS.md / README.md，或直接 `zx.cmd --help`。
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from src.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
