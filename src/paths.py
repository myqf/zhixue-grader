"""统一路径管理。所有数据/日志/图片都落在项目目录下，便于整体拷走。"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
LOGS = ROOT / "logs"
IMGS = ROOT / "images"

for _p in (DATA, LOGS, IMGS):
    _p.mkdir(parents=True, exist_ok=True)

STATE = DATA / "state.json"
EXAM = DATA / "exam.json"
CONFIG = DATA / "config.json"
LAST_URL = DATA / "last_url.txt"

SUBMIT_LOG = LOGS / "submit_log.csv"
OVER_LOG = LOGS / "over_submit_log.csv"
REVIEW_LOG = LOGS / "review_log.csv"
BATCH_LOG = LOGS / "batch_log.csv"
