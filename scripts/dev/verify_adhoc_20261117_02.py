#!/usr/bin/env python3
"""ADHOC-20261117-02-E1 后端改动验证：埋点白名单 / 订单过期 / 内部账号口径。

只允许在本地测试库上跑（库名必须含 test）：脚本会 DROP 再重建本项目的表。
用法：
    createdb video_note_test_adhoc 2>/dev/null || true
    export DATABASE_URL='postgresql+psycopg2://a1-6@localhost:5432/video_note_test_adhoc'
    export OPENAI_API_KEY=dummy DEEPSEEK_API_KEY=dummy
    .venv/bin/python scripts/dev/verify_adhoc_20261117_02.py

覆盖：
1. /api/event 类型白名单（合法入库、未知/服务端专属类型拒绝且不入库）
2. 服务端 task_created 只在新建任务时记一次（缓存命中不记）
3. first_complete 同一用户两个任务完成只记一条
4. recharge_paid 只记支付宝回调（manual 不记、重复回调不重复记）
5. pending 订单过期清理（幂等、接口返回 expired、三个调用点）
6. is_internal 默认 false / 管理端可改 / stats 的 *_external 指标联动
"""
import os
import sys
import tempfile
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

# 仅为了让 import 通过，脚本不会真的调模型
os.environ.setdefault("OPENAI_API_KEY", "dummy")
os.environ.setdefault("DEEPSEEK_API_KEY", "dummy")
# 避免本机 shell 里遗留的充值白名单/支付宝配置影响验证
os.environ["RECHARGE_WHITELIST"] = ""

if not os.getenv("DATABASE_URL"):
    raise SystemExit("请先 export DATABASE_URL=... 指向本地测试库")

import db  # noqa: E402

DB_NAME = db.engine.url.database or ""
if "test" not in DB_NAME.lower():
    raise SystemExit(f"拒绝执行：当前库 {DB_NAME!r} 不像测试库（库名需包含 test）")


def _reset_database():
    """重建所有表，保证脚本可反复执行。"""
    print(f"[准备] 测试库 host={db.engine.url.host} db={DB_NAME}，先 DROP 再 CREATE")
    db.Base.metadata.drop_all(db.engine)
    db.init_db()
    print("[准备] 建表完成")


_reset_database()

import main  # noqa: E402
import payment  # noqa: E402
import service  # noqa: E402
import stats  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

# 本机 macOS 没有部署环境的 /data，看板系统指标会抛异常；只跳过这一段，不影响被测指标
stats._system = lambda: {}
client = TestClient(main.app)

FAILS = []
TOTAL = 0


def check(name, cond, detail=""):
    """记录一条检查结果，失败不中断（便于一次看到所有问题）。"""
    global TOTAL
    TOTAL += 1
    status = "PASS" if cond else "FAIL"
    suffix = f"  ({detail})" if detail else ""
    print(f"[{status}] {name}{suffix}")
    if not cond:
        FAILS.append(name)


# ---------- 测试数据构造 ----------
def make_user(phone, *, is_internal=False, balance=0.0, free_quota=0):
    """建一个登录用户（非游客），返回 id。"""
    session = db.get_session()
    try:
        user = db.User(phone=phone, balance=balance, created_at=time.time(),
                       bili_cookie="", guest_key=None, ip=None, is_guest=False,
                       quota_used=0, quota_total=2, free_quota=free_quota,
                       is_internal=is_internal)
        session.add(user)
        session.commit()
        return user.id
    finally:
        session.close()


def get_user(user_id):
    """读用户的关键字段（新 session，避免拿到缓存对象）。"""
    session = db.get_session()
    try:
        user = session.get(db.User, user_id)
        if not user:
            return None
        return {"id": user.id, "phone": user.phone, "balance": user.balance,
                "is_internal": bool(user.is_internal)}
    finally:
        session.close()


def make_task(user_id, *, status="running", bvid="", result_file=""):
    """直接建一条任务记录，返回 task_id。"""
    now = time.time()
    session = db.get_session()
    try:
        task = db.Task(user_id=user_id, title="验证任务", status=status, message="",
                       result_file=result_file, cost=0.0, created_at=now, updated_at=now,
                       platform="bilibili", bvid=bvid, page_key="1",
                       prompt_hash="verify-hash", preset_name="")
        session.add(task)
        session.commit()
        return task.id
    finally:
        session.close()


