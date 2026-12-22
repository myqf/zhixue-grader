"""命令行入口：zx.py <子命令>。"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from . import api, judge, platforms, profiles
from .paths import (
    BATCH_LOG,
    CONFIG,
    EXAM,
    IMGS,
    LAST_URL,
    OVER_LOG,
    REVIEW_LOG,
    ROOT,
    STATE,
    SUBMIT_LOG,
)


# ---------------------------------------------------------------- 工具


def _append_log(path: Path, rows: list[dict], fields: list[str]) -> None:
    if not rows:
        return
    exists = path.exists() and path.stat().st_size > 0
    write_fields = fields
    if exists:
        try:
            with path.open("r", newline="", encoding="utf-8-sig") as rf:
                header = next(csv.reader(rf), None)
                if header:
                    write_fields = header
        except Exception:  # noqa: BLE001
            pass
    with path.open("a", newline="", encoding=("utf-8" if exists else "utf-8-sig")) as fh:
        w = csv.DictWriter(fh, fieldnames=write_fields, extrasaction="ignore")
        if not exists:
            w.writeheader()
        w.writerows(rows)


def _questions(topic: str) -> tuple[list[dict], dict]:
    data = api.set_topic(topic)
    qs = api.official_questions(data)
    if not qs:
        raise SystemExit("该大题没有返回题目信息，检查 --topic 是否正确")
    if EXAM.exists():
        try:
            exam_data = json.loads(EXAM.read_text(encoding="utf-8"))
            exam_q_map = {q["number"]: q for q in exam_data.get("questions", [])}
            for q in qs:
                num = q["number"]
                if num in exam_q_map:
                    eq = exam_q_map[num]
                    if eq.get("scoring_points"):
                        q["scoring_points"] = eq["scoring_points"]
                    if eq.get("prompt"):
                        q["prompt"] = eq["prompt"]
                    if eq.get("standard_answer") and not q.get("standard_answer"):
                        q["standard_answer"] = eq["standard_answer"]
        except Exception as exc:  # noqa: BLE001
            print("合并 exam.json 失败:", exc)
    print("题目:", [(q["number"], q["max_score"], q["standard_answer"][:40]) for q in qs], flush=True)
    return qs, data


def _score_map(res: dict, qs: list[dict]) -> dict[str, int]:
    out = {}
    for q in qs:
        v = (res.get(str(q["number"])) or {}).get("score")
        out[q["topic_key"]] = judge.clamp(v, q["max_score"])
    return out


def _cleanup_images(*paths: Path) -> None:
    for p in paths:
        try:
            p.unlink(missing_ok=True)
        except Exception:  # noqa: BLE001
            pass


def _grade_one(args, img: Path, qs: list[dict], session=None) -> dict:
    eff = getattr(args, "reasoning_effort", None)
    if session is not None:
        return judge.grade_image(args.model, img, qs, args.provider, eff, session=session)
    return judge.grade_image(args.model, img, qs, args.provider, eff)


# ---------------------------------------------------------------- login


def cmd_login(args) -> int:
    from playwright.sync_api import sync_playwright

    url = args.url or (LAST_URL.read_text(encoding="utf-8").strip() if LAST_URL.exists() else "")
    if not url and not args.headless:
        url = input("请粘贴阅卷页 URL：").strip()

    platforms.require_url('zhixue', url)
    paper_match = re.search(r"markingPaperId=([a-f0-9-]+)", unquote(unquote(url)))
    requested_paper = paper_match.group(1) if paper_match else ""
    if args.headless and not requested_paper:
        print("后台刷新需要具体试卷的个人阅卷地址，请通过 --url 指定。")
        return 1

    hosts = ("www.zhixue.com", *(urlsplit(origin).hostname for origin in api.MARKING_HOSTS))
    mappings = []
    for host in hosts:
        if host and (ip := api.resolve_direct_ip(host)[0]):
            mappings.append(f"MAP {host} {ip}")
    launch_args = ["--no-proxy-server"]
    if mappings:
        launch_args.append(f"--host-resolver-rules={','.join(mappings)}")

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=args.headless, args=launch_args)
        ctx = browser.new_context(
            viewport={"width": 1600, "height": 1000},
            **({"storage_state": str(STATE)} if STATE.exists() else {}),
        )
        target = None

        def capture_marking(response):
            nonlocal target
            parts = urlsplit(response.url)
            origin = f"{parts.scheme}://{parts.netloc}"
            if (origin not in api.MARKING_HOSTS or not response.ok
                    or parts.path.rstrip("/") != "/marking/marking/personal/scanrecorddetail"):
                return
            form = parse_qs(response.request.post_data or "")
            paper = (form.get("markingPaperId") or [""])[0]
            if not paper or (requested_paper and paper != requested_paper):
                return
            try:
                payload = response.json()
            except (ValueError, RuntimeError):
                return
            if not isinstance(payload, dict) or payload.get("code") != 200:
                return
            data = payload.get("data") or {}
            topics = [
                {"label": str(item.get("dispTopic") or item["topicNumStr"]), "topic": item["topicNumStr"]}
                for item in (data.get("teacherTopic") or [])
                if item.get("topicNumStr")
            ]
            if topics:
                source_page = response.request.frame.page
                target = (paper, origin, topics, source_page.url)

        ctx.on("response", capture_marking)
        page = ctx.new_page()
        for goto_attempt in range(2):
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=120000)
                break
            except Exception:
                if goto_attempt == 1:
                    raise
                page.wait_for_timeout(1500)
        message = "正在后台刷新智学网阅卷会话" if args.headless else "浏览器已打开，请登录智学网并进入阅卷页"
        print(message, flush=True)

        deadline = time.monotonic() + args.wait
        while time.monotonic() < deadline:
            if target:
                paper, origin, topics, source_url = target
                cookies = ctx.cookies([origin + "/marking/marking/"])
                if any(c["name"] == "JSESSIONID" and c["path"] == "/marking" for c in cookies):
                    break
            page.wait_for_timeout(500)
        else:
            print("未能确认智学网阅卷会话，请检查阅卷地址或打开登录窗口完成登录。")
            return 1

        saved_url = source_url if source_url and paper in unquote(unquote(source_url)) else url
        ctx.storage_state(path=str(STATE))
        CONFIG.write_text(
            json.dumps({"markingPaperId": paper, "marking_origin": origin, "default_topic": topics[0]["topic"],
                        "topics": topics, "url": saved_url}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        LAST_URL.write_text(saved_url, encoding="utf-8")
        print(f"已保存阅卷会话。服务：{urlsplit(origin).hostname}，可批题目：{', '.join(t['topic'] for t in topics)}")
        ctx.close()
    return 0


# ---------------------------------------------------------------- status


def cmd_platforms(args) -> int:
    for key, platform in platforms.PLATFORMS.items():
        mode = "在线智学网既有适配 + 离线判分" if platform.online_grading else "登录会话管理 + 离线判分（在线适配待验证）"
        print(f"{key}: {platform.title} | {mode}")
    return 0


def cmd_accounts(args) -> int:
    results = []
    for key, platform in platforms.PLATFORMS.items():
        root = profiles.paths.DATA / "profiles" / key
        names = [x.name for x in root.iterdir() if x.is_dir()] if root.exists() else []
        if key == "zhixue" and profiles.paths.STATE.exists():
            names.append("default")
        for name in sorted(set(names)):
            try:
                p = profiles.profile_paths(key, name)
            except ValueError:
                continue
            state = "已保存会话（未实时验证）" if p["STATE"].exists() else "未登录"
            print(f"{key}/{name}: {state}", flush=True)
            if args.check:
                check_args = argparse.Namespace(platform=key, account=name, wait=args.wait)
                try:
                    with profiles.profile_scope(key, name, __import__(__name__, fromlist=[""]), api):
                        results.append(cmd_check_login(check_args))
                except ValueError:
                    print("无法确认：账号任务正在运行或配置无效")
                    results.append(3)
    return 3 if 3 in results else 2 if 2 in results else 0


def cmd_check_login(args) -> int:
    if not STATE.exists() or not CONFIG.exists():
        print("未配置登录态，请先运行 login")
        return 2
    if args.platform == "zhixue":
        try:
            topic = api.topic_default()
            result = api.progress(topic, topic.split(",")[0])
            if result.get("done") is not None and result.get("total") is not None:
                print("登录有效：授权试卷进度接口返回有效数据")
                return 0
            print("无法确认登录状态：当前试卷无有效进度数据")
            return 3
        except api.AuthExpired:
            print("登录失效或无阅卷权限，请重新登录")
            return 2
        except Exception:
            print("无法确认登录状态：网络或平台响应异常")
            return 3
    result = platforms.browse_session(args.platform, STATE, CONFIG, wait=args.wait)
    print({"verified": "登录有效（已核对配置的受保护页面元素）",
           "login_required": "需要重新登录", "not_configured": "未配置登录态",
           "unknown": "无法确认登录状态，请检查网络与页面标记"}[result])
    return 0 if result == "verified" else 2 if result in ("login_required", "not_configured") else 3


def cmd_login_dispatch(args) -> int:
    if args.platform == "zhixue":
        return cmd_login(args)
    if args.headless:
        return cmd_check_login(args)
    result = platforms.browse_session(args.platform, STATE, CONFIG, url=args.url,
                                      selector=args.success_selector, wait=args.wait,
                                      interactive=True)
    print("已验证并保存独立会话" if result == "verified" else "未确认登录成功，未保存新会话")
    return 0 if result == "verified" else 2


def cmd_status(args) -> int:
    topic = args.topic or api.topic_default()
    cfg = api.config()
    print(f"试卷: {cfg.get('markingPaperId', '(未知)')}")
    print(f"大题: {topic}")
    pg = api.progress(topic, topic.split(",")[0])
    print(f"全校进度: {pg['done']}/{pg['total']} ({pg['rate']}%)")
    print(f"均分: 你 {pg['my_avg']}  全校 {pg['school_avg']}")
    try:
        topics = api.set_topic(topic).get("teacherTopic") or []
    except api.AuthExpired:
        raise
    except Exception:  # noqa: BLE001
        topics = []
    if topics:
        print("\n个人阅卷队列概览:")
        for item in topics:
            print(
                f"  第{item.get('dispTopic') or item.get('topicNumStr')}题"
                f" ({item.get('topicNumStr')}): 已批={item.get('teacherMarked', 0)}"
                f"  个人待批={item.get('teacherTodo', 0)}  全校已批={item.get('topicMarked', 0)}"
            )
    # 阅卷服务可能返回通用完成提示。当前题的实际个人待批数量优先。
    current = next((item for item in topics if item.get("topicNumStr") == topic), None)
    if not current or int(current.get("teacherTodo") or 0) <= 0:
        msg = api.marking_message(topic)
        if msg:
            print("队列:", msg)
    return 0


# ---------------------------------------------------------------- grade（初评队列）


def cmd_grade(args) -> int:
    topic = args.topic or api.topic_default()
    q_res = _questions(topic)
    if isinstance(q_res, tuple):
        qs, _topic_data = q_res
    else:
        qs = q_res

    try:
        pg = api.progress(topic, topic.split(",")[0])
        print(
            f"当前进度: {pg['done']}/{pg['total']} ({pg['rate']}%)  "
            f"均分: 你 {pg['my_avg']}  全校 {pg['school_avg']}",
            flush=True,
        )
    except Exception:  # noqa: BLE001
        pass

    max_rows = args.limit or 10**9
    if not args.submit:
        if not args.limit:
            max_rows = 1
            print("提示：当前为干跑模式（未加 --submit），队列不会前进，默认试跑 1 份。", flush=True)
    else:
        print("!" * 60, flush=True)
        print("!! 已开启 --submit：会真实写入智学网成绩", flush=True)
        print("!" * 60, flush=True)

    # 启动前清理历史残留图片，确保隐私目录干净
    _cleanup_images(*IMGS.glob("*.*"))

    log_fields = ["student", "scores", "item_id", "image", "model", "result"]
    session_turns = getattr(args, "session_turns", judge.DEFAULT_SESSION_TURNS)
    eff = getattr(args, "reasoning_effort", None)
    model_label = judge.model_label(args.provider, args.model, eff)

    rows: list[dict] = []
    seen: set[str] = set()
    attempts = 0
    max_attempts = (max_rows * 4) if args.limit else 10**9
    consecutive_same = 0
    last_seen_user: str | None = None
    t_start = time.time()

    sess_ctx = judge.open_session(
        model=args.model,
        provider=args.provider,
        reasoning_effort=eff,
        max_turns=session_turns,
        cwd=ROOT,
    )

    try:
        while len(rows) < max_rows and attempts < max_attempts:
            attempts += 1
            t_fetch = time.perf_counter()
            nxt = api.next_paper(topic)
            det = nxt.get("detail") or {}
            user = det.get("userCode")
            if not user:
                print("队列里没有更多卷子了:", api.marking_message(topic), flush=True)
                break

            if user in seen:
                consecutive_same = consecutive_same + 1 if user == last_seen_user else 1
                last_seen_user = user
                if consecutive_same >= 5:
                    print(f"  {user} 连续 {consecutive_same} 次停留在队首，停止空转以防重复请求", flush=True)
                    break
                print(f"  ({user} 重复出现，等待后跳过 {consecutive_same}/5)", flush=True)
                time.sleep(min(2.0, 0.5 * consecutive_same))
                continue

            consecutive_same = 0
            last_seen_user = user
            seen.add(user)

            if nxt.get("markingScores"):
                print(f"  {user} 已有分数，跳过（不是未批卷）", flush=True)
                continue

            imgs = det.get("topicImageIds") or []
            if not imgs:
                print(f"  {user} 无图，跳过", flush=True)
                continue

            img_path = IMGS / f"{user}.jpg"
            img = None
            for dl_attempt in range(3):
                try:
                    img = api.download(imgs[0], img_path)
                    break
                except api.AuthExpired:
                    raise
                except Exception as exc:  # noqa: BLE001
                    print(f"  {user} 下载答卷失败 ({dl_attempt+1}/3): {exc}", flush=True)
                    time.sleep(1.5)
            if not img or not img.exists():
                print(f"  {user} 图片下载失败，稍后重试", flush=True)
                seen.discard(user)
                continue

            t_judge = time.perf_counter()
            try:
                res = None
                for attempt in range(3):
                    try:
                        res = _grade_one(args, img, qs, session=sess_ctx)
                        if res:
                            break
                    except Exception as exc:  # noqa: BLE001
                        print(f"  {user} 判分重试 ({attempt+1}/3): {exc}", flush=True)
                        time.sleep(1.5)

                if not res:
                    print(f"  {user} 连续判分失败，跳过本次循环稍后重试", flush=True)
                    seen.discard(user)
                    time.sleep(2)
                    continue

                t_scored = time.perf_counter()
                scores = _score_map(res, qs)
                iid = api.item_id_of(nxt.get("item") or {})
                row = {
                    "student": user,
                    "scores": json.dumps(scores, ensure_ascii=False),
                    "item_id": iid,
                    "image": str(img),
                    "model": model_label,
                    "result": "preview",
                }
                if args.submit:
                    commit_ok = False
                    r: dict = {}
                    for cm_attempt in range(2):
                        r = api.commit(scores, iid)
                        commit_ok = str(r.get("result", "")).lower() == "success" or r.get("code") == 200
                        if commit_ok:
                            break
                        time.sleep(0.8)
                    row["result"] = "success" if commit_ok else f"failed: {json.dumps(r, ensure_ascii=False)[:100]}"
                t_committed = time.perf_counter()

                rows.append(row)
                _append_log(OVER_LOG, [row], log_fields)

                avg_dt = (time.time() - t_start) / len(rows)
                print(
                    f"[{len(rows)}] {user}  {scores}  (取卷及下载 {t_judge - t_fetch:.1f}s，"
                    f"判分 {t_scored - t_judge:.1f}s，提交 {t_committed - t_scored:.1f}s，均 {avg_dt:.1f}s/份)"
                    f" -> {row['result']}",
                    flush=True,
                )

                if args.submit and row["result"] != "success":
                    print(f"提交返回异常，中止批量提交: {row['result']}", flush=True)
                    break
            finally:
                _cleanup_images(img_path, img)
    finally:
        if sess_ctx is not None:
            sess_ctx.close()
        _cleanup_images(*IMGS.glob("*.*"))

    if rows:
        print(f"\n日志已实时写入: {OVER_LOG.relative_to(ROOT)}", flush=True)
    ok_cnt = sum(1 for r in rows if r["result"] == "success")
    print(f"处理 {len(rows)} 份，提交 {ok_cnt}，总耗时 {time.time()-t_start:.1f}s", flush=True)
    if args.submit and ok_cnt > 0:
        try:
            pg_end = api.progress(topic, topic.split(",")[0])
            print(
                f"最新进度: {pg_end['done']}/{pg_end['total']} ({pg_end['rate']}%)  "
                f"均分: 你 {pg_end['my_avg']}  全校 {pg_end['school_avg']}",
                flush=True,
            )
        except Exception:  # noqa: BLE001
            pass
    return 0


# ---------------------------------------------------------------- review（回评池串行）


def _collect(topic: str, want: int, qnum: set[int], seen: set[str] | None = None) -> list[dict]:
    papers: list[dict] = []
    seen = seen if seen is not None else set()
    stale = 0
    calls = 0
    while len(papers) < want and calls < want * 8:
        calls += 1
        ti = api.back(topic)
        det = ti.get("detail") or {}
        u = det.get("userCode")
        if not u:
            break
        if u in seen:
            stale += 1
            if stale > want * 3:
                break
            continue
        stale = 0
        seen.add(u)
        old = api.existing_score(ti, qnum)
        imgs = det.get("topicImageIds") or []
        if not imgs:
            continue
        papers.append(
            {
                "student": u,
                "old": old,
                "url": imgs[0],
                "item_id": api.item_id_of(ti.get("item") or {}),
            }
        )
    return papers


def cmd_review(args) -> int:
    topic = args.topic or api.topic_default()
    q_res = _questions(topic)
    qs = q_res[0] if isinstance(q_res, tuple) else q_res
    qnum = {q["number"] for q in qs}

    eff = getattr(args, "reasoning_effort", None)
    session_turns = getattr(args, "session_turns", judge.DEFAULT_SESSION_TURNS)
    model_label = judge.model_label(args.provider, args.model, eff)
    sess_ctx = judge.open_session(
        model=args.model,
        provider=args.provider,
        reasoning_effort=eff,
        max_turns=session_turns,
        cwd=ROOT,
    )

    def work(p: dict, session=None) -> tuple[dict, Path]:
        img_target = IMGS / f"review_{p['student']}.jpg"
        img = api.download(p["url"], img_target)
        res = _grade_one(args, img, qs, session=session)
        row = {
            "student": p["student"],
            "old_score": p["old"],
            "scores": json.dumps(_score_map(res, qs), ensure_ascii=False),
            "item_id": p["item_id"],
            "image": str(img),
            "model": model_label,
            "result": "preview",
        }
        return row, img

    t0 = time.time()
    t1 = time.time()
    rows: list[dict] = []
    seen: set[str] = set()
    log_fields = ["student", "old_score", "scores", "item_id", "image", "model", "result"]
    try:
        for _ in range(args.count):
            papers = _collect(topic, 1, qnum, seen)
            if not papers:
                break
            p = papers[0]
            img_path = IMGS / f"review_{p['student']}.jpg"
            try:
                row, img_path = work(p, session=sess_ctx)
            except Exception as exc:  # noqa: BLE001
                _cleanup_images(img_path)
                print("  失败:", exc, flush=True)
                if args.commit:
                    break
                continue
            finally:
                _cleanup_images(img_path)

            if args.commit:
                sc = json.loads(row["scores"])
                res = api.commit({k: int(v) for k, v in sc.items()}, row["item_id"])
                ok = str(res.get("result", "")).lower() == "success" or res.get("code") == 200
                row["result"] = "success" if ok else f"failed: {json.dumps(res, ensure_ascii=False)[:100]}"
            rows.append(row)
            _append_log(REVIEW_LOG, [row], log_fields)
            if args.commit and row["result"] != "success":
                break
    finally:
        if sess_ctx is not None:
            sess_ctx.close()

    dt = time.time() - t1
    print(f"抓取 {len(rows)} 份，耗时 {time.time()-t0:.1f}s")
    if not rows:
        print("回评池里没有可取的卷子")
        return 1
    print(f"串行判分 {len(rows)} 份，耗时 {dt:.1f}s（平均 {dt/max(1,len(rows)):.1f}s/份）")

    rows.sort(key=lambda r: r["student"])
    for r in rows:
        print(f"  {r['student']}  原分={r['old_score']}  新分={r['scores']}  {r['result']}")

    if rows:
        print(f"\n日志: {REVIEW_LOG.relative_to(ROOT)}")
    return 0


# ---------------------------------------------------------------- batch（离线）


IMG_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}


def cmd_batch(args) -> int:
    if not EXAM.exists():
        raise SystemExit(f"缺少 {EXAM}（离线判分需要题目与标准答案）")
    qs = json.loads(EXAM.read_text(encoding="utf-8"))["questions"]
    for q in qs:
        q.setdefault("topic_key", f"{q['number']},-1")

    images: list[Path] = []
    if args.dir:
        images += sorted(p for p in Path(args.dir).iterdir() if p.suffix.lower() in IMG_EXTS)
    for f in args.files or []:
        images.append(Path(f))
    limit = getattr(args, "limit", 0) or int(os.environ.get("ZHIXUE_BATCH_LIMIT", "0"))
    if limit > 0:
        images = images[:limit]
    if not images:
        raise SystemExit("没有找到图片")

    eff = getattr(args, "reasoning_effort", None)
    session_turns = getattr(args, "session_turns", judge.DEFAULT_SESSION_TURNS)
    print(f"共 {len(images)} 份，模型 {judge.model_label(args.provider, args.model, eff)}，{args.workers} 路并发", flush=True)

    tls = threading.local()
    sessions: list[judge.GradingSession] = []
    sessions_lock = threading.Lock()

    def _worker_session():
        sess = getattr(tls, "session", None)
        if sess is None:
            sess = judge.open_session(
                model=args.model,
                provider=args.provider,
                reasoning_effort=eff,
                max_turns=session_turns,
                cwd=ROOT,
            )
            tls.session = sess
            with sessions_lock:
                sessions.append(sess)
        return sess

    def work(img: Path) -> tuple[Path, dict | None, str | None]:
        try:
            sess = _worker_session()
            return img, _grade_one(args, img, qs, session=sess), None
        except Exception as exc:  # noqa: BLE001
            return img, None, str(exc)

    rows = []
    t0 = time.time()
    try:
        with ThreadPoolExecutor(max_workers=args.workers) as ex:
            for img, res, error in ex.map(work, images):
                print(f"\n=== {img.name} ===", flush=True)
                if error:
                    print("  失败:", error, flush=True)
                    rows.append({"paper": img.name, "student": "", "status": f"failed: {error}"})
                    continue
                for q in qs:
                    v = judge.clamp((res.get(str(q["number"])) or {}).get("score"), q["max_score"])
                    reason = (res.get(str(q["number"])) or {}).get("reason", "")
                    rows.append({
                        "paper": img.name,
                        "student": "",
                        "question": q["number"],
                        "ai_score": v,
                        "max_score": q["max_score"],
                        "reason": reason,
                        "image": str(img),
                        "status": "ok",
                    })
                    print(f"  第{q['number']}题 {v}/{q['max_score']}  {reason[:50]}", flush=True)
    finally:
        for s in sessions:
            s.close()

    _append_log(
        BATCH_LOG,
        rows,
        ["paper", "student", "question", "ai_score", "max_score", "reason", "image", "status"],
    )
    print(f"\n日志: {BATCH_LOG.relative_to(ROOT)}（总耗时 {time.time()-t0:.1f}s）")
    return 0


# ---------------------------------------------------------------- revert


def cmd_revert(args) -> int:
    if not SUBMIT_LOG.exists():
        raise SystemExit("没有 logs/submit_log.csv，无从回滚")
    rows = list(csv.DictReader(SUBMIT_LOG.open(encoding="utf-8-sig")))
    for r in rows:
        print(f"  {r['student']}: 当前={r['new_score']} -> 回滚成 {r['old_score']}")
    if not args.confirm:
        print("\n加 --confirm 才会真的提交")
        return 0
    for i, r in enumerate(rows, 1):
        if r.get("old_score") in (None, "", "None"):
            print(f"[{i}] {r['student']} 没有原始分数，跳过")
            continue
        key = r["new_score"].split("=")[0]
        res = api.commit({key: int(float(r["old_score"]))}, r["item_id"])
        ok = str(res.get("result", "")).lower() == "success" or res.get("code") == 200
        print(f"[{i}/{len(rows)}] {r['student']} : {'成功' if ok else res}")
    return 0


# ---------------------------------------------------------------- main


def _add_model_args(subparser: argparse.ArgumentParser) -> None:
    subparser.add_argument("--model", default=judge.CONFIGURED_MODEL, help="视觉模型名（默认取决于所选通道）")
    subparser.add_argument("--provider", choices=judge.PROVIDER_CHOICES, default=judge.DEFAULT_PROVIDER)
    subparser.add_argument("--reasoning-effort", choices=["low", "medium", "high", "xhigh", "max"], default=None)
    subparser.add_argument("--session-turns", type=int, default=judge.DEFAULT_SESSION_TURNS, help="AGY / DeepSeek 每个进程的判分轮次上限（最小为 2）")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="zx", description="多平台阅卷会话与智学网智能改卷（默认干跑）"
    )
    p.add_argument("--platform", choices=list(platforms.PLATFORMS), default="zhixue")
    p.add_argument("--account", type=profiles.account_name, default="default", help="独立账号别名，默认兼容已有智学网配置")
    sub = p.add_subparsers(dest="cmd", required=True)

    lp = sub.add_parser("login", help="人工登录并保存独立会话（智学网同时记住试卷/大题）")
    lp.add_argument("--url", default="", help="阅卷页 URL；不给则用上次的")
    lp.add_argument("--wait", type=int, default=600, help="等待登录的秒数")
    lp.add_argument("--headless", action="store_true", help="用已保存的登录态在后台刷新，不打开窗口")
    lp.add_argument("--success-selector", default="", help="其他平台登录后唯一可见的教师工作台元素（CSS）")
    lp.set_defaults(func=cmd_login_dispatch)
    cp = sub.add_parser("check-login", help="验证登录状态（不写成绩）")
    cp.add_argument("--wait", type=int, default=15)
    cp.set_defaults(func=cmd_check_login)
    ap = sub.add_parser("accounts", help="列出本地账号（不输出凭据）")
    ap.add_argument("--check", action="store_true", help="逐个实时检查本地账号，不提交分数")
    ap.add_argument("--wait", type=int, default=15, help="其他平台每个账号的页面检查等待时间")
    ap.set_defaults(func=cmd_accounts)
    sub.add_parser("platforms", help="列出支持的平台与能力").set_defaults(func=cmd_platforms)

    sp = sub.add_parser("status", help="看进度与剩余队列")
    sp.add_argument("--topic", default="")
    sp.set_defaults(func=cmd_status)

    gp = sub.add_parser("grade", help="批改队列里的未批卷（初评）")
    gp.add_argument("--topic", default="")
    gp.add_argument("--limit", type=int, default=0, help="0=不限")
    _add_model_args(gp)
    gp.add_argument("--submit", action="store_true", help="真实提交（危险）")
    gp.set_defaults(func=cmd_grade)

    rp = sub.add_parser("review", help="回评已批卷（在线接口串行）")
    rp.add_argument("--topic", default="")
    rp.add_argument("--count", type=int, default=8)
    _add_model_args(rp)
    rp.add_argument("--commit", action="store_true", help="真实提交（危险）")
    rp.set_defaults(func=cmd_review)

    bp = sub.add_parser("batch", help="离线判分（给一堆答卷图）")
    bp.add_argument("--dir", default="")
    bp.add_argument("--files", nargs="*")
    _add_model_args(bp)
    bp.add_argument("--workers", type=int, default=2, choices=range(1, 9))
    bp.add_argument("--limit", type=int, default=0, help="最多处理张数")
    bp.set_defaults(func=cmd_batch)

    vp = sub.add_parser("revert", help="把 submit_log 里的分数回滚")
    vp.add_argument("--confirm", action="store_true")
    vp.set_defaults(func=cmd_revert)

    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    try:
        if args.cmd in ("accounts", "platforms"):
            return args.func(args)
        if args.platform != "zhixue" and args.cmd in ("grade", "review", "revert", "status"):
            print("该平台尚未通过在线批改适配验证。请使用授权导出的脱敏图片运行 batch，或 check-login 检查会话。")
            return 3
        with profiles.profile_scope(args.platform, args.account, __import__(__name__, fromlist=[""]), api):
            return _run_command(args)
    except ValueError as exc:
        print(f"[配置错误] {exc}")
        return 1
    except api.AuthExpired as exc:
        print(f"\n[登录失效] {exc}")
        return 2
    except KeyboardInterrupt:
        print("\n已中断（已处理记录已实时落盘）")
        return 130


def _run_command(args) -> int:
    try:
        if hasattr(args, "model"):
            try:
                args.provider = judge.resolve_provider(args.provider, args.model)
            except (ValueError, RuntimeError) as exc:
                print(f"[模型通道] {exc}", flush=True)
                return 1
            label = judge.model_label(args.provider, args.model, args.reasoning_effort)
            print(f"模型 {label}，通道 {args.provider}", flush=True)
        return args.func(args)
    except api.AuthExpired as exc:
        print(f"\n[登录失效] {exc}")
        return 2
    except KeyboardInterrupt:
        print("\n已中断（已处理记录已实时落盘）")
        return 130
