#!/usr/bin/env python3
"""ADHOC-20261130-03-E1：管理看板权限收紧 + 手机号脱敏 + full_phone 审计验证。

用法（仓库根目录）：

    .venv/bin/python scripts/dev/verify_admin_viewer_scope.py

环境隔离（全部假值，不读 .env / 不连生产库）：
  - DATABASE_URL → 一次性 sqlite 临时库；
  - ADMIN_PASSWORD / VIEWER_PASSWORD 用假测试值；
  - key 全部 dummy。

覆盖：
1. 未配置 VIEWER_PASSWORD：/api/admin/viewer-login + 管理员密码 → 403「访客模式未启用」，
   无密码 → 401，访客密码 → 401（只有管理员能取访客密码）；
2. 配置 VIEWER_PASSWORD（monkeypatch main.VIEWER_PASSWORD）后：管理员密码 → 200 且返回
   访客密码；无密码 → 401，访客密码 → 403（有效凭证但权限不够）；
3. viewer 角色：users / sms_codes / orders 明细表 403、recharge-whitelist / blacklist 403、
   stats 200 且返回体无手机号 / 订单号 / 验证码；viewer 带 full_phone → 403；
4. admin 角色：表格默认脱敏（11 位 138****1234 / 非 11 位通用规则 / 不足 7 位 **** /
   游客 NULL 原样），tasks / billing / orders / events / feedback / sms_codes 均脱敏；
   full_phone=true 返回完整号码，stdout 有 [ADMIN-AUDIT] 且日志不含手机号；
   正常脱敏访问不写该审计日志；
5. 回归 sanity：/api/admin/role 语义未变（admin / viewer），写接口仍是 check_admin。

本机没有容器里的 /data 挂载，测试里把 stats.psutil.disk_usage 的 "/data" 映射到根盘，
仅为了让 /api/admin/stats 真实跑通（与鉴权 / 脱敏断言无关，生产容器不受影响）。
"""
import contextlib
import io
import os
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

ADMIN_PW = "TestAdmin-8x"        # 假值：>= 8 位且不是 admin123
VIEWER_PW = "TestViewer-9y"      # 假值
WRONG_PW = "Wrong-Secret-987"    # 假值

USER_PHONE = "13812341234"       # 11 位：期望 138****1234
GENERIC_PHONE = "1234567890"     # 10 位（非 11 位）：期望 123****90
SHORT_PHONE = "12345"            # 不足 7 位：期望 ****
SMS_CODE = "654321"              # 假验证码（仅 admin 表可见）
ORDER_NO = "TEST-ORD-20261130-01"  # 假订单号（不应出现在 stats）
WRONG_TABLE = "nope"

TMPDIR = Path(tempfile.mkdtemp(prefix="vn-scope-"))

# 环境变量必须在 import main 之前就位（main 顶层会读 ADMIN_PASSWORD 并初始化 DB）。
# VIEWER_PASSWORD 先置空，第 1 节验证「未配置」，第 2 节起用 monkeypatch 打开。
for _name in ("ADMIN_PASSWORD", "VIEWER_PASSWORD", "DATABASE_URL"):
    os.environ.pop(_name, None)
os.environ.update({
    "DATABASE_URL": f"sqlite:///{TMPDIR / 'verify.db'}",
    "ADMIN_PASSWORD": ADMIN_PW,
    "VIEWER_PASSWORD": "",
    "DATA_DIR": str(TMPDIR / "data"),
    "OPENAI_API_KEY": "dummy-openai-key",
    "DEEPSEEK_API_KEY": "dummy-deepseek-key",
    "DASHSCOPE_API_KEY": "dummy-dashscope-key",
    "RECHARGE_WHITELIST": "",
    "COOKIE_ALERT_PHONE": "",
})

from fastapi.testclient import TestClient  # noqa: E402
import db  # noqa: E402
import main  # noqa: E402
import stats  # noqa: E402

