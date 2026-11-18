#!/usr/bin/env python3
"""ADHOC-20261118-02-E1 验证：游客免费额度 2 → 1 + 存量迁移。

只允许在本地测试库上跑（库名必须含 test）：脚本会 DROP 再重建本项目的表。

用法：
    createdb video_note_test_quota 2>/dev/null || true
    export DATABASE_URL='postgresql+psycopg2://a1-6@localhost:5432/video_note_test_quota'
    export OPENAI_API_KEY=dummy DEEPSEEK_API_KEY=dummy RECHARGE_WHITELIST=''
    .venv/bin/python scripts/dev/verify_adhoc_20261118_02.py

覆盖：
1. 新游客建号：quota_total=1，/api/me 返回 total=1, remaining=1
2. 用掉 1 次：_guest_can_convert=False、/api/me remaining=0、再提交转换 403「试用次数已用完」
3. 刷新不重置：同一 guest_key 连续 get_or_create_guest 5 次 → 同一行、quota_used 不变、行数不变
4. 清掉浏览器标识：新 guest_key 建新行（quota_total=1）；同 IP 累计用量达 6 后新 key 被 403；
   换 IP 仍可建号
5. 迁移脚本：3 个 quota_total=2 游客 + 1 个登录用户 → dry-run 不改库 → --apply 后游客全 1、
   登录用户不动 → 再 --apply 影响 0 行
6. py_compile main.py service.py db.py + 迁移脚本；node --check static/app.js
"""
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

import db  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import text  # noqa: E402

import main  # noqa: E402
import service  # noqa: E402

DB_NAME = db.engine.url.database or ""
if "test" not in DB_NAME.lower():
    raise SystemExit(f"拒绝执行：当前库 {DB_NAME!r} 不像测试库（库名需包含 test）")

MIGRATE_SCRIPT = ROOT / "scripts" / "dev" / "migrate_guest_quota_20261118.py"
APP_JS = ROOT / "static" / "app.js"

FAILS = []
TOTAL = 0

client = TestClient(main.app)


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


def _sql(stmt, params=None):
    with db.engine.begin() as conn:
        return conn.execute(text(stmt), params or {})


def _scalar(stmt, params=None):
    with db.engine.begin() as conn:
        return conn.execute(text(stmt), params or {}).scalar()


def _guest_row(guest_key):
    s = db.get_session()
    try:
        return (s.query(db.User)
                .filter(db.User.guest_key == guest_key, db.User.is_guest == True)  # noqa: E712
                .order_by(db.User.id)
                .first())
    finally:
        s.close()


def _user_row(user_id):
    s = db.get_session()
    try:
        return s.get(db.User, user_id)
    finally:
        s.close()


def _guest_rows_of_key(guest_key):
    s = db.get_session()
    try:
        return (s.query(db.User)
                .filter(db.User.guest_key == guest_key, db.User.is_guest == True)  # noqa: E712
                .order_by(db.User.id).all())
    finally:
        s.close()


def _count_guest_rows():
    return int(_scalar("SELECT count(*) FROM users WHERE is_guest = TRUE") or 0)


def _set_quota(user_id, used=None, total=None):
    sets, params = [], {"uid": user_id}
    if used is not None:
        sets.append("quota_used = :used")
        params["used"] = used
    if total is not None:
        sets.append("quota_total = :total")
        params["total"] = total
    if sets:
        _sql(f"UPDATE users SET {', '.join(sets)} WHERE id = :uid", params)


def _new_guest_row(guest_key, ip, quota_total, quota_used):
    """直接插一行游客（绕开 service，用来造 fixture）。"""
    s = db.get_session()
    try:
        u = db.User(phone=None, balance=0.0, created_at=time.time(), guest_key=guest_key,
                    ip=ip, is_guest=True, quota_total=quota_total,
                    quota_used=quota_used, free_quota=0)
        s.add(u)
        s.commit()
        return u.id
    finally:
        s.close()


def _new_login_user(phone, quota_total=2):
    s = db.get_session()
    try:
        u = db.User(phone=phone, balance=0.0, created_at=time.time(), is_guest=False,
                    quota_total=quota_total, quota_used=0, free_quota=1)
        s.add(u)
        s.commit()
        return u.id
    finally:
        s.close()


def _me(guest_key, ip):
    return client.get("/api/me", headers={"X-Guest-Key": guest_key,
                                          "X-Forwarded-For": ip})