def set_task_status(task_id, status, result_file=None):
    """把任务状态改成指定值（模拟转换线程完成）。"""
    session = db.get_session()
    try:
        task = session.get(db.Task, task_id)
        task.status = status
        task.updated_at = time.time()
        if result_file is not None:
            task.result_file = result_file
        session.commit()
    finally:
        session.close()


def make_order(user_id, *, amount=10.0, status="pending", expire_delta=None,
               provider="manual"):
    """建一条订单；expire_delta 为相对现在的秒数（负数=已过期）。"""
    now = time.time()
    session = db.get_session()
    try:
        order = db.Order(
            user_id=user_id, amount=amount, status=status, provider=provider,
            out_trade_no=f"VNTEST{int(now * 1000)}{uuid.uuid4().hex[:6].upper()}",
            transaction_id="", pay_url="", created_at=now,
            paid_at=(now if status == "paid" else None),
            expire_at=(now + expire_delta if expire_delta is not None else None),
        )
        session.add(order)
        session.commit()
        return {"id": order.id, "out_trade_no": order.out_trade_no}
    finally:
        session.close()


def order_status_db(order_id):
    """读订单当前状态。"""
    session = db.get_session()
    try:
        order = session.get(db.Order, order_id)
        return order.status
    finally:
        session.close()


def add_billing(user_id, amount, billing_type):
    """补一条流水（验证收入口径用）。"""
    session = db.get_session()
    try:
        session.add(db.Billing(user_id=user_id, amount=amount, type=billing_type,
                               created_at=time.time()))
        session.commit()
    finally:
        session.close()


def event_count(user_id, event_type):
    """某用户某类型的事件条数。"""
    session = db.get_session()
    try:
        return (session.query(db.Event)
                .filter(db.Event.user_id == user_id, db.Event.type == event_type)
                .count())
    finally:
        session.close()


# ========================================================================
# 1. 事件白名单
# ========================================================================
print("\n=== 1. /api/event 类型白名单 ===")
u1 = make_user("13800000001")
check("is_internal 默认 false", get_user(u1)["is_internal"] is False)

for event_type in ("page_view", "submit_click", "parse_success", "recharge_order_created"):
    body = service.track_event(u1, event_type)
    check(f"合法类型 {event_type} 入库",
          body == {"ok": True} and event_count(u1, event_type) == 1,
          f"resp={body}")

body = service.track_event(u1, "recharge_click")
check("老前端 recharge_click 仍兼容",
      body == {"ok": True} and event_count(u1, "recharge_click") == 1,
      f"resp={body}")

body = service.track_event(u1, "evil_event")
check("未知类型返回 unknown_type 且不入库",
      body == {"ok": False, "reason": "unknown_type"}
      and event_count(u1, "evil_event") == 0,
      f"resp={body}")

for event_type in ("task_created", "first_complete", "recharge_paid"):
    body = service.track_event(u1, event_type)
    check(f"前端伪造服务端事件 {event_type} 被拒且不入库",
          body.get("ok") is False and event_count(u1, event_type) == 0,
          f"resp={body}")

token1 = service.create_session(u1)
auth1 = {"Authorization": f"Bearer {token1}"}

resp = client.post("/api/event", json={"type": "recharge_click"}, headers=auth1)
check("API 合法事件 200 + ok=true",
      resp.status_code == 200 and resp.json() == {"ok": True}
      and event_count(u1, "recharge_click") == 2,
      f"{resp.status_code} {resp.text}")

resp = client.post("/api/event", json={"type": "unknown_type"}, headers=auth1)
check("API 未知类型 200 + ok=false 且不入库",
      resp.status_code == 200
      and resp.json() == {"ok": False, "reason": "unknown_type"}
      and event_count(u1, "unknown_type") == 0,
      f"{resp.status_code} {resp.text}")

for event_type in ("task_created", "first_complete", "recharge_paid"):
    resp = client.post("/api/event", json={"type": event_type}, headers=auth1)
    check(f"API 伪造 {event_type} 被拒且不入库",
          resp.status_code == 200 and resp.json().get("ok") is False
          and event_count(u1, event_type) == 0,
          f"{resp.status_code} {resp.text}")

