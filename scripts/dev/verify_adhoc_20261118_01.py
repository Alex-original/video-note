#!/usr/bin/env python3
"""ADHOC-20261118-01-E1 后端验证：游客建号竞态 / 登录合并 / 存量清理 / 唯一索引。

只允许在本地测试库上跑（库名必须含 test）：脚本会 DROP 再重建本项目的表。

用法：
    createdb video_note_test_guest 2>/dev/null || true
    export DATABASE_URL='postgresql+psycopg2://a1-6@localhost:5432/video_note_test_guest'
    export OPENAI_API_KEY=dummy DEEPSEEK_API_KEY=dummy RECHARGE_WHITELIST=''
    .venv/bin/python scripts/dev/verify_adhoc_20261118_01.py
    .venv/bin/python scripts/dev/verify_adhoc_20261118_01.py --only race   # 只跑某一节

覆盖：
1. 并发建号：同一 guest_key 20 个并发请求（真实 uvicorn + 20 线程）→ 只有 1 行
2. 唯一索引：同 key 再插游客行被数据库拒绝（IntegrityError）
3. 登录合并：3 行同 key 游客行、任务挂在第 1/2 行 → 登录后全部任务归登录账号，
   merged_tasks=2，只删影子行、canonical（id 最小）保留 guest_key 且 quota 封顶，
   事件/账单/会话/标签/订单/反馈一并归并
3b. 影子行删不掉时降级：guest_key 置 NULL，不丢数据
3c. 退出登录不刷额度：同一 guest_key 仍命中 canonical，used=2/remaining=0，不新建行
4. 幂等：同一 guest_key 再登录一次 → merged_tasks=0，行数不变、不重复搬
5. 配额封顶：3 行各 quota_used=2、quota_total=2 → 清理后 canonical quota_used=2（不是 6）
6. 清理脚本：造重复 fixture → dry-run 不改库 → --apply 后每组 1 行、任务归 canonical、
   报告生成 → 再跑一次 --apply 输出「无重复，跳过」
7. .venv/bin/python -m py_compile db.py service.py main.py

说明：脚本里的 BEFORE INSERT 触发器（睡 0.2s）只是把「查完再建」的窗口放大到肉眼可见，
否则本机 20 个并发请求都在微秒级窗口内跑完，修复前也只建 1 行、复现不出生产现象。
"""
import argparse
import os
import socket
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

os.environ.setdefault("OPENAI_API_KEY", "dummy")
os.environ.setdefault("DEEPSEEK_API_KEY", "dummy")
os.environ["RECHARGE_WHITELIST"] = ""  # 避免本机 shell 遗留配置影响登录返回

if not os.getenv("DATABASE_URL"):
    raise SystemExit("请先 export DATABASE_URL=... 指向本地测试库")

import db  # noqa: E402
from sqlalchemy import text  # noqa: E402
from sqlalchemy.exc import IntegrityError  # noqa: E402

DB_NAME = db.engine.url.database or ""
if "test" not in DB_NAME.lower():
    raise SystemExit(f"拒绝执行：当前库 {DB_NAME!r} 不像测试库（库名需包含 test）")

RACE_THREADS = 20
REPAIR_SCRIPT = ROOT / "scripts" / "dev" / "repair_guest_duplicates.py"
REPAIR_REPORT = ROOT / "scripts" / "dev" / "repair_guest_duplicates_report.txt"

FAILS = []
TOTAL = 0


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


# ---------- 数据库小工具 ----------
def _reset_database():
    """重建所有表，保证脚本可反复执行。"""
    print(f"[准备] 测试库 host={db.engine.url.host} db={DB_NAME}，先 DROP 再 CREATE", flush=True)
    db.Base.metadata.drop_all(db.engine)
    db.init_db()
    print("[准备] 建表完成", flush=True)


def _index_exists():
    with db.engine.begin() as c:
        return bool(c.execute(text(
            "SELECT count(*) FROM pg_indexes WHERE indexname = 'uq_users_guest_key'"
        )).scalar())


def _drop_guest_index():
    """临时删掉唯一索引：验证「只靠 advisory lock」也能防住并发，以及造重复 fixture。"""
    with db.engine.begin() as c:
        c.execute(text("DROP INDEX IF EXISTS uq_users_guest_key"))


