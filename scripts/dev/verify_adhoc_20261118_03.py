#!/usr/bin/env python3
"""ADHOC-20261118-03-E1 验证：解析报错人话化 + 真实进度 + 删除任务。

只允许在本地测试库上跑（库名必须含 test）：脚本会 DROP 再重建本项目的表。

用法：
    createdb video_note_test_p0 2>/dev/null || true
    export DATABASE_URL='postgresql+psycopg2://a1-6@localhost:5432/video_note_test_p0'
    export OPENAI_API_KEY=dummy DEEPSEEK_API_KEY=dummy RECHARGE_WHITELIST=''
    .venv/bin/python scripts/dev/verify_adhoc_20261118_03.py

覆盖：
1. 错误映射：ConnectionError / InvalidURL / ServiceError(BV) / 未知异常 →
   友好文案，且 message 不含技术词；原始异常进 stdout 日志。
2. 进度：_update_task(progress=0.42) → list_tasks 返回 0.42；NULL → 0；
   _run_task 事件里的 pct 落库（含越界夹紧、无 pct 事件不覆盖、completed=1.0）。
3. 删除：终态可删（记录/文件都消失、billing/events 保留）；running/waiting_confirm
   409；别人的 404；重复删 404；用户目录外的文件不删。
4. 旧库兼容：DROP COLUMN progress 后 db.init_db() 补回；旧行 NULL 进度按 0 返回。
5. py_compile service.py db.py main.py。
"""
import contextlib
import io
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

os.environ.setdefault("OPENAI_API_KEY", "dummy")
os.environ.setdefault("DEEPSEEK_API_KEY", "dummy")
os.environ["RECHARGE_WHITELIST"] = ""  # 避免本机 shell 遗留配置影响登录返回

if not os.getenv("DATABASE_URL"):
    raise SystemExit("请先 export DATABASE_URL=... 指向本地测试库")

import requests  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import text  # noqa: E402

import db  # noqa: E402
import main  # noqa: E402
import service  # noqa: E402

DB_NAME = db.engine.url.database or ""
if "test" not in DB_NAME.lower():
    raise SystemExit(f"拒绝执行：当前库 {DB_NAME!r} 不像测试库（库名需包含 test）")

FAILS = []
TOTAL = 0

client = TestClient(main.app)

# 用户看不懂/不该看到的内部技术词：友好文案里一个都不能出现
TECH_WORDS = (
    "HTTPSConnectionPool", "Invalid URL", "No scheme", "BV 号", "Max retries",
    "Network is unreachable", "Errno", "Traceback", "ConnectionError",
)


# ---------- 小工具 ----------
def check(name, cond, detail=""):
    """记录一条检查结果，失败不中断（便于一次看到所有问题）。"""
    global TOTAL
    TOTAL += 1
    status = "PASS" if cond else "FAIL"
    suffix = f"  ({detail})" if detail else ""
    print(f"[{status}] {name}{suffix}", flush=True)
    if not cond:
        FAILS.append(name)
    return bool(cond)


def section(title):
    print(f"\n=== {title} ===", flush=True)


def _reset_database():
    print(f"[准备] 测试库 host={db.engine.url.host} db={DB_NAME}，先 DROP 再 CREATE",
          flush=True)
    db.Base.metadata.drop_all(db.engine)
    db.init_db()
    print("[准备] 建表完成", flush=True)


def _make_user(tag):
    session = db.get_session()
    try:
        u = db.User(phone=f"139{uuid.uuid4().hex[:8]}", balance=100.0,
                    created_at=time.time(), is_guest=False, is_internal=False)
        session.add(u)
        session.commit()
        return u.id
    finally:
        session.close()