# 游客态：前端走 X-Guest-Key（get_current_user 已支持），埋点白名单必须同样放行
guest_key = f"verify-guest-{uuid.uuid4().hex}"
guest_id = service.get_or_create_guest(guest_key, "127.0.0.1")
guest_headers = {"X-Guest-Key": guest_key}
for event_type in ("page_view", "submit_click", "parse_success"):
    resp = client.post("/api/event", json={"type": event_type}, headers=guest_headers)
    check(f"游客 X-Guest-Key 上报 {event_type} 放行",
          resp.status_code == 200 and resp.json() == {"ok": True}
          and event_count(guest_id, event_type) == 1,
          f"{resp.status_code} {resp.text}")
resp = client.post("/api/event", json={"type": "recharge_order_created"},
                   headers=guest_headers)
check("游客可上报 recharge_order_created",
      resp.status_code == 200 and resp.json() == {"ok": True}
      and event_count(guest_id, "recharge_order_created") == 1,
      f"{resp.status_code} {resp.text}")
resp = client.post("/api/event", json={"type": "task_created"},
                   headers=guest_headers)
check("游客伪造 task_created 同样被拒",
      resp.status_code == 200 and resp.json().get("ok") is False
      and event_count(guest_id, "task_created") == 0,
      f"{resp.status_code} {resp.text}")

# ========================================================================
# 2. 服务端 task_created：新建记一次，缓存命中不记
# ========================================================================
print("\n=== 2. task_created 只在新建任务时记一次 ===")
u_task = make_user("13800000002", free_quota=1)
tmp_file = tempfile.NamedTemporaryFile(suffix=".md", delete=False)
tmp_file.write(b"# verify\n")
tmp_file.close()

original_parse = service.parse_video
original_run = service._run_task


def fake_parse(url):
    """假解析：不联网，返回固定分P。"""
    return {"platform": "bilibili", "video_id": "BV1VERIFY001",
            "title": "验证视频", "pages": [{"page": 1, "duration": 60}]}


service.parse_video = fake_parse
service._run_task = lambda *args, **kwargs: None  # 后台线程不真正跑转换
try:
    task_id, cached = service.start_conversion(
        "https://www.bilibili.com/video/BV1VERIFY001", [1], "", u_task)
    check("start_conversion 新建任务",
          bool(task_id) and cached is False, f"task_id={task_id} cached={cached}")
    check("新建任务记 1 条 task_created",
          event_count(u_task, "task_created") == 1,
          f"count={event_count(u_task, 'task_created')}")

    # 模拟任务跑完：状态改完成并落一个真实存在的产物文件
    service._update_task(task_id, status="completed", message="done",
                         result_file=tmp_file.name)

    task_id2, cached2 = service.start_conversion(
        "https://www.bilibili.com/video/BV1VERIFY001", [1], "", u_task)
    check("缓存命中返回 (None, True) 且不新建任务",
          task_id2 is None and cached2 is True, f"task_id2={task_id2}")
    check("缓存命中不重复记 task_created",
          event_count(u_task, "task_created") == 1,
          f"count={event_count(u_task, 'task_created')}")

    session = db.get_session()
    try:
        task_total = (session.query(db.Task)
                      .filter(db.Task.user_id == u_task).count())
    finally:
        session.close()
    check("缓存命中没有新增任务记录", task_total == 1, f"tasks={task_total}")
finally:
    service.parse_video = original_parse
    service._run_task = original_run
    os.unlink(tmp_file.name)

# ========================================================================
# 3. first_complete 只记一次
# ========================================================================
print("\n=== 3. first_complete 同一用户两个任务完成只记一条 ===")
u_fc = make_user("13800000003")
fc_task1 = make_task(u_fc, bvid="BV1FC00001")
fc_task2 = make_task(u_fc, bvid="BV1FC00002")

set_task_status(fc_task1, "completed")
first_hit = service.record_first_complete(u_fc, fc_task1)
check("第一个任务完成记 1 条 first_complete",
      first_hit is True and event_count(u_fc, "first_complete") == 1,
      f"return={first_hit}")

set_task_status(fc_task2, "completed")
second_hit = service.record_first_complete(u_fc, fc_task2)
check("第二个任务完成不再记",
      second_hit is False and event_count(u_fc, "first_complete") == 1,
      f"return={second_hit} count={event_count(u_fc, 'first_complete')}")

repeat_hit = service.record_first_complete(u_fc, fc_task1)
check("重复调用不重复记",
      repeat_hit is False and event_count(u_fc, "first_complete") == 1,
      f"return={repeat_hit}")