def _create_guest_index():
    with db.engine.begin() as c:
        c.execute(text(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_users_guest_key ON users (guest_key) "
            "WHERE is_guest AND guest_key IS NOT NULL"))


def _install_slow_insert_trigger():
    """放大 INSERT 窗口（BEFORE INSERT 睡 0.2s），让并发竞态稳定复现。"""
    if db.engine.dialect.name != "postgresql":
        return False
    with db.engine.begin() as c:
        c.execute(text("""
            CREATE OR REPLACE FUNCTION _verify_slow_insert() RETURNS trigger AS $$
            BEGIN PERFORM pg_sleep(0.2); RETURN NEW; END; $$ LANGUAGE plpgsql;
            DROP TRIGGER IF EXISTS _verify_slow ON users;
            CREATE TRIGGER _verify_slow BEFORE INSERT ON users
            FOR EACH ROW EXECUTE FUNCTION _verify_slow_insert();
        """))
    return True


def _drop_slow_insert_trigger():
    if db.engine.dialect.name != "postgresql":
        return
    with db.engine.begin() as c:
        c.execute(text("DROP TRIGGER IF EXISTS _verify_slow ON users"))
        c.execute(text("DROP FUNCTION IF EXISTS _verify_slow_insert()"))


def _guest_rows(guest_key):
    s = db.get_session()
    try:
        return (s.query(db.User)
                .filter(db.User.guest_key == guest_key, db.User.is_guest == True)  # noqa: E712
                .order_by(db.User.id).all())
    finally:
        s.close()


def _guest_row_count(guest_key):
    return len(_guest_rows(guest_key))


def _total_guest_rows():
    with db.engine.begin() as c:
        return c.execute(text("SELECT count(*) FROM users WHERE is_guest")).scalar()


def _new_guest_row(guest_key, ip="10.0.0.1", quota_total=2, quota_used=0):
    """直接插一行游客（绕开 service，用来造重复 fixture）。"""
    s = db.get_session()
    try:
        u = db.User(phone=None, balance=0.0, created_at=time.time(), guest_key=guest_key,
                    ip=ip, is_guest=True, quota_total=quota_total, quota_used=quota_used,
                    free_quota=0)
        s.add(u)
        s.commit()
        return u.id
    finally:
        s.close()


def _new_task(user_id, title="验证任务", status="completed"):
    s = db.get_session()
    try:
        now = time.time()
        t = db.Task(user_id=user_id, title=title, status=status, message="",
                    result_file="", cost=0.0, created_at=now, updated_at=now)
        s.add(t)
        s.commit()
        return t.id
    finally:
        s.close()


def _tasks_of(user_id):
    s = db.get_session()
    try:
        return [t.id for t in s.query(db.Task).filter(db.Task.user_id == user_id)
                .order_by(db.Task.id).all()]
    finally:
        s.close()


def _user_id_of_phone(phone):
    s = db.get_session()
    try:
        u = s.query(db.User).filter(db.User.phone == phone).first()
        return u.id if u else None
    finally:
        s.close()


def _quota_of(user_id):
    s = db.get_session()
    try:
        u = s.get(db.User, user_id)
        return (u.quota_used, u.quota_total) if u else (None, None)
    finally:
        s.close()


def _guest_ip(user_id):
    s = db.get_session()
    try:
        u = s.get(db.User, user_id)
        return u.ip if u else None
    finally:
        s.close()


def _issue_login_code(phone, code="246810"):
    """直接写一条可用验证码，走真实 /api/auth/login。"""
    s = db.get_session()
    try:
        s.add(db.SmsCode(phone=phone, code=code, expires_at=time.time() + 300, used=False,
                         created_at=time.time(), send_ok=True))
        s.commit()
    finally:
        s.close()


# ---------- 1. 并发建号 ----------
def _start_uvicorn():
    """在后台线程起一个真实 uvicorn（TestClient 会把请求串行化，压不出竞态）。"""
    import uvicorn

    import main
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    server = uvicorn.Server(uvicorn.Config(main.app, host="127.0.0.1", port=port,
                                           log_level="error"))
    threading.Thread(target=server.run, name="verify-uvicorn", daemon=True).start()
    import httpx
    for _ in range(300):
        try:
            httpx.get(f"http://127.0.0.1:{port}/docs", timeout=0.5)
            return server, port
        except Exception:
            time.sleep(0.05)
    raise RuntimeError("uvicorn 没起来")