def _make_task(user_id, status="completed", result_file="", bvid=None, progress=0.0,
               title="验证任务", message="ok"):
    session = db.get_session()
    try:
        t = db.Task(user_id=user_id, title=title, status=status, message=message,
                    result_file=result_file, cost=0.0,
                    created_at=time.time(), updated_at=time.time(),
                    platform="bilibili", bvid=bvid or ("BV" + uuid.uuid4().hex[:10]),
                    page_key="1", prompt_hash=uuid.uuid4().hex,
                    preset_name="默认", progress=progress)
        session.add(t)
        session.commit()
        return t.id
    finally:
        session.close()


def _task_row(task_id):
    session = db.get_session()
    try:
        t = session.get(db.Task, task_id)
        if not t:
            return None
        return {"id": t.id, "status": t.status, "progress": t.progress,
                "result_file": t.result_file}
    finally:
        session.close()


def _task_exists(task_id):
    return _task_row(task_id) is not None


def _task_ids(user_id):
    return [d["id"] for d in service.list_tasks(user_id)]


def _bare_headers(token):
    return {"Authorization": f"Bearer {token}"}


def _column_exists(name):
    with db.engine.begin() as conn:
        return bool(conn.execute(text(
            "SELECT 1 FROM information_schema.columns "
            "WHERE table_name = 'tasks' AND column_name = :c"), {"c": name}).first())


def _count(sql, **params):
    with db.engine.begin() as conn:
        return conn.execute(text(sql), params).scalar()


def _expect_error(fn, *args, **kwargs):
    """调用 fn，返回 (ServiceError|None, 其他异常|None)。"""
    try:
        fn(*args, **kwargs)
        return None, None
    except service.ServiceError as e:
        return e, None
    except Exception as e:  # noqa: BLE001
        return None, e


# ---------- 1. 解析报错人话化 ----------
def test_parse_errors():
    section("1. 解析报错人话化（message 干净 + 日志留原文）")

    # 1.0 空输入保持老文案（不属于本轮改造范围，确认没被误改）
    e, other = _expect_error(service.parse_video, "   ")
    check("1.0 空输入：ServiceError「请先粘贴视频链接」",
          e is not None and e.message == "请先粘贴视频链接",
          f"message={getattr(e, 'message', other)!r}")

    cases = [
        ("网络异常 requests.ConnectionError",
         requests.exceptions.ConnectionError(
             "HTTPSConnectionPool(host='www.youtube.com', port=443): Max retries exceeded "
             "with url: /watch?v=x (Caused by NewConnectionError("
             "'<urllib3.connection.HTTPSConnection object>: Failed to establish a new "
             "connection: [Errno 51] Network is unreachable'))"),
         service.PARSE_ERR_NETWORK, "HTTPSConnectionPool"),
        ("链接格式异常 InvalidURL",
         requests.exceptions.InvalidURL("Invalid URL '乱输入': No scheme supplied. "
                                        "Perhaps you meant https://乱输入?"),
         service.PARSE_ERR_NO_LINK, "Invalid URL"),
        ("BV 解析失败 ServiceError",
         service.ServiceError("无法从链接解析出 BV 号: https://www.youtube.com/watch?v=abc"),
         service.PARSE_ERR_UNSUPPORTED, "BV 号"),
        ("未知异常 RuntimeError",
         RuntimeError("llm internal boom: KeyError('data')"),
         service.PARSE_ERR_UNKNOWN, "llm internal boom"),
        # 不带 requests 类型的纯网络关键字兜底（异常类型认不出时靠关键字）
        ("网络关键字兜底 Timeout text",
         OSError("read timed out / Network is unreachable"),
         service.PARSE_ERR_NETWORK, "Network is unreachable"),
    ]

    orig = service.vn.resolve_source
    try:
        for name, exc, want, marker in cases:
            def _raise(url, _exc=exc):
                raise _exc

            service.vn.resolve_source = _raise
            buf = io.StringIO()
            caught = None
            with contextlib.redirect_stdout(buf):
                try:
                    service.parse_video("https://example.com/video")
                except service.ServiceError as e:
                    caught = e
            log = buf.getvalue()
            if caught is None:
                check(f"1.x {name}：抛 ServiceError", False, "没有抛出 ServiceError")
                continue
            leaked = [w for w in TECH_WORDS if w in caught.message]
            check(f"1.x {name}：文案友好", caught.message == want, f"message={caught.message!r}")
            check(f"1.x {name}：message 不含技术词", not leaked, f"泄露={leaked}")
            check(f"1.x {name}：日志保留原文", marker in log and "[parse]" in log,
                  f"log={log.strip()[:160]!r}")
    finally:
        service.vn.resolve_source = orig

    # 1.6 真实请求路径（不发网络请求）：乱输入 → requests 自己抛 InvalidURL/MissingSchema
    buf = io.StringIO()
    caught = None
    with contextlib.redirect_stdout(buf):
        try:
            service.parse_video("这不是一个视频链接")
        except service.ServiceError as e:
            caught = e
    log = buf.getvalue()
    check("1.6 真实乱输入：文案=没找到视频链接",
          caught is not None and caught.message == service.PARSE_ERR_NO_LINK,
          f"message={getattr(caught, 'message', None)!r}")
    check("1.6 真实乱输入：日志有 requests 原文",
          ("Invalid URL" in log or "No scheme" in log), f"log={log.strip()[:160]!r}")

    # 1.7 技术细节不通过 __cause__ 之外的渠道暴露：异常字符串即 message
    service.vn.resolve_source = lambda url: (_ for _ in ()).throw(
        requests.exceptions.ConnectionError("HTTPSConnectionPool(host='x', port=443)"))
    try:
        e, _ = _expect_error(service.parse_video, "https://b23.tv/abc")
        check("1.7 str(ServiceError) 就是友好文案",
              e is not None and str(e) == service.PARSE_ERR_NETWORK, f"str={str(e)!r}")
    finally:
        service.vn.resolve_source = orig