def _run_migrate(apply):
    cmd = [sys.executable, str(MIGRATE_SCRIPT)]
    if apply:
        cmd.append("--apply")
    return subprocess.run(cmd, cwd=ROOT, env=os.environ.copy(), capture_output=True,
                          text=True, encoding="utf-8", timeout=180)


def _task_count_of(user_id):
    return int(_scalar("SELECT count(*) FROM tasks WHERE user_id = :uid", {"uid": user_id}) or 0)


# ---------- 0. 常量与文案 ----------
def test_constants_and_copy():
    section("0. 常量与前端文案")
    check("service.GUEST_QUOTA == 1", service.GUEST_QUOTA == 1,
          f"实际 {service.GUEST_QUOTA}")
    check("service.GUEST_IP_QUOTA 保持 6", service.GUEST_IP_QUOTA == 6,
          f"实际 {service.GUEST_IP_QUOTA}")
    check("service.LOGIN_FREE_QUOTA 保持 1", service.LOGIN_FREE_QUOTA == 1,
          f"实际 {service.LOGIN_FREE_QUOTA}")
    js = APP_JS.read_text(encoding="utf-8")
    check("app.js 注释已改为「体验账户（1 次）」", "体验账户（1 次）" in js)
    check("app.js 不再出现「体验账户（2 次）」", "体验账户（2 次）" not in js)


# ---------- 1. 新游客建号 ----------
def test_new_guest():
    section("1. 新游客建号 quota_total=1 / /api/me total=1 remaining=1")
    key = f"verify-{uuid.uuid4().hex}"
    ip = "198.51.100.11"
    r = _me(key, ip)
    check("GET /api/me 200", r.status_code == 200, f"status={r.status_code} body={r.text[:200]}")
    body = r.json() if r.status_code == 200 else {}
    check("/api/me is_guest=True", body.get("is_guest") is True, str(body))
    check("/api/me total=1", body.get("total") == 1, str(body))
    check("/api/me remaining=1", body.get("remaining") == 1, str(body))

    row = _guest_row(key)
    check("数据库已建游客行", row is not None)
    if row:
        check("游客行 quota_total=1", row.quota_total == 1, f"quota_total={row.quota_total}")
        check("游客行 quota_used=0", (row.quota_used or 0) == 0, f"quota_used={row.quota_used}")
        check("游客行 ip 已记录", row.ip == ip, f"ip={row.ip}")
    return key, ip, (row.id if row else None)


# ---------- 2. 用掉 1 次即拦截 ----------
def test_consume_and_block(key, ip, user_id):
    section("2. 用掉 1 次：_guest_can_convert=False、remaining=0、转换 403")
    if not user_id:
        check("前置：游客行存在", False)
        return
    service._consume_guest_quota(user_id)
    row = _user_row(user_id)
    check("_consume_guest_quota 后 quota_used=1", (row.quota_used or 0) == 1,
          f"quota_used={row.quota_used}")

    s = db.get_session()
    try:
        can = service._guest_can_convert(user_id, s)
    finally:
        s.close()
    check("_guest_can_convert 返回 False", can is False, f"实际 {can}")

    r = _me(key, ip)
    body = r.json() if r.status_code == 200 else {}
    check("/api/me 仍 200", r.status_code == 200, f"status={r.status_code}")
    check("/api/me remaining=0", body.get("remaining") == 0, str(body))
    check("/api/me total=1", body.get("total") == 1, str(body))
    check("/api/me used=1", body.get("used") == 1, str(body))

    # 走真实 API：mock 掉视频解析（避免外网），配额检查会在建任务之前拦下
    orig_parse = service.parse_video
    service.parse_video = lambda url: {
        "platform": "bilibili",
        "video_id": "BV1VerifyQuota",
        "title": "验证视频",
        "pages": [{"page": 1, "duration": 60}],
    }
    try:
        r = client.post("/api/convert/start",
                        json={"url": "https://www.bilibili.com/video/BV1VerifyQuota",
                              "pages": [1], "preset": ""},
                        headers={"X-Guest-Key": key, "X-Forwarded-For": ip})
    finally:
        service.parse_video = orig_parse
    detail = ""
    try:
        detail = r.json().get("detail", "")
    except Exception:
        detail = r.text
    check("用完后再提交转换 403", r.status_code == 403,
          f"status={r.status_code} body={r.text[:200]}")
    check("错误信息含「试用次数已用完」", "试用次数已用完" in detail, detail)
    check("未创建任务", _task_count_of(user_id) == 0,
          f"tasks={_task_count_of(user_id)}")
    row = _user_row(user_id)
    check("被拦后 quota_used 仍为 1", (row.quota_used or 0) == 1,
          f"quota_used={row.quota_used}")