def _http_race(base, guest_key, n=RACE_THREADS):
    """n 个线程同一瞬间打 /api/me（都带同一个 X-Guest-Key），返回状态码列表。"""
    import httpx
    barrier = threading.Barrier(n)

    def hit(_):
        barrier.wait(timeout=30)
        r = httpx.get(f"{base}/api/me",
                      headers={"X-Guest-Key": guest_key, "X-Forwarded-For": "10.9.9.9"},
                      timeout=60)
        return r.status_code

    with ThreadPoolExecutor(max_workers=n) as ex:
        return list(ex.map(hit, range(n)))


def _fn_race(guest_key, n=RACE_THREADS):
    """n 个线程直接调 service.get_or_create_guest，返回拿到的 user_id 列表。"""
    import service
    barrier = threading.Barrier(n)

    def call(_):
        barrier.wait(timeout=30)
        return service.get_or_create_guest(guest_key, "10.9.9.9")

    with ThreadPoolExecutor(max_workers=n) as ex:
        return list(ex.map(call, range(n)))


def section_race():
    section("1. 并发建号：同一 guest_key 20 个并发请求")
    trigger_ok = _install_slow_insert_trigger()
    if not trigger_ok:
        print("[跳过] 非 PostgreSQL，无法放大窗口", flush=True)
    try:
        server, port = _start_uvicorn()
        try:
            base = f"http://127.0.0.1:{port}"
            # 1a. 正常路径（唯一索引 + advisory lock 都在）
            key = "race-" + uuid.uuid4().hex
            codes = _http_race(base, key)
            rows = _guest_rows(key)
            check("20 并发 /api/me 全部 200", set(codes) == {200}, f"codes={sorted(set(codes))}")
            check("同 key 并发 20 次只建 1 行游客（有唯一索引）", len(rows) == 1,
                  f"rows={len(rows)} ids={[r.id for r in rows]}")

            # 1b. 只靠 advisory lock（把唯一索引拿掉，证明锁本身就是有效的）
            _drop_guest_index()
            key2 = "race-lock-" + uuid.uuid4().hex
            codes2 = _http_race(base, key2)
            rows2 = _guest_rows(key2)
            check("去掉唯一索引后仍只建 1 行（advisory lock 生效）", len(rows2) == 1,
                  f"rows={len(rows2)} ids={[r.id for r in rows2]} codes={sorted(set(codes2))}")

            # 1c. 直接调函数：20 个线程拿到的 user_id 必须完全一致
            key3 = "race-fn-" + uuid.uuid4().hex
            ids = _fn_race(key3)
            rows3 = _guest_rows(key3)
            check("service.get_or_create_guest 并发 20 次返回同一 user_id",
                  len(set(ids)) == 1 and len(rows3) == 1,
                  f"distinct_ids={sorted(set(ids))} rows={len(rows3)}")
        finally:
            server.should_exit = True
            time.sleep(0.2)
    finally:
        _drop_slow_insert_trigger()
        if not _index_exists():
            try:
                _create_guest_index()
            except Exception as e:
                print(f"[警告] 恢复唯一索引失败：{e}", flush=True)
    print("[说明] 修复前基线：把本脚本的 --only race 跑在 HEAD（未修复）代码上，"
          "输出见 scripts/dev/verify_adhoc_20261118_01_before.out", flush=True)