# ---------- 2. 真实进度 ----------
def test_progress(user_a):
    section("2. 真实进度（tasks.progress 落库 + 接口返回）")

    # 2.1 新建任务的默认进度是 0（模型 default 生效，不是 NULL）
    default_tid = service._create_task(user_a, "默认进度任务", "任务已提交")
    row = _task_row(default_tid)
    check("2.1 新建任务默认 progress=0（非 NULL）",
          row is not None and row["progress"] is not None
          and float(row["progress"]) == 0.0, f"progress={row and row['progress']}")
    with db.engine.begin() as conn:
        conn.execute(text("DELETE FROM tasks WHERE id = :i"), {"i": default_tid})

    # 2.2 手工写 0.42，list_tasks 能读回来
    tid = _make_task(user_a, status="running", title="进度任务")
    service._update_task(tid, progress=0.42)
    row = _task_row(tid)
    items = {d["id"]: d for d in service.list_tasks(user_a)}
    check("2.2 _update_task(progress=0.42) 落库",
          row is not None and abs(float(row["progress"]) - 0.42) < 1e-9,
          f"db.progress={row and row['progress']}")
    check("2.2 list_tasks 返回 progress≈0.42",
          tid in items and abs(items[tid]["progress"] - 0.42) < 1e-9,
          f"api.progress={items.get(tid, {}).get('progress')}")
    check("2.2 list_tasks 字段未被破坏",
          tid in items and {"id", "title", "status", "message", "cost", "created_at",
                            "updated_at", "has_file", "progress"} <= set(items[tid]),
          f"keys={sorted(items.get(tid, {}))}")

    # 2.3 旧库 NULL：老库的列由 ALTER TABLE 补，允许 NULL（新库 create_all 是 NOT NULL）。
    # 这里先还原成老库形态再写 NULL，验证读接口按 0 返回、不 500。
    with db.engine.begin() as conn:
        conn.execute(text("ALTER TABLE tasks ALTER COLUMN progress DROP NOT NULL"))
        conn.execute(text("UPDATE tasks SET progress = NULL WHERE id = :i"), {"i": tid})
    row = _task_row(tid)
    items = {d["id"]: d for d in service.list_tasks(user_a)}
    check("2.3 NULL 进度不报错且按 0 返回",
          row is not None and row["progress"] is None
          and tid in items and items[tid]["progress"] == 0,
          f"db={row and row['progress']} api={items.get(tid, {}).get('progress')}")

    # 2.4 夹紧/容错
    check("2.4 夹紧 1.7→1.0", service._clamp_progress(1.7) == 1.0)
    check("2.4 夹紧 -0.3→0.0", service._clamp_progress(-0.3) == 0.0)
    check("2.4 '0.5'→0.5", service._clamp_progress("0.5") == 0.5)
    check("2.4 None→None（不覆盖）", service._clamp_progress(None) is None)
    check("2.4 非法值→None", service._clamp_progress("abc") is None)
    check("2.4 NaN→None", service._clamp_progress(float("nan")) is None)

    # 2.5 _run_task 事件流：running 事件写 pct；无 pct 事件不覆盖；cancelled 保留最后值
    tid = _make_task(user_a, status="running", title="取消任务")
    orig_run = service.vn.run

    def fake_run_cancel(url, user_dir, **kwargs):
        yield {"stage": "resolve", "message": "解析链接...", "pct": 0.03}
        yield {"stage": "subtitle", "message": "取字幕...", "pct": 0.25}
        yield {"stage": "download", "message": "这条没有 pct"}  # 不覆盖 0.25
        raise service.vn.CancelledError()

    service.vn.run = fake_run_cancel
    try:
        service._run_task(tid, user_a, "https://b23.tv/x", service._register_stop_event(tid),
                          [1], None, 0.0, "balance")
    finally:
        service.vn.run = orig_run
    row = _task_row(tid)
    check("2.5 _run_task: running 事件写 pct、无 pct 不覆盖、cancelled 保留最后值",
          row is not None and row["status"] == "cancelled"
          and abs(float(row["progress"]) - 0.25) < 1e-9,
          f"status={row and row['status']} progress={row and row['progress']}")

    # 2.6 越界 pct 夹紧后落库
    tid = _make_task(user_a, status="running", title="越界任务")

    def fake_run_clamp(url, user_dir, **kwargs):
        yield {"stage": "summarize", "message": "摘要", "pct": 1.7}
        raise service.vn.CancelledError()

    service.vn.run = fake_run_clamp
    try:
        service._run_task(tid, user_a, "https://b23.tv/x", service._register_stop_event(tid),
                          [1], None, 0.0, "balance")
    finally:
        service.vn.run = orig_run
    row = _task_row(tid)
    check("2.6 越界 pct(1.7) 夹到 1.0 落库",
          row is not None and abs(float(row["progress"]) - 1.0) < 1e-9,
          f"progress={row and row['progress']}")

    # 2.7 completed 事件：progress 固定 1.0
    tid = _make_task(user_a, status="running", title="完成任务")
    user_root = os.path.join(service.OUTDIR, str(user_a))
    os.makedirs(user_root, exist_ok=True)
    note_path = os.path.join(user_root, f"adhoc_completed_{uuid.uuid4().hex[:8]}.md")
    with open(note_path, "w", encoding="utf-8") as f:
        f.write("# note\n")

    def fake_run_done(url, user_dir, **kwargs):
        yield {"stage": "merge", "message": "汇总生成笔记...", "pct": 0.92}
        yield {"stage": "done", "message": "完成", "pct": 1.0, "done": True,
               "path": note_path, "usage": {"input_tokens": 1, "output_tokens": 2,
                                            "asr_seconds": 0.0}, "cost": 0.0}

    service.vn.run = fake_run_done
    try:
        service._run_task(tid, user_a, "https://b23.tv/x", service._register_stop_event(tid),
                          [1], None, 0.0, "balance")
    finally:
        service.vn.run = orig_run
    row = _task_row(tid)
    check("2.7 completed 终态 progress=1.0",
          row is not None and row["status"] == "completed"
          and abs(float(row["progress"]) - 1.0) < 1e-9,
          f"status={row and row['status']} progress={row and row['progress']}")
    # _uniquify_note_path 会改名，清掉产物
    for p in (note_path, row["result_file"] if row else ""):
        try:
            if p and os.path.isfile(p):
                os.remove(p)
        except OSError:
            pass

    # 2.8 接口层：/api/tasks 带 progress 数字
    token = service.create_session(user_a)
    r = client.get("/api/tasks", headers=_bare_headers(token))
    body = r.json() if r.status_code == 200 else {}
    has_num = any(isinstance(t.get("progress"), (int, float)) for t in body.get("tasks", []))
    check("2.8 GET /api/tasks 200 且任务带数字 progress",
          r.status_code == 200 and has_num, f"status={r.status_code}")