# ---------- 3. 刷新不重置 ----------
def test_refresh_does_not_reset(key, ip, user_id):
    section("3. 同一 guest_key 连续 5 次「刷新」→ 同一行、额度不重置")
    before_rows = _count_guest_rows()
    ids = [service.get_or_create_guest(key, ip) for _ in range(5)]
    check("5 次都命中同一 user_id", all(i == user_id for i in ids), f"ids={ids}")
    rows = _guest_rows_of_key(key)
    check("同一 guest_key 仍只有 1 行", len(rows) == 1, f"rows={len(rows)}")
    check("游客总行数不变", _count_guest_rows() == before_rows,
          f"{before_rows} → {_count_guest_rows()}")
    row = rows[0] if rows else None
    check("quota_used 仍为 1（未重置）", row is not None and (row.quota_used or 0) == 1,
          f"quota_used={getattr(row, 'quota_used', None)}")
    check("quota_total 仍为 1", row is not None and row.quota_total == 1,
          f"quota_total={getattr(row, 'quota_total', None)}")
    r = _me(key, ip)
    body = r.json() if r.status_code == 200 else {}
    check("/api/me 仍 remaining=0", body.get("remaining") == 0, str(body))


# ---------- 4. 清掉浏览器标识 + 同 IP 上限 ----------
def test_clear_browser_and_ip_limit():
    section("4. 清标识后新 key 建新行，但同 IP 累计 6 次被 403")
    ip = "198.51.100.44"
    key_a = f"verify-clear-a-{uuid.uuid4().hex}"
    uid_a = service.get_or_create_guest(key_a, ip)
    row_a = _user_row(uid_a)
    check("同 IP 第 1 个新游客建号成功", row_a is not None)
    check("新游客 quota_total=1", row_a is not None and row_a.quota_total == 1,
          f"quota_total={getattr(row_a, 'quota_total', None)}")

    # 「清掉浏览器标识」= 换一个 guest_key，额度重新按 GUEST_QUOTA 发；IP 上限仍兜底
    key_b = f"verify-clear-b-{uuid.uuid4().hex}"
    uid_b = service.get_or_create_guest(key_b, ip)
    row_b = _user_row(uid_b)
    check("清标识后新 guest_key 建新行", uid_b != uid_a, f"{uid_a} vs {uid_b}")
    check("新行 quota_total=1", row_b is not None and row_b.quota_total == 1,
          f"quota_total={getattr(row_b, 'quota_total', None)}")

    # 造满 6 次同 IP 用量：2 个真实游客行 + 4 个 fixture，各 quota_used=1
    _set_quota(uid_a, used=1)
    _set_quota(uid_b, used=1)
    for i in range(4):
        _new_guest_row(f"verify-clear-shadow-{i}-{uuid.uuid4().hex}", ip,
                       quota_total=1, quota_used=1)
    used_sum = int(_scalar(
        "SELECT coalesce(sum(quota_used), 0) FROM users "
        "WHERE is_guest = TRUE AND ip = :ip", {"ip": ip}) or 0)
    check("同 IP 游客累计用量 = 6", used_sum == 6, f"sum={used_sum}")

    fresh_key = f"verify-clear-fresh-{uuid.uuid4().hex}"
    before_rows = _count_guest_rows()
    raised = None
    try:
        service.get_or_create_guest(fresh_key, ip)
    except service.ServiceError as e:
        raised = e
    check("同 IP 达 6 后新 key 被拦截", raised is not None,
          "未抛 ServiceError" if raised is None else "")
    if raised is not None:
        check("拦截状态码 403", raised.status_code == 403, f"status={raised.status_code}")
        check("错误信息含「当前网络的试用次数已用完」",
              "当前网络的试用次数已用完" in raised.message, raised.message)
    check("被拦的新 key 没有建行", _guest_row(fresh_key) is None)
    check("游客总行数未增加", _count_guest_rows() == before_rows,
          f"{before_rows} → {_count_guest_rows()}")

    # API 层同样 403（get_current_user 里就会拦）
    r = _me(fresh_key, ip)
    check("API 层同 IP 新 key 也 403", r.status_code == 403,
          f"status={r.status_code} body={r.text[:200]}")

    # 换 IP 仍可正常建号（IP 上限不是全局封禁）
    other_ip = "198.51.100.45"
    key_c = f"verify-clear-c-{uuid.uuid4().hex}"
    uid_c = service.get_or_create_guest(key_c, other_ip)
    row_c = _user_row(uid_c)
    check("换 IP 仍可建号", row_c is not None and row_c.quota_total == 1,
          f"quota_total={getattr(row_c, 'quota_total', None)}")