# ---------- 2. 唯一索引 ----------
def section_unique():
    section("2. 唯一约束：同 key 再插游客行被数据库拒绝")
    check("db.init_db 后 uq_users_guest_key 存在", _index_exists())
    key = "uniq-" + uuid.uuid4().hex
    first = _new_guest_row(key)
    err = None
    try:
        _new_guest_row(key)
    except IntegrityError as e:
        err = e
    check("重复插入同 guest_key 的游客行抛 IntegrityError", err is not None,
          (str(err or "").splitlines() or [""])[0][:120])
    check("原行仍在且唯一", _guest_row_count(key) == 1, f"rows={_guest_row_count(key)} id={first}")
    ensure = getattr(db, "ensure_guest_unique_index", None)
    check("db.ensure_guest_unique_index() 可重复调用并返回 True",
          bool(ensure and ensure()))

    # 存量重复还没清时，init_db 必须只打警告、不能让应用起不来
    _drop_guest_index()
    dup_key = "initdup-" + uuid.uuid4().hex
    _new_guest_row(dup_key)
    _new_guest_row(dup_key)
    raised = None
    try:
        db.init_db()  # 等价于应用启动时的建表/建索引
    except Exception as e:
        raised = e
    check("存量重复存在时 db.init_db() 不抛异常（启动不被阻塞）", raised is None,
          f"exception={raised}")
    check("存量重复存在时唯一索引确实没建出来（等清理脚本）", not _index_exists())
    with db.engine.begin() as c:  # 清掉这组 fixture
        c.execute(text("DELETE FROM users WHERE guest_key = :k"), {"k": dup_key})
    check("清掉 fixture 后唯一索引可以建出来", _create_guest_index() is None and _index_exists())


# ---------- 3. 登录合并全部影子行 ----------
CTX = {}   # 节间共享状态（--only 单跑时按需补跑前置节）


def section_merge():
    section("3. 登录合并：3 行游客行、任务分散 → 全部归登录账号，canonical 保留")
    _drop_guest_index()  # 造重复 fixture 需要
    key = "dup-" + uuid.uuid4().hex
    phone = "13800000101"
    # id 最小的是 g1 = canonical（get_or_create_guest 命中的就是它）
    g1 = _new_guest_row(key, quota_used=1)
    g2 = _new_guest_row(key, quota_used=1)
    g3 = _new_guest_row(key, quota_used=1)  # 3 行合计 3 > quota_total=2，用它验证封顶
    t1 = _new_task(g1, "任务-第1行")
    t2 = _new_task(g2, "任务-第2行")
    # 影子行 + canonical 行上的其它引用都要归并到登录账号
    s = db.get_session()
    try:
        now = time.time()
        s.add(db.Event(user_id=g3, type="page_view", created_at=now))
        s.add(db.Billing(user_id=g2, amount=-0.6, type="consume", created_at=now))
        s.add(db.Session(user_id=g2, token="tok-" + uuid.uuid4().hex,
                         created_at=now, expires_at=now + 3600))
        s.add(db.Preset(user_id=g3, name="影子标签", prompt="p", created_at=now))
        s.add(db.Order(user_id=g3, amount=10.0, status="pending", provider="manual",
                       out_trade_no="verify-" + uuid.uuid4().hex, created_at=now))
        # feedback 挂在 canonical 行上：证明 canonical 的引用也会搬走
        s.add(db.Feedback(user_id=g1, category="问题反馈", content="canonical 行反馈",
                          created_at=now))
        s.commit()
    finally:
        s.close()

    import main
    from fastapi.testclient import TestClient
    client = TestClient(main.app)
    _issue_login_code(phone)
    resp = client.post("/api/auth/login",
                       json={"phone": phone, "code": "246810", "guest_key": key})
    body = resp.json()
    login_id = _user_id_of_phone(phone)
    check("登录接口 200", resp.status_code == 200, f"status={resp.status_code}")
    check("登录返回 merged_tasks=2（旧代码只会搬 0 或 1 条）",
          body.get("merged_tasks") == 2, f"merged_tasks={body.get('merged_tasks')}")
    moved = _tasks_of(login_id) if login_id else []
    check("2 个任务都在登录账号名下", sorted(moved) == sorted([t1, t2]), f"tasks={moved}")

    remain = _guest_rows(key)
    check("只删影子行：该 key 只剩 canonical 一行", len(remain) == 1,
          f"remain={[(r.id, r.guest_key) for r in remain]}")
    check("canonical 就是 id 最小的那行（get_or_create_guest 命中的行）",
          len(remain) == 1 and remain[0].id == g1,
          f"canonical={remain[0].id if remain else None} 期望={g1}")
    check("canonical 保留 guest_key 不变（退出登录还会命中它）",
          bool(remain) and remain[0].guest_key == key,
          f"guest_key={remain[0].guest_key if remain else None}")
    used, total = _quota_of(g1)
    check("canonical quota_used 封顶到 2（3 行合计 3，不是 0 也不是 3）", used == 2,
          f"quota_used={used} quota_total={total}")
    check("canonical 的 ip 保留（GUEST_IP_QUOTA 合计不被重置）",
          _guest_ip(g1) == "10.0.0.1", f"ip={_guest_ip(g1)}")

    def _refs(model):
        s = db.get_session()
        try:
            return s.query(model).filter(model.user_id == login_id).count()
        finally:
            s.close()
    check("影子行+canonical 行的事件/账单/会话/标签/订单/反馈已归并到登录账号",
          all(_refs(m) >= 1 for m in (db.Event, db.Billing, db.Session,
                                      db.Preset, db.Order, db.Feedback)),
          f"event={_refs(db.Event)} billing={_refs(db.Billing)} session={_refs(db.Session)} "
          f"preset={_refs(db.Preset)} order={_refs(db.Order)} feedback={_refs(db.Feedback)}")
    check("合并完可以重建唯一索引", getattr(db, "ensure_guest_unique_index", lambda: False)())

    CTX["merge"] = {"key": key, "phone": phone, "login_id": login_id,
                    "canonical_id": g1, "tasks": [t1, t2]}