# ========================================================================
# 4. recharge_paid 只记支付宝真实回调
# ========================================================================
print("\n=== 4. recharge_paid 只记支付宝回调 ===")
manual_order = make_order(u1, amount=1.0)
manual_ok = payment.mark_paid(manual_order["out_trade_no"], "MANUAL-VERIFY", provider="manual")
check("manual 模拟支付不记 recharge_paid",
      manual_ok is True and event_count(u1, "recharge_paid") == 0,
      f"mark_paid={manual_ok} count={event_count(u1, 'recharge_paid')}")

alipay_order = make_order(u1, amount=2.0)
alipay_ok = payment.mark_paid(alipay_order["out_trade_no"], "ALIPAY-VERIFY", provider="alipay")
check("alipay 回调到账记 1 条 recharge_paid",
      alipay_ok is True and event_count(u1, "recharge_paid") == 1,
      f"mark_paid={alipay_ok} count={event_count(u1, 'recharge_paid')}")

dup_ok = payment.mark_paid(alipay_order["out_trade_no"], "ALIPAY-VERIFY", provider="alipay")
check("重复回调不重复记 recharge_paid",
      dup_ok is False and event_count(u1, "recharge_paid") == 1,
      f"mark_paid={dup_ok} count={event_count(u1, 'recharge_paid')}")

# ========================================================================
# 5. pending 订单过期
# ========================================================================
print("\n=== 5. pending 订单过期清理 ===")
u_ord = make_user("13800000004")
token_ord = service.create_session(u_ord)
auth_ord = {"Authorization": f"Bearer {token_ord}"}

stale_order = make_order(u_ord, expire_delta=-100)
fresh_order = make_order(u_ord, expire_delta=3600)
paid_order = make_order(u_ord, status="paid", expire_delta=-100)

expired_ids = payment.expire_stale_orders(u_ord)
check("清理只命中已过期的 pending 订单",
      expired_ids == [stale_order["id"]]
      and order_status_db(stale_order["id"]) == "expired"
      and order_status_db(fresh_order["id"]) == "pending"
      and order_status_db(paid_order["id"]) == "paid",
      f"ids={expired_ids} stale={order_status_db(stale_order['id'])} "
      f"fresh={order_status_db(fresh_order['id'])} paid={order_status_db(paid_order['id'])}")

check("重复清理幂等（第二次返回空）",
      payment.expire_stale_orders(u_ord) == [])

check("GET /api/recharge/order 对过期订单返回 expired",
      service.order_status(u_ord, stale_order["id"])["status"] == "expired")

resp = client.get(f"/api/recharge/order/{stale_order['id']}", headers=auth_ord)
check("API 查询过期订单 200 + status=expired",
      resp.status_code == 200 and resp.json().get("status") == "expired",
      f"{resp.status_code} {resp.text}")

resp = client.get(f"/api/recharge/order/{fresh_order['id']}", headers=auth_ord)
check("API 查询未过期订单仍为 pending",
      resp.status_code == 200 and resp.json().get("status") == "pending",
      f"{resp.status_code} {resp.text}")

# 前端 2 秒轮询的关键路径：不预先手动清理，直接查过期订单，order_status 自己扫
poll_stale = make_order(u_ord, expire_delta=-5)
resp = client.get(f"/api/recharge/order/{poll_stale['id']}", headers=auth_ord)
check("轮询接口自身清理过期订单（不依赖调用方先清理）",
      resp.status_code == 200 and resp.json().get("status") == "expired"
      and order_status_db(poll_stale["id"]) == "expired",
      f"{resp.status_code} {resp.text} db={order_status_db(poll_stale['id'])}")

# 调用点①：创建新订单前先清理该用户的旧 pending
stale_before_create = make_order(u_ord, expire_delta=-50)
original_alipay_configured = payment.alipay_configured
payment.alipay_configured = lambda: False  # 验证不依赖本机支付宝配置
try:
    new_order = service.create_recharge_order(10.0, u_ord)
finally:
    payment.alipay_configured = original_alipay_configured
check("下单前清理该用户过期订单（创建新订单成功）",
      order_status_db(stale_before_create["id"]) == "expired"
      and order_status_db(new_order["order_id"]) == "pending",
      f"old={order_status_db(stale_before_create['id'])} "
      f"new={order_status_db(new_order['order_id'])}")