# ---------- 3. 删除任务 ----------
def test_delete(user_a, user_b):
    section("3. 删除任务（权限 / 状态 / 文件 / 对账数据）")

    user_root = os.path.join(service.OUTDIR, str(user_a))
    os.makedirs(user_root, exist_ok=True)

    # 3.1 completed 任务：记录 + 文件都删掉；billing / events 保留
    note_path = os.path.join(user_root, f"adhoc_del_{uuid.uuid4().hex[:8]}.md")
    with open(note_path, "w", encoding="utf-8") as f:
        f.write("# delete me\n")
    tid = _make_task(user_a, status="completed", result_file=note_path)
    session = db.get_session()
    try:
        session.add(db.Billing(user_id=user_a, amount=-1.0, type="consume",
                               task_id=tid, created_at=time.time()))
        session.add(db.Event(user_id=user_a, type="task_created",
                             created_at=time.time()))
        session.commit()
    finally:
        session.close()
    billing_before = _count("SELECT count(*) FROM billing WHERE task_id = :t", t=tid)
    events_before = _count("SELECT count(*) FROM events WHERE user_id = :u", u=user_a)

    res = service.delete_task(user_a, tid)
    billing_after = _count("SELECT count(*) FROM billing WHERE task_id = :t", t=tid)
    events_after = _count("SELECT count(*) FROM events WHERE user_id = :u", u=user_a)
    check("3.1 completed 可删，返回 {'ok': true}", res == {"ok": True}, f"res={res}")
    check("3.1 任务记录消失", not _task_exists(tid))
    check("3.1 list_tasks 不再包含该任务", tid not in _task_ids(user_a))
    check("3.1 result_file 已删除", not os.path.exists(note_path))
    check("3.1 billing 记录保留", billing_after == billing_before == 1,
          f"before={billing_before} after={billing_after}")
    check("3.1 events 记录保留", events_after == events_before, f"before={events_before} after={events_after}")

    # 3.2 cancelled / failed 也是终态，可删
    tid = _make_task(user_a, status="cancelled")
    res = service.delete_task(user_a, tid)
    check("3.2 cancelled 可删", res == {"ok": True} and not _task_exists(tid))
    tid = _make_task(user_a, status="failed")
    res = service.delete_task(user_a, tid)
    check("3.2 failed 可删", res == {"ok": True} and not _task_exists(tid))

    # 3.3 running / waiting_confirm：409，且任务还在
    tid = _make_task(user_a, status="running")
    e, other = _expect_error(service.delete_task, user_a, tid)
    check("3.3 running 删返回 409「任务还在进行中，先停止再删除」",
          e is not None and e.status_code == 409
          and e.message == "任务还在进行中，先停止再删除",
          f"err={getattr(e, 'status_code', other)} {getattr(e, 'message', '')!r}")
    check("3.3 running 任务未被删除", _task_exists(tid))
    tid2 = _make_task(user_a, status="waiting_confirm")
    e, _ = _expect_error(service.delete_task, user_a, tid2)
    check("3.3 waiting_confirm 删返回 409", e is not None and e.status_code == 409)
    check("3.3 waiting_confirm 任务未被删除", _task_exists(tid2))

    # 3.3b 服务重启遗留的 running（本进程没有它的 stop_event + 超过 STALE_SECONDS）：
    # 列表已显示「已中断」，应允许删除，否则这类僵尸任务永远清不掉
    stale_ts = time.time() - service.STALE_SECONDS - 30
    tid = _make_task(user_a, status="running")
    with db.engine.begin() as conn:
        conn.execute(text("UPDATE tasks SET updated_at = :ts WHERE id = :i"),
                     {"ts": stale_ts, "i": tid})
    items = {d["id"]: d for d in service.list_tasks(user_a)}
    check("3.3b 僵尸 running 列表显示 interrupted",
          items.get(tid, {}).get("status") == "interrupted",
          f"status={items.get(tid, {}).get('status')}")
    res = service.delete_task(user_a, tid)
    check("3.3b 僵尸 running（无 worker）可删", res == {"ok": True} and not _task_exists(tid))

    # 3.3c 线程还活着的 running（本进程登记过 stop_event）即使超时也必须 409
    tid = _make_task(user_a, status="running")
    service._register_stop_event(tid)
    with db.engine.begin() as conn:
        conn.execute(text("UPDATE tasks SET updated_at = :ts WHERE id = :i"),
                     {"ts": stale_ts, "i": tid})
    e, _ = _expect_error(service.delete_task, user_a, tid)
    check("3.3c 本进程仍在跑的 running 超时也 409",
          e is not None and e.status_code == 409)
    check("3.3c 该任务未被删除", _task_exists(tid))

    # 3.4 别人的任务 / 不存在 / 重复删：404，且不误删
    tid = _make_task(user_a, status="completed")
    e, _ = _expect_error(service.delete_task, user_b, tid)
    check("3.4 别人的任务返回 404", e is not None and e.status_code == 404)
    check("3.4 别人的任务未被删除", _task_exists(tid))
    e, _ = _expect_error(service.delete_task, user_a, 99999999)
    check("3.4 不存在的任务返回 404", e is not None and e.status_code == 404)
    service.delete_task(user_a, tid)
    e, _ = _expect_error(service.delete_task, user_a, tid)
    check("3.4 重复删返回 404", e is not None and e.status_code == 404)

    # 3.5 用户目录外的文件不能删（防止 result_file 被篡改后误删别人文件）
    outside_path = os.path.join(service.OUTDIR, f"outside_guard_{uuid.uuid4().hex[:8]}.md")
    with open(outside_path, "w", encoding="utf-8") as f:
        f.write("keep me\n")
    tid = _make_task(user_a, status="completed", result_file=outside_path)
    service.delete_task(user_a, tid)
    check("3.5 data 根目录（用户目录外）的文件保留", os.path.exists(outside_path))
    if os.path.exists(outside_path):
        os.remove(outside_path)

    # 3.6 HTTP 层：DELETE /api/task/{id} 状态码与 detail
    token_a = service.create_session(user_a)
    token_b = service.create_session(user_b)

    tid = _make_task(user_a, status="completed")
    r = client.delete(f"/api/task/{tid}", headers=_bare_headers(token_a))
    check("3.6 HTTP completed 删除 200 {'ok': true}",
          r.status_code == 200 and r.json() == {"ok": True},
          f"status={r.status_code} body={r.text[:120]}")

    tid = _make_task(user_a, status="running")
    r = client.delete(f"/api/task/{tid}", headers=_bare_headers(token_a))
    check("3.6 HTTP running 删除 409 + 人话 detail",
          r.status_code == 409
          and r.json().get("detail") == "任务还在进行中，先停止再删除",
          f"status={r.status_code} body={r.text[:120]}")

    tid = _make_task(user_a, status="completed")
    r = client.delete(f"/api/task/{tid}", headers=_bare_headers(token_b))
    check("3.6 HTTP 删别人的任务 404", r.status_code == 404, f"status={r.status_code}")
    check("3.6 HTTP 别人的任务未被删除", _task_exists(tid))
    r = client.delete("/api/task/99999999", headers=_bare_headers(token_a))
    check("3.6 HTTP 不存在 404", r.status_code == 404, f"status={r.status_code}")
    r = client.delete(f"/api/task/{tid}")
    check("3.6 HTTP 未登录 401", r.status_code == 401, f"status={r.status_code}")