# 本机无 /data（容器挂载卷）；仅测试时把 /data 映射到根盘，让 stats 真实返回。
_REAL_DISK_USAGE = stats.psutil.disk_usage
stats.psutil.disk_usage = lambda path: _REAL_DISK_USAGE("/" if path == "/data" else path)

FAILS = []
TOTAL = 0

# 每个客户端用不同来源 IP：既能断言审计日志里的 ip=，也避免限流计数互相干扰。
def _client(ip):
    return TestClient(main.app, client=(ip, 50000))


admin_client = _client("203.0.113.11")
viewer_client = _client("203.0.113.12")
anon_client = _client("203.0.113.10")
audit_client = _client("198.51.100.77")
nginx_client = _client("172.18.0.1")        # 可信反代（docker 网桥）
direct_client = _client("58.100.160.215")   # 公网直连（XFF 不可信）


def check(name, cond, detail=""):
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


def reset_state():
    with main._login_fail_lock:
        main._login_failures.clear()


def get(cl, path, password):
    headers = {} if password is None else {"x-admin-password": password}
    return cl.get(path, headers=headers)


def capture(fn):
    """执行请求并返回 (response, 捕获的 stdout)，用于断言审计日志。"""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        resp = fn()
    return resp, buf.getvalue()


def phones_of(resp):
    return [row.get("phone") for row in resp.json()["rows"]]


def seed():
    """构造覆盖 7 张含手机号表的假数据（手机号/验证码/订单号全是假值）。"""
    session = db.get_session()
    now = time.time()
    try:
        u1 = db.User(phone=USER_PHONE, balance=12.5, created_at=now)
        u2 = db.User(phone=GENERIC_PHONE, balance=0.0, created_at=now)
        u3 = db.User(phone=SHORT_PHONE, balance=0.0, created_at=now)
        u4 = db.User(phone=None, guest_key="test-guest-key", is_guest=True, created_at=now)
        session.add_all([u1, u2, u3, u4])
        session.flush()
        session.add(db.Task(user_id=u1.id, title="脱敏测试任务", status="completed",
                            cost=0.01, created_at=now, updated_at=now,
                            bvid="BV1TEST00001", preset_name="测试标签"))
        session.add(db.Billing(user_id=u1.id, amount=-0.01, type="consume", created_at=now))
        session.add(db.Order(user_id=u1.id, amount=9.9, status="paid", provider="test",
                             out_trade_no=ORDER_NO, created_at=now, paid_at=now))
        session.add(db.Event(user_id=u1.id, type="recharge_click", created_at=now))
        session.add(db.SmsCode(phone=USER_PHONE, code=SMS_CODE,
                               expires_at=now + 300, used=False, created_at=now))
        session.add(db.Feedback(user_id=u1.id, category="问题反馈",
                                content="测试反馈内容", created_at=now))
        session.add(db.RechargeWhitelist(phone=USER_PHONE, created_at=now))
        session.add(db.RechargeBlacklist(phone=GENERIC_PHONE, created_at=now))
        session.commit()
    finally:
        session.close()