# ========================================================================
# 6. is_internal + stats 对外口径
# ========================================================================
print("\n=== 6. is_internal 与统计口径 ===")
admin_headers = {"X-Admin-Password": main.ADMIN_PASSWORD}

resp = client.post(f"/api/admin/table/users/{u1}",
                   json={"updates": {"is_internal": True}}, headers=admin_headers)
check("管理端 update 接口可把 is_internal 改为 true",
      resp.status_code == 200 and get_user(u1)["is_internal"] is True,
      f"{resp.status_code} {resp.text}")

resp = client.post(f"/api/admin/table/users/{u1}",
                   json={"updates": {"is_internal": False}}, headers=admin_headers)
check("管理端 update 接口可把 is_internal 改回 false",
      resp.status_code == 200 and get_user(u1)["is_internal"] is False,
      f"{resp.status_code} {resp.text}")

# 内部账号：一条 completed 任务 + 消费/充值流水
u_int = make_user("13800000005", is_internal=True, balance=20.0)
int_task = make_task(u_int, bvid="BV1INT00001")
set_task_status(int_task, "completed")

# 外部账号流水 + 活跃事件
add_billing(u1, -5.0, "consume")
add_billing(u_int, -3.0, "consume")
add_billing(u_int, 20.0, "recharge")
service.track_event(u_ord, "page_view")

# 调用点③：看板入口全局清理过期订单
stale_before_stats = make_order(u_ord, expire_delta=-10)
stats_data = stats.get_admin_stats()
check("看板入口全局清理过期订单",
      order_status_db(stale_before_stats["id"]) == "expired",
      f"status={order_status_db(stale_before_stats['id'])}")

overview = stats_data["overview"]
tasks_stats = stats_data["tasks"]

# 数据明细：6 个用户（u1/u_task/u_fc/u_ord 外部登录用户 + 游客 1 个 + u_int 内部）
# 任务 4 条（u_task 1 + u_fc 2 + u_int 1 completed）；流水见上
check("users_total 含内部账号与游客", overview["users_total"] == 6,
      f"got={overview['users_total']}")
check("users_total_external 剔除内部账号", overview["users_total_external"] == 5,
      f"got={overview['users_total_external']}")
check("users_today / users_today_external",
      overview["users_today"] == 6 and overview["users_today_external"] == 5,
      f"got={overview['users_today']}/{overview['users_today_external']}")
check("DAU/活跃 全部与对外口径",
      overview["active_users_today"] == 6
      and overview["active_users_today_external"] == 5,
      f"got={overview['active_users_today']}/{overview['active_users_today_external']}")
check("收入 revenue_total / revenue_total_external",
      overview["revenue_total"] == 8.0
      and overview["revenue_total_external"] == 5.0,
      f"got={overview['revenue_total']}/{overview['revenue_total_external']}")
check("充值 recharge_total / recharge_total_external",
      overview["recharge_total"] == 23.0
      and overview["recharge_total_external"] == 3.0,
      f"got={overview['recharge_total']}/{overview['recharge_total_external']}")
check("余额 balance_total / balance_total_external",
      overview["balance_total"] == 23.0
      and overview["balance_total_external"] == 3.0,
      f"got={overview['balance_total']}/{overview['balance_total_external']}")
check("任务数 total / total_external",
      tasks_stats["total"] == 4 and tasks_stats["total_external"] == 3,
      f"got={tasks_stats['total']}/{tasks_stats['total_external']}")
check("完成任务数 completed / completed_external",
      tasks_stats["status"]["completed"] == 4
      and tasks_stats["completed_external"] == 3,
      f"got={tasks_stats['status']['completed']}/{tasks_stats['completed_external']}")

resp = client.get("/api/admin/stats", headers=admin_headers)
check("GET /api/admin/stats 200 且返回 *_external 字段",
      resp.status_code == 200
      and "users_total_external" in resp.json().get("overview", {})
      and "completed_external" in resp.json().get("tasks", {}),
      f"{resp.status_code}")

users_table = stats.get_table("users")
check("users 表查看器返回 is_internal 字段",
      bool(users_table["rows"]) and all("is_internal" in row for row in users_table["rows"]))

# ========================================================================
print(f"\n=== 结果：{TOTAL - len(FAILS)}/{TOTAL} 项通过，{len(FAILS)} 项失败 ===")
if FAILS:
    for name in FAILS:
        print(f"  - FAIL: {name}")
    sys.exit(1)
print("全部检查通过 ✅")