# ---------- 4. 旧库兼容 ----------
def test_legacy_schema(user_a):
    section("4. 旧库兼容（DROP COLUMN → init_db 补回；NULL 进度按 0）")

    tid = _make_task(user_a, status="completed", title="老库任务", progress=0.66)
    check("4.0 前置：progress 列存在", _column_exists("progress"))

    with db.engine.begin() as conn:
        conn.execute(text("ALTER TABLE tasks DROP COLUMN progress"))
    check("4.1 已手工 DROP COLUMN progress", not _column_exists("progress"))

    db.init_db()
    check("4.2 db.init_db() 把 progress 列补回来", _column_exists("progress"))
    with db.engine.begin() as conn:
        cols = conn.execute(text(
            "SELECT data_type, column_default FROM information_schema.columns "
            "WHERE table_name='tasks' AND column_name='progress'")).first()
    check("4.2 补回的列类型/默认值正确",
          cols is not None and cols[0] == "double precision" and str(cols[1]) == "0",
          f"type/default={tuple(cols) if cols else None}")

    row = _task_row(tid)
    check("4.3 旧行补列后 progress 非 NULL（PG 用默认值回填）",
          row is not None and row["progress"] is not None, f"progress={row and row['progress']}")

    # 4.4 真·NULL 行（比如加列前插入、或老代码写 NULL）读接口按 0
    bvid = "BV" + uuid.uuid4().hex[:10]
    with db.engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO tasks (user_id, title, status, message, result_file, cost, "
            "created_at, updated_at, platform, bvid, page_key, prompt_hash, progress) "
            "VALUES (:u, 'NULL进度任务', 'completed', 'ok', '', 0, :ts, :ts, "
            "'bilibili', :b, '1', '', NULL)"), {"u": user_a, "ts": time.time(), "b": bvid})
        null_tid = conn.execute(text(
            "SELECT id FROM tasks WHERE bvid = :b"), {"b": bvid}).scalar()
    items = {d["id"]: d for d in service.list_tasks(user_a)}
    check("4.4 真 NULL 进度读接口按 0 返回且不 500",
          null_tid in items and items[null_tid]["progress"] == 0,
          f"api={items.get(null_tid, {}).get('progress')}")

    # 4.5 init_db 幂等（第二次不报错）
    try:
        db.init_db()
        ok = True
    except Exception as e:  # noqa: BLE001
        ok = False
        print(f"  第二次 init_db 异常：{type(e).__name__}: {e}", flush=True)
    check("4.5 db.init_db() 可重复执行（ALTER 幂等）", ok)


# ---------- 5. 编译 ----------
def test_compile():
    section("5. py_compile")
    files = ["service.py", "db.py", "main.py"]
    r = subprocess.run([sys.executable, "-m", "py_compile", *files],
                       cwd=str(ROOT), capture_output=True, text=True)
    check("5.1 py_compile service.py db.py main.py", r.returncode == 0,
          f"rc={r.returncode} stderr={r.stderr.strip()[:300]}")


# ---------- 主流程 ----------
def main_run():
    _reset_database()
    user_a = _make_user("a")
    user_b = _make_user("b")
    print(f"[准备] user_a={user_a} user_b={user_b}", flush=True)

    test_parse_errors()
    test_progress(user_a)
    test_delete(user_a, user_b)
    test_legacy_schema(user_a)
    test_compile()

    print(f"\n=== 汇总：{TOTAL - len(FAILS)}/{TOTAL} 通过，失败 {len(FAILS)} ===",
          flush=True)
    if FAILS:
        for name in FAILS:
            print(f"  [FAILED] {name}", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main_run())