def main_() -> int:
    seed()
    print(f"测试库：{TMPDIR / 'verify.db'}")
    print("ADMIN_PASSWORD / VIEWER_PASSWORD 均为假值；VIEWER_PASSWORD 初始为空（未启用）")

    section("0. 单元：stats.mask_phone 脱敏规则")
    check("11 位保留前 3 后 4 → 138****1234", stats.mask_phone(USER_PHONE) == "138****1234",
          f"actual={stats.mask_phone(USER_PHONE)!r}")
    check("非 11 位（10 位）保留首 3 末 2 → 123****90", stats.mask_phone(GENERIC_PHONE) == "123****90",
          f"actual={stats.mask_phone(GENERIC_PHONE)!r}")
    check("7 位边界保留首 3 末 2 → 123****67", stats.mask_phone("1234567") == "123****67",
          f"actual={stats.mask_phone('1234567')!r}")
    check("不足 7 位整体 **** → ****", stats.mask_phone(SHORT_PHONE) == "****",
          f"actual={stats.mask_phone(SHORT_PHONE)!r}")
    check("None 原样返回（游客无手机号）", stats.mask_phone(None) is None)
    check("空串原样返回", stats.mask_phone("") == "")

    try:
        section("1. 未配置 VIEWER_PASSWORD：viewer-login 需管理员且报「未启用」")
        main.VIEWER_PASSWORD = ""
        reset_state()
        r = get(anon_client, "/api/admin/viewer-login", None)
        check("无密码 → 401", r.status_code == 401, f"status={r.status_code} body={r.text}")
        r = get(anon_client, "/api/admin/viewer-login", VIEWER_PW)
        # 访客模式未启用时，访客密码不是有效凭证，按错误密码处理 → 401
        check("访客密码 → 401（未启用时它不是有效凭证）", r.status_code == 401,
              f"status={r.status_code} body={r.text}")
        r = get(anon_client, "/api/admin/viewer-login", ADMIN_PW)
        check(
            "管理员密码 → 403 且 detail=访客模式未启用",
            r.status_code == 403 and r.json().get("detail") == "访客模式未启用",
            f"status={r.status_code} body={r.text}",
        )

        section("2. 配置 VIEWER_PASSWORD 后：viewer-login 返回访客密码（仅管理员）")
        main.VIEWER_PASSWORD = VIEWER_PW
        reset_state()
        r = get(admin_client, "/api/admin/viewer-login", ADMIN_PW)
        check("管理员密码 → 200", r.status_code == 200, f"status={r.status_code} body={r.text}")
        check("响应返回访客密码", r.status_code == 200 and r.json().get("password") == VIEWER_PW,
              f"body={r.text}")
        r = get(anon_client, "/api/admin/viewer-login", None)
        check("无密码 → 401", r.status_code == 401, f"status={r.status_code} body={r.text}")
        r = get(viewer_client, "/api/admin/viewer-login", VIEWER_PW)
        check("访客密码 → 403（不能自我复制访客凭证）", r.status_code == 403,
              f"status={r.status_code} body={r.text}")

        section("3. viewer 角色：明细表 / 名单一律 403，只保留聚合 stats")
        reset_state()
        r = get(viewer_client, "/api/admin/table/users", VIEWER_PW)
        check(
            "table/users → 403 detail=数据表仅管理员可查看",
            r.status_code == 403 and r.json().get("detail") == "数据表仅管理员可查看",
            f"status={r.status_code} body={r.text}",
        )
        r = get(viewer_client, "/api/admin/table/sms_codes", VIEWER_PW)
        check("table/sms_codes → 403", r.status_code == 403, f"status={r.status_code} body={r.text}")
        r = get(viewer_client, "/api/admin/table/orders", VIEWER_PW)
        check("table/orders → 403", r.status_code == 403, f"status={r.status_code} body={r.text}")
        r = get(viewer_client, "/api/admin/recharge-whitelist", VIEWER_PW)
        check("recharge-whitelist → 403", r.status_code == 403, f"status={r.status_code} body={r.text}")
        r = get(viewer_client, "/api/admin/recharge-blacklist", VIEWER_PW)
        check("recharge-blacklist → 403", r.status_code == 403, f"status={r.status_code} body={r.text}")

        r = get(viewer_client, "/api/admin/stats", VIEWER_PW)
        check("stats → 200（viewer 唯一保留入口）", r.status_code == 200,
              f"status={r.status_code} body={r.text[:200]}")
        text = r.text
        check("stats 不含 11 位手机号", USER_PHONE not in text and not re.search(r"\d{11}", text),
              "found 11-digit run" if re.search(r"\d{11}", text) else "")
        check("stats 不含订单号", ORDER_NO not in text)
        check("stats 不含验证码", SMS_CODE not in text)

        r, out = capture(lambda: get(viewer_client, "/api/admin/table/users?full_phone=true", VIEWER_PW))
        check(
            "viewer + full_phone=true → 403 且 detail 含「仅管理员」",
            r.status_code == 403 and "仅管理员" in r.json().get("detail", ""),
            f"status={r.status_code} body={r.text}",
        )
        check("被拒绝的 full_phone 请求不写审计日志", "[ADMIN-AUDIT] full_phone" not in out,
              f"stdout={out.strip()!r}")

        section("4. admin 角色：表格默认脱敏 / full_phone 完整 + 审计")
        reset_state()
        r, out = capture(lambda: get(admin_client, "/api/admin/table/users?page=1&page_size=50", ADMIN_PW))
        check("admin table/users → 200", r.status_code == 200, f"status={r.status_code} body={r.text[:200]}")
        phones = phones_of(r)
        check("users 默认脱敏 → 含 138****1234", "138****1234" in phones, f"phones={phones}")
        check("users 响应不含原始 11 位手机号", USER_PHONE not in r.text)
        check("非 11 位号码按通用规则脱敏 → 123****90", "123****90" in phones, f"phones={phones}")
        check("不足 7 位号码整体 ****", "****" in phones, f"phones={phones}")
        check("游客 phone=NULL 不被改成字符串", None in phones, f"phones={phones}")
        check("正常脱敏访问不写 full_phone 审计日志", "[ADMIN-AUDIT] full_phone" not in out,
              f"stdout={out.strip()!r}")

        r, out = capture(lambda: get(audit_client, "/api/admin/table/users?full_phone=true&page_size=50", ADMIN_PW))
        phones = phones_of(r)
        check("admin full_phone=true → 200 且 phone 完整", r.status_code == 200 and USER_PHONE in phones,
              f"status={r.status_code} phones={phones}")
        check("审计日志出现 [ADMIN-AUDIT] full_phone table=users",
              "[ADMIN-AUDIT] full_phone table=users" in out, f"stdout={out.strip()!r}")
        check("审计日志含来源 IP（可信代理逻辑取到的 peer）", "ip=198.51.100.77" in out,
              f"stdout={out.strip()!r}")
        check("审计日志含 role=admin", "role=admin" in out, f"stdout={out.strip()!r}")
        check("审计日志时间戳是 ISO8601（…Z）",
              bool(re.search(r"at=\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", out)), f"stdout={out.strip()!r}")
        check("审计日志不含任何手机号", USER_PHONE not in out and "138****1234" not in out,
              f"stdout={out.strip()!r}")

        r, out = capture(lambda: get(audit_client, "/api/admin/table/tasks?full_phone=true", ADMIN_PW))
        check("tasks full_phone=true → phone 完整", r.status_code == 200 and USER_PHONE in phones_of(r),
              f"status={r.status_code} phones={phones_of(r)}")
        check("tasks 也写审计日志（table=tasks）", "[ADMIN-AUDIT] full_phone table=tasks" in out,
              f"stdout={out.strip()!r}")

        # 审计 IP 复用 main._client_ip 的可信代理逻辑：可信 nginx peer 采信 XFF 最后一段，
        # 公网直连伪造的 XFF 必须忽略（与限流同一套取 IP 规则）。
        r, out = capture(lambda: nginx_client.get(
            "/api/admin/table/users?full_phone=true",
            headers={"x-admin-password": ADMIN_PW, "x-forwarded-for": "1.2.3.4, 5.6.7.8"},
        ))
        check("审计 IP 走可信代理解析 → ip=5.6.7.8（XFF 最后一段）", "ip=5.6.7.8" in out,
              f"status={r.status_code} stdout={out.strip()!r}")
        r, out = capture(lambda: direct_client.get(
            "/api/admin/table/users?full_phone=true",
            headers={"x-admin-password": ADMIN_PW, "x-forwarded-for": "9.9.9.9"},
        ))
        check("公网直连伪造 XFF 不被采信 → 审计 IP 仍是 peer 58.100.160.215",
              "ip=58.100.160.215" in out and "ip=9.9.9.9" not in out,
              f"status={r.status_code} stdout={out.strip()!r}")

        r = get(admin_client, "/api/admin/table/tasks", ADMIN_PW)
        check("tasks 默认脱敏", r.status_code == 200 and phones_of(r) == ["138****1234"] and USER_PHONE not in r.text,
              f"status={r.status_code} phones={phones_of(r)}")

        for table in ("billing", "orders", "events", "feedback"):
            r = get(admin_client, f"/api/admin/table/{table}", ADMIN_PW)
            ok = (r.status_code == 200 and "138****1234" in phones_of(r) and USER_PHONE not in r.text)
            check(f"{table} 默认脱敏生效", ok, f"status={r.status_code} phones={phones_of(r)}")

        r = get(admin_client, "/api/admin/table/sms_codes", ADMIN_PW)
        sms_row = r.json()["rows"][0]
        check("sms_codes 默认脱敏手机号", sms_row.get("phone") == "138****1234", f"row={sms_row}")
        check("sms_codes 对 admin 保留明文 code（排障用）", sms_row.get("code") == SMS_CODE, f"row={sms_row}")
        check("sms_codes 响应不含原始手机号", USER_PHONE not in r.text)

        r = get(admin_client, "/api/admin/recharge-whitelist", ADMIN_PW)
        check("admin recharge-whitelist → 200 且含手机号（仅管理员）",
              r.status_code == 200 and USER_PHONE in r.text, f"status={r.status_code}")
        r = get(admin_client, "/api/admin/recharge-blacklist", ADMIN_PW)
        check("admin recharge-blacklist → 200 且含手机号（仅管理员）",
              r.status_code == 200 and GENERIC_PHONE in r.text, f"status={r.status_code}")

        r = get(admin_client, f"/api/admin/table/{WRONG_TABLE}", ADMIN_PW)
        check("admin 访问不存在的表 → 404", r.status_code == 404, f"status={r.status_code}")
        r = get(anon_client, "/api/admin/table/users", WRONG_PW)
        check("错误密码 → 401（鉴权未被绕过）", r.status_code == 401, f"status={r.status_code}")

        section("5. 回归 sanity：role 语义与写接口鉴权未变")
        reset_state()
        r = get(admin_client, "/api/admin/role", ADMIN_PW)
        check("admin 密码 → role=admin", r.status_code == 200 and r.json().get("role") == "admin",
              f"body={r.text}")
        r = get(viewer_client, "/api/admin/role", VIEWER_PW)
        check("访客密码 → role=viewer", r.status_code == 200 and r.json().get("role") == "viewer",
              f"body={r.text}")
        r = viewer_client.post(
            "/api/admin/adjust-balance",
            json={"phone": USER_PHONE, "delta": 1.0},
            headers={"x-admin-password": VIEWER_PW},
        )
        check("viewer 访问写接口 adjust-balance → 403（写接口仍是 check_admin）",
              r.status_code == 403, f"status={r.status_code} body={r.text}")
        r = get(viewer_client, "/api/admin/douyin-cookie-status", VIEWER_PW)
        check("viewer 访问 admin-only 接口（cookie 状态）→ 403", r.status_code == 403,
              f"status={r.status_code} body={r.text}")

        r = get(admin_client, "/api/admin/stats", ADMIN_PW)
        check("admin stats → 200 且同样无 PII",
              r.status_code == 200 and USER_PHONE not in r.text and ORDER_NO not in r.text
              and not re.search(r"\d{11}", r.text), f"status={r.status_code}")
    finally:
        main.VIEWER_PASSWORD = ""
        stats.psutil.disk_usage = _REAL_DISK_USAGE

    print()
    total = TOTAL
    passed = total - len(FAILS)
    print(f"结果：{passed}/{total} 通过" + ("" if not FAILS else f"，失败：{FAILS}"))
    return 0 if not FAILS else 1


if __name__ == "__main__":
    try:
        sys.exit(main_())
    finally:
        shutil.rmtree(TMPDIR, ignore_errors=True)