def _ensure_merge_ctx():
    """单独跑后半段（--only logout / idempotent）时，先按 §3 造好状态。"""
    if "merge" not in CTX:
        section_merge()
    return CTX["merge"]


def section_logout_quota():
    section("3c. 退出登录不刷额度：同一 guest_key 仍命中 canonical，remaining=0")
    ctx = _ensure_merge_ctx()
    key, canonical_id = ctx["key"], ctx["canonical_id"]
    rows_before = _guest_row_count(key)
    import main
    from fastapi.testclient import TestClient
    client = TestClient(main.app)
    # 模拟退出登录：不带 Authorization，只带浏览器一直存着的 X-Guest-Key
    resp = client.get("/api/me",
                      headers={"X-Guest-Key": key, "X-Forwarded-For": "10.1.1.1"})
    body = resp.json()
    check("/api/me 200 且识别为游客", resp.status_code == 200 and body.get("is_guest") is True,
          f"status={resp.status_code} body={body}")
    check("used=2 / remaining=0（额度没有被刷新）",
          body.get("used") == 2 and body.get("remaining") == 0, f"body={body}")
    rows_after = _guest_rows(key)
    check("没有新建游客行（仍只有 canonical 一行）",
          rows_before == 1 and len(rows_after) == 1, f"{rows_before} → {len(rows_after)}")
    check("命中的还是 canonical 行", [r.id for r in rows_after] == [canonical_id],
          f"ids={[r.id for r in rows_after]} canonical={canonical_id}")

    import service
    check("service.get_or_create_guest 也返回 canonical 的 id",
          service.get_or_create_guest(key, "10.1.1.1") == canonical_id)
    check("再查一次行数仍为 1（没有建新号）", _guest_row_count(key) == 1,
          f"rows={_guest_row_count(key)}")