# ---------- 5. 迁移脚本 ----------
def test_migration():
    section("5. 迁移脚本 dry-run / --apply / 幂等")
    _reset_database()
    keys, useds = [], [0, 1, 2]
    for i, used in enumerate(useds):
        k = f"verify-migrate-{i}-{uuid.uuid4().hex}"
        keys.append(k)
        _new_guest_row(k, f"203.0.113.{10 + i}", quota_total=2, quota_used=used)
    login_id = _new_login_user("13800000002", quota_total=2)
    check("fixture：3 个 quota_total=2 游客 + 1 个登录用户",
          _count_guest_rows() == 3 and _user_row(login_id).is_guest is False)

    r = _run_migrate(apply=False)
    check("dry-run 退出码 0", r.returncode == 0, f"rc={r.returncode} stderr={r.stderr[-500:]}")
    check("dry-run 打印将影响 3 行", "将影响 3 行" in r.stdout, r.stdout[-800:])
    check("dry-run 标注 dry-run", "dry-run" in r.stdout)
    check("dry-run 不改库：游客 quota_total 仍全是 2",
          [g.quota_total for g in _guest_rows_of_key(keys[0])] == [2]
          and all(_guest_row(k).quota_total == 2 for k in keys),
          str([_guest_row(k).quota_total for k in keys]))
    check("dry-run 不改登录用户 quota_total", _user_row(login_id).quota_total == 2,
          f"quota_total={_user_row(login_id).quota_total}")

    r = _run_migrate(apply=True)
    check("--apply 退出码 0", r.returncode == 0, f"rc={r.returncode} stderr={r.stderr[-500:]}")
    check("--apply 实际更新 3 行", "实际更新 3 行" in r.stdout, r.stdout[-800:])
    check("迁移后游客 quota_total 全是 1",
          all(_guest_row(k).quota_total == 1 for k in keys),
          str([_guest_row(k).quota_total for k in keys]))
    check("迁移后 quota_used 原样保留 [0,1,2]",
          [_guest_row(k).quota_used for k in keys] == useds,
          str([_guest_row(k).quota_used for k in keys]))
    check("迁移后登录用户 quota_total 仍为 2",
          _user_row(login_id).quota_total == 2,
          f"quota_total={_user_row(login_id).quota_total}")
    check("迁移后登录用户 is_guest 仍为 False", _user_row(login_id).is_guest is False)
    remainings = [service.guest_quota_info(_guest_row(k).id)["remaining"] for k in keys]
    check("剩余次数自然变为 [1,0,0]", remainings == [1, 0, 0], str(remainings))

    r = _run_migrate(apply=True)
    check("第二次 --apply 退出码 0", r.returncode == 0,
          f"rc={r.returncode} stderr={r.stderr[-500:]}")
    check("第二次 --apply 影响 0 行（幂等）", "实际更新 0 行" in r.stdout, r.stdout[-800:])
    check("第二次 --apply 后库仍未变",
          all(_guest_row(k).quota_total == 1 for k in keys)
          and _user_row(login_id).quota_total == 2)


# ---------- 6. 语法检查 ----------
def test_compile():
    section("6. 语法检查")
    r = subprocess.run([sys.executable, "-m", "py_compile", "main.py", "service.py", "db.py",
                        "scripts/dev/migrate_guest_quota_20261118.py"],
                       cwd=ROOT, capture_output=True, text=True)
    check("py_compile main.py service.py db.py + 迁移脚本", r.returncode == 0,
          (r.stderr or r.stdout)[-500:])
    r = subprocess.run(["node", "--check", "static/app.js"], cwd=ROOT,
                       capture_output=True, text=True)
    check("node --check static/app.js", r.returncode == 0, (r.stderr or r.stdout)[-500:])


def main_run():
    _reset_database()
    test_constants_and_copy()
    key, ip, user_id = test_new_guest()
    test_consume_and_block(key, ip, user_id)
    test_refresh_does_not_reset(key, ip, user_id)
    test_clear_browser_and_ip_limit()
    test_migration()
    test_compile()

    passed = TOTAL - len(FAILS)
    print(f"\n=== 汇总：{passed}/{TOTAL} 通过，失败 {len(FAILS)} ===", flush=True)
    if FAILS:
        for name in FAILS:
            print(f"  [FAILED] {name}", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main_run())