def section_downgrade():
    section("3b. 影子行删不掉时降级：guest_key 置 NULL，不丢数据")
    _drop_guest_index()
    key = "downgrade-" + uuid.uuid4().hex
    phone = "13800000103"
    g1 = _new_guest_row(key)   # canonical，保留
    g2 = _new_guest_row(key)   # 影子行，删不掉 → 降级
    t1 = _new_task(g1, "降级任务1")
    t2 = _new_task(g2, "降级任务2")
    # 造一个「合并逻辑不认识的表」引用影子行 g2，模拟删不掉的外键
    with db.engine.begin() as c:
        c.execute(text("CREATE TABLE IF NOT EXISTS _verify_blocker ("
                       "id serial PRIMARY KEY, user_id integer REFERENCES users(id))"))
        c.execute(text("INSERT INTO _verify_blocker (user_id) VALUES (:u)"), {"u": g2})
    try:
        import main
        from fastapi.testclient import TestClient
        client = TestClient(main.app)
        _issue_login_code(phone)
        resp = client.post("/api/auth/login",
                           json={"phone": phone, "code": "246810", "guest_key": key})
        body = resp.json()
        login_id = _user_id_of_phone(phone)
        check("登录成功（删行失败不影响登录）", resp.status_code == 200,
              f"status={resp.status_code} body={body}")
        check("merged_tasks=2（canonical + 影子行的任务都搬了）", body.get("merged_tasks") == 2,
              f"merged_tasks={body.get('merged_tasks')}")
        check("两个任务都在登录账号名下",
              sorted(_tasks_of(login_id)) == sorted([t1, t2]), f"tasks={_tasks_of(login_id)}")
        remain = _guest_rows(key)
        check("canonical 保留（guest_key 不变）",
              [r.id for r in remain] == [g1], f"remain={[(r.id, r.guest_key) for r in remain]}")
        with db.engine.begin() as c:
            row = c.execute(text("SELECT id, guest_key FROM users WHERE id = :i"), {"i": g2}).first()
        check("删不掉的影子行被降级（guest_key 置 NULL）而不是丢失",
              row is not None and row.guest_key is None, f"shadow_row={row}")
    finally:
        with db.engine.begin() as c:
            c.execute(text("DROP TABLE IF EXISTS _verify_blocker"))
    check("降级后唯一索引仍能建出来（guest_key=NULL 不参与唯一约束）",
          getattr(db, "ensure_guest_unique_index", lambda: False)())


# ---------- 4. 幂等 ----------
def section_idempotent():
    section("4. 幂等：同一 guest_key 再登录一次")
    _drop_guest_index()  # 造重复 fixture 需要
    key = "idem-" + uuid.uuid4().hex
    phone = "13800000102"
    g1 = _new_guest_row(key, quota_used=2)   # canonical，配额已用完
    g2 = _new_guest_row(key, quota_used=2)   # 影子行
    t1 = _new_task(g1, "幂等任务1")
    t2 = _new_task(g2, "幂等任务2")

    import main
    from fastapi.testclient import TestClient
    client = TestClient(main.app)
    _issue_login_code(phone)
    first = client.post("/api/auth/login",
                        json={"phone": phone, "code": "246810", "guest_key": key}).json()
    login_id = _user_id_of_phone(phone)
    check("第一次登录 merged_tasks=2", first.get("merged_tasks") == 2,
          f"merged_tasks={first.get('merged_tasks')}")
    check("第一次登录后 2 个任务归登录账号",
          sorted(_tasks_of(login_id)) == sorted([t1, t2]), f"tasks={_tasks_of(login_id)}")
    remain1 = _guest_rows(key)
    check("第一次登录后只剩 canonical 一行（影子行已删）",
          [r.id for r in remain1] == [g1], f"remain={[(r.id, r.guest_key) for r in remain1]}")
    check("第一次登录后可以重建唯一索引",
          getattr(db, "ensure_guest_unique_index", lambda: False)())

    _issue_login_code(phone)
    second = client.post("/api/auth/login",
                         json={"phone": phone, "code": "246810", "guest_key": key})
    check("第二次登录 200 且不报错", second.status_code == 200,
          f"status={second.status_code} body={second.json()}")
    check("第二次登录 merged_tasks=0（不重复搬）", second.json().get("merged_tasks") == 0,
          f"merged_tasks={second.json().get('merged_tasks')}")
    check("任务数不变（仍是 2 条，没有重复）",
          sorted(_tasks_of(login_id)) == sorted([t1, t2]), f"tasks={_tasks_of(login_id)}")
    remain2 = _guest_rows(key)
    check("第二次登录行数不变、canonical 还是那一行（不重复删）",
          [r.id for r in remain2] == [g1], f"remain={[(r.id, r.guest_key) for r in remain2]}")
    used, _ = _quota_of(g1)
    check("canonical 配额仍是封顶后的 2（2+2 封顶，重复登录不重复累加）", used == 2,
          f"quota_used={used}")


# ---------- 5/6. 清理脚本 ----------
def _run_repair(*args):
    """跑清理脚本（子进程，验证 CLI 行为）；返回 (returncode, stdout+stderr)。"""
    env = dict(os.environ)
    r = subprocess.run([sys.executable, str(REPAIR_SCRIPT), *args],
                       cwd=str(ROOT), env=env, capture_output=True, text=True)
    return r.returncode, (r.stdout or "") + (r.stderr or "")


def _repair_fixture(prefix, n_rows, task_plan, quota_used=0, quota_total=2):
    """造一组重复游客行：返回 (guest_key, [row_id...], [task_id...])。"""
    key = f"{prefix}-" + uuid.uuid4().hex
    ids = [_new_guest_row(key, quota_used=quota_used, quota_total=quota_total)
           for _ in range(n_rows)]
    tasks = []
    for idx, n_task in enumerate(task_plan):
        for _ in range(n_task):
            tasks.append(_new_task(ids[idx], f"{prefix}-任务"))
    return key, ids, tasks


def section_quota():
    section("5. 配额封顶：3 行各 quota_used=2、quota_total=2 → canonical=2（不是 6）")
    _drop_guest_index()
    key, ids, _ = _repair_fixture("quota", 3, (0, 0, 0), quota_used=2, quota_total=2)
    check("fixture 造出 3 行同 key（quota_used 各 2）", len(_guest_rows(key)) == 3,
          f"rows={[(r.id, r.quota_used, r.quota_total) for r in _guest_rows(key)]}")
    rc, out = _run_repair("--apply")
    check("清理脚本 --apply 返回码 0", rc == 0, f"rc={rc}")
    rows = _guest_rows(key)
    check("清理后该 key 只剩 1 行", len(rows) == 1, f"rows={[(r.id, r.quota_used) for r in rows]}")
    if rows:
        used, total = _quota_of(rows[0].id)
        check("canonical quota_used 封顶到 2（不是 6）", used == 2, f"quota_used={used}")
        check("canonical 是 id 最小的行（任务数并列）", rows[0].id == min(ids),
              f"canonical={rows[0].id} ids={ids}")
    check("清理后唯一索引已建好", _index_exists())


def section_repair():
    section("6. 存量清理脚本：dry-run / apply / 再 apply")
    _drop_guest_index()
    # A：3 行，canonical 应是有 2 个任务的那行；B：2 行任务并列，canonical 取 id 最小
    key_a, ids_a, tasks_a = _repair_fixture("repairA", 3, (2, 1, 0))
    key_b, ids_b, tasks_b = _repair_fixture("repairB", 2, (0, 0), quota_used=2, quota_total=2)
    canonical_a = ids_a[0]      # 任务数 2，最多
    canonical_b = min(ids_b)    # 任务数并列 0 → id 最小
    rows_before = _total_guest_rows()
    tasks_a_before = sorted(_tasks_of(ids_a[0]) + _tasks_of(ids_a[1]) + _tasks_of(ids_a[2]))

    # 6.1 dry-run 不写库
    if REPAIR_REPORT.exists():
        REPAIR_REPORT.unlink()
    rc, out = _run_repair()
    rows_after_dry = _total_guest_rows()
    check("dry-run 返回码 0", rc == 0, f"rc={rc}")
    check("dry-run 不改库（前后游客行数一致）", rows_after_dry == rows_before,
          f"{rows_before} → {rows_after_dry}")
    check("dry-run 仍保留重复行（没删）",
          _guest_row_count(key_a) == 3 and _guest_row_count(key_b) == 2,
          f"A={_guest_row_count(key_a)} B={_guest_row_count(key_b)}")
    check("dry-run 生成报告文件", REPAIR_REPORT.exists(), str(REPAIR_REPORT))
    check("报告标注 dry-run", "dry-run" in REPAIR_REPORT.read_text(encoding="utf-8"))
    check("dry-run 打印了将发生的动作", "canonical=" in out and "将搬：任务" in out)

    # 6.2 --apply
    rc, out = _run_repair("--apply")
    check("--apply 返回码 0", rc == 0, f"rc={rc}")
    check("A 组只剩 1 行", _guest_row_count(key_a) == 1,
          f"rows={[(r.id, r.guest_key) for r in _guest_rows(key_a)]}")
    check("B 组只剩 1 行", _guest_row_count(key_b) == 1,
          f"rows={[(r.id, r.guest_key) for r in _guest_rows(key_b)]}")
    check("A 组 canonical 保留了全部 3 个任务（不丢任务）",
          sorted(_tasks_of(canonical_a)) == tasks_a_before,
          f"tasks={_tasks_of(canonical_a)} 期望={tasks_a_before}")
    check("B 组 canonical 是 id 最小那行", [r.id for r in _guest_rows(key_b)] == [canonical_b],
          f"rows={[r.id for r in _guest_rows(key_b)]} canonical={canonical_b}")
    used_b, _ = _quota_of(canonical_b)
    check("B 组 quota_used 封顶 2（原来 2+2=4）", used_b == 2, f"quota_used={used_b}")
    guest_b = _guest_rows(key_b)
    check("清理后 canonical 保留 guest_key（只删影子行）",
          bool(guest_b) and guest_b[0].guest_key == key_b,
          f"rows={[(r.id, r.guest_key) for r in guest_b]}")
    import service
    info_b = service.guest_quota_info(canonical_b)
    check("清理后退出登录也拿不到新额度（remaining=0）",
          bool(info_b) and info_b.get("remaining") == 0, f"info={info_b}")
    rows_after_apply = _total_guest_rows()
    check("apply 后游客总行数减少了 3 行（3+2 → 1+1）", rows_before - rows_after_apply == 3,
          f"{rows_before} → {rows_after_apply}")
    apply_report = REPAIR_REPORT.read_text(encoding="utf-8") if REPAIR_REPORT.exists() else ""
    check("apply 报告已生成", "模式：apply" in apply_report)
    check("apply 后已建唯一索引", _index_exists())

    # 6.3 再跑一次 --apply 应为「无重复，跳过」
    rows_before_again = _total_guest_rows()
    rc, out = _run_repair("--apply")
    check("第二次 --apply 返回码 0", rc == 0, f"rc={rc}")
    check("第二次 --apply 输出「无重复，跳过」", "无重复，跳过" in out)
    check("第二次 --apply 不再改库", _total_guest_rows() == rows_before_again,
          f"{rows_before_again} → {_total_guest_rows()}")
    print("[报告片段·apply 那次]")
    print("\n".join(apply_report.splitlines()[:13]), flush=True)
    print("[报告片段·再跑一次]")
    print("\n".join(REPAIR_REPORT.read_text(encoding="utf-8").splitlines()[:9]), flush=True)


# ---------- 7. 语法 ----------
def section_compile():
    section("7. py_compile")
    r = subprocess.run([sys.executable, "-m", "py_compile", "db.py", "service.py", "main.py"],
                       cwd=str(ROOT), capture_output=True, text=True)
    check("py_compile db.py service.py main.py 通过", r.returncode == 0,
          (r.stderr or "").strip()[:200] or "ok")


SECTIONS = {
    "race": section_race,
    "unique": section_unique,
    "merge": section_merge,
    "downgrade": section_downgrade,
    "logout": section_logout_quota,
    "idempotent": section_idempotent,
    "quota": section_quota,
    "repair": section_repair,
    "compile": section_compile,
}
ORDER = ["race", "unique", "merge", "logout", "downgrade", "idempotent", "quota", "repair",
         "compile"]


def main(argv=None):
    parser = argparse.ArgumentParser(description="ADHOC-20261118-01 游客账户修复验证")
    parser.add_argument("--only", default="", help="只跑指定节，逗号分隔：" + ",".join(ORDER))
    args = parser.parse_args(argv)
    picked = [s.strip() for s in args.only.split(",") if s.strip()] or ORDER
    bad = [s for s in picked if s not in SECTIONS]
    if bad:
        raise SystemExit(f"未知的节：{bad}，可选 {ORDER}")

    started = time.time()
    print(f"[环境] python={sys.version.split()[0]} db={DB_NAME} 节={picked}", flush=True)
    _reset_database()
    for name in picked:
        SECTIONS[name]()

    print("\n" + "=" * 60)
    print(f"结果：{TOTAL - len(FAILS)}/{TOTAL} PASS，{len(FAILS)} FAIL，"
          f"耗时 {time.time() - started:.1f}s", flush=True)
    if FAILS:
        print("失败项：", flush=True)
        for f in FAILS:
            print(f"  - {f}", flush=True)
    return 0 if not FAILS else 1


if __name__ == "__main__":
    raise SystemExit(main())
