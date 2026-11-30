#!/usr/bin/env python3
"""ADHOC-20261130-02-E1：管理看板登录失败限流验证（含 XFF 信任边界）。

用法（仓库根目录）：

    .venv/bin/python scripts/dev/verify_admin_rate_limit.py

用 `fastapi.testclient.TestClient` 打 `/api/admin/role` 等真实端点，环境隔离：
  - DATABASE_URL → 一次性 sqlite 临时库，绝不连生产库；
  - ADMIN_PASSWORD / VIEWER_PASSWORD 用假测试值，绝不读取真实密码；
  - key 全部 dummy。

两类客户端：
  - `client`（peer=`testclient`，不可信）：仅用于限流逻辑的 IP 维度用例，
    通过 monkeypatch `main._client_ip` 读 `x-test-ip` 注入来源 IP；
  - `nginx_client`（peer=172.18.0.1，可信代理）与 `direct_client`
    （peer=58.100.160.215，公网直连）：不 monkeypatch，走真实 `_client_ip`，
    分别验证「nginx 转发信任 XFF 最后一段」与「直连忽略伪造 XFF」。

覆盖：
0. 单元：`_client_ip` 信任边界（可信 peer 取 XFF 最后一段；公网 peer 忽略 XFF）；
1. 真实 nginx peer：XFF "1.2.3.4, 5.6.7.8" 限流键为 5.6.7.8；
2. 公网直连 peer + 轮换 XFF 连续 6 次错误 → 第 6 次仍 429（伪造 XFF 无法绕过）；
3. 同一 IP 连续 5 次错误 → 第 6 次即使密码正确也 429；
4. 锁定期内换 IP 不受影响；
5. LOGIN_LOCK_SECONDS 改成 0.2，等 0.3s 后自动恢复；
6. 成功登录清零计数（1 错 + 1 对 + 再错 4 次不锁，第 5 次才锁）；
7. 锁定日志含 IP 与次数、不含任何测试密码；
8. check_admin / check_viewer / admin_role 三处都吃限流；viewer 语义不变。

ADHOC-20261130-03 之后 viewer 已读不到明细表：第 8 节的成功路径探针从
`/api/admin/table/users` 换成 viewer 唯一保留的 `/api/admin/stats`，并补一条
「viewer 读表 → 403」断言。本机没有容器里的 /data 挂载，测试里把
stats.psutil.disk_usage 的 "/data" 映射到根盘，让 stats 真实返回。
"""
import contextlib
import io
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

ADMIN_PW = "TestAdmin-8x"       # 假值：>=8 位且不是 admin123
VIEWER_PW = "TestViewer-9y"     # 假值
WRONG_PW = "Wrong-Secret-987"   # 假值
LOCKED_IP = "10.0.0.1"

TMPDIR = Path(tempfile.mkdtemp(prefix="vn-ratelimit-"))

# 环境变量必须在 import main 之前就位（main 顶层会读 ADMIN_PASSWORD 并初始化 DB）
for _name in ("ADMIN_PASSWORD", "VIEWER_PASSWORD", "DATABASE_URL"):
    os.environ.pop(_name, None)
os.environ.update({
    "DATABASE_URL": f"sqlite:///{TMPDIR / 'verify.db'}",
    "ADMIN_PASSWORD": ADMIN_PW,
    "VIEWER_PASSWORD": VIEWER_PW,
    "DATA_DIR": str(TMPDIR / "data"),
    "OPENAI_API_KEY": "dummy-openai-key",
    "DEEPSEEK_API_KEY": "dummy-deepseek-key",
    "DASHSCOPE_API_KEY": "dummy-dashscope-key",
    "RECHARGE_WHITELIST": "",
    "COOKIE_ALERT_PHONE": "",
})

from fastapi.testclient import TestClient  # noqa: E402
from starlette.requests import Request  # noqa: E402
import main  # noqa: E402
import stats  # noqa: E402

# 本机无 /data（容器挂载卷）；仅测试时映射到根盘，让 /api/admin/stats 真实返回。
_REAL_DISK_USAGE = stats.psutil.disk_usage
stats.psutil.disk_usage = lambda path: _REAL_DISK_USAGE("/" if path == "/data" else path)

client = TestClient(main.app)  # peer="testclient"（不可信）
nginx_client = TestClient(main.app, client=("172.18.0.1", 50000))      # 可信反代
direct_client = TestClient(main.app, client=("58.100.160.215", 50000))  # 公网直连

FAILS = []
TOTAL = 0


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


def snapshot():
    with main._login_fail_lock:
        return {ip: dict(v) for ip, v in main._login_failures.items()}


def _make_request(peer, xff=None):
    headers = []
    if xff is not None:
        headers.append((b"x-forwarded-for", xff.encode()))
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/",
        "headers": headers,
        "client": (peer, 50000),
    }
    return Request(scope)


def _ip_from_test_header(request):
    """限流逻辑用例专用：用 x-test-ip 头注入来源 IP（替代真实 peer 解析）。"""
    ip = request.headers.get("x-test-ip")
    if ip:
        return ip
    return request.client.host if request.client else "unknown"


def role(password, ip, cl=client):
    headers = {"x-admin-password": password}
    if ip is not None:
        headers["x-test-ip"] = ip
    return cl.get("/api/admin/role", headers=headers)


def nginx_role(password, xff):
    headers = {"x-admin-password": password}
    if xff is not None:
        headers["x-forwarded-for"] = xff
    return nginx_client.get("/api/admin/role", headers=headers)


def direct_role(password, xff):
    headers = {"x-admin-password": password}
    if xff is not None:
        headers["x-forwarded-for"] = xff
    return direct_client.get("/api/admin/role", headers=headers)


def five_wrong(ip, password=WRONG_PW, cl=role):
    codes = []
    for _ in range(main.LOGIN_MAX_FAILS):
        codes.append(cl(password, ip).status_code)
    return codes


def main_() -> int:
    section("0. 单元：_client_ip 信任边界")
    cases = [
        ("peer=172.18.0.1 + XFF '1.2.3.4, 5.6.7.8' → 5.6.7.8",
         _make_request("172.18.0.1", "1.2.3.4, 5.6.7.8"), "5.6.7.8"),
        ("peer=172.18.0.1 + 无 XFF → 172.18.0.1",
         _make_request("172.18.0.1"), "172.18.0.1"),
        ("peer=58.100.160.215（公网）+ XFF '9.9.9.9' → 忽略 XFF，返回 peer",
         _make_request("58.100.160.215", "9.9.9.9"), "58.100.160.215"),
        ("peer=127.0.0.1 + XFF '9.9.9.9' → 9.9.9.9",
         _make_request("127.0.0.1", "9.9.9.9"), "9.9.9.9"),
        ("peer=::1 + XFF '1.1.1.1' → 1.1.1.1",
         _make_request("::1", "1.1.1.1"), "1.1.1.1"),
        ("peer=testclient（非法 IP）+ XFF '9.9.9.9' → 忽略 XFF",
         _make_request("testclient", "9.9.9.9"), "testclient"),
    ]
    for name, req, expected in cases:
        actual = main._client_ip(req)
        check(name, actual == expected, f"actual={actual!r}")

    section("1. 真实 nginx peer（172.18.0.1）：XFF 取最后一段")
    reset_state()
    codes = [nginx_role(WRONG_PW, "1.2.3.4, 5.6.7.8").status_code for _ in range(5)]
    check("5 次错误均 401", codes == [401] * 5, f"codes={codes}")
    keys = snapshot()
    check("限流键是 5.6.7.8，不是前面的 1.2.3.4", set(keys) == {"5.6.7.8"}, f"keys={list(keys)}")
    r_first = nginx_role(ADMIN_PW, "1.2.3.4")
    check("只伪造 1.2.3.4 的请求不受影响 → 200", r_first.status_code == 200, f"status={r_first.status_code}")
    r_last = nginx_role(ADMIN_PW, "1.2.3.4, 5.6.7.8")
    check("完整 XFF 再次请求 → 429（命中最后一段的锁）", r_last.status_code == 429, f"status={r_last.status_code}")

    section("2. 直连公网 peer：轮换伪造 XFF 无法绕过限流")
    reset_state()
    rotating = [f"9.9.9.{i}" for i in range(1, 6)]
    codes = [direct_role(WRONG_PW, xff).status_code for xff in rotating]
    check("公网 peer 下轮换 5 个 XFF，前 5 次均 401", codes == [401] * 5, f"codes={codes}")
    r_bypass = direct_role(ADMIN_PW, "8.8.8.8")
    check(
        "第 6 次换新 XFF 带正确密码 → 429（伪造 XFF 不再绕过）",
        r_bypass.status_code == 429,
        f"status={r_bypass.status_code} body={r_bypass.text}",
    )
    keys = snapshot()
    check("限流键固定为真实 peer 58.100.160.215，未产生伪造 XFF 键", set(keys) == {"58.100.160.215"}, f"keys={list(keys)}")

    # 以下限流逻辑用例统一用 monkeypatch 注入 IP（TestClient 默认 peer 不可信，
    # 真实 `_client_ip` 会忽略 XFF；IP 信任边界已在第 0/1/2 节单独验证）。
    original_client_ip = main._client_ip
    main._client_ip = _ip_from_test_header
    try:
        section("3. 同一 IP 连续 5 次错误 → 锁 300s，锁内正确密码也 429")
        reset_state()
        codes = five_wrong(LOCKED_IP)
        check("前 5 次错误密码均返回 401", codes == [401] * 5, f"codes={codes}")
        r = role(ADMIN_PW, LOCKED_IP)
        check(
            "第 6 次带正确密码 → 429 且 detail 一致",
            r.status_code == 429 and r.json().get("detail") == "尝试次数过多，请 5 分钟后再试",
            f"status={r.status_code} body={r.text}",
        )
        st = snapshot().get(LOCKED_IP, {})
        check(
            "锁状态：fails=5 且 locked_until 约为 now+300s",
            st.get("fails") == 5 and 290 < st.get("locked_until", 0) - time.time() <= 300,
            f"entry={st}",
        )

        section("4. 锁定期内换 IP 不受影响")
        r_ok = role(ADMIN_PW, "10.0.0.2")
        r_bad = role(WRONG_PW, "10.0.0.2")
        check("新 IP + 正确密码 → 200（不被别的 IP 连坐）", r_ok.status_code == 200, f"body={r_ok.text}")
        check("新 IP + 错误密码 → 401（独立计数）", r_bad.status_code == 401, f"status={r_bad.status_code}")
        check("原 IP 仍处于锁定", snapshot().get(LOCKED_IP, {}).get("locked_until", 0) > time.time())

        section("5. LOGIN_LOCK_SECONDS=0.2，锁到期自动恢复")
        reset_state()
        old_lock = main.LOGIN_LOCK_SECONDS
        main.LOGIN_LOCK_SECONDS = 0.2
        try:
            codes = five_wrong("10.0.0.3")
            r_locked = role(ADMIN_PW, "10.0.0.3")
            time.sleep(0.3)
            r_after = role(ADMIN_PW, "10.0.0.3")
            check("缩短锁定时长后，第 6 次仍 429", r_locked.status_code == 429, f"codes={codes}")
            check("锁到期后正确密码 → 200（自动恢复）", r_after.status_code == 200, f"status={r_after.status_code}")
            check("恢复后该 IP 计数已清空", "10.0.0.3" not in snapshot())
        finally:
            main.LOGIN_LOCK_SECONDS = old_lock

        section("6. 成功登录清零计数")
        reset_state()
        r1 = role(WRONG_PW, "10.0.0.4")
        r2 = role(ADMIN_PW, "10.0.0.4")
        check("1 错 → 401，1 对 → 200", r1.status_code == 401 and r2.status_code == 200)
        check("成功登录后该 IP 计数被清空", "10.0.0.4" not in snapshot())
        codes = []
        for _ in range(4):
            codes.append(role(WRONG_PW, "10.0.0.4").status_code)
        st = snapshot().get("10.0.0.4", {})
        check("清零后再错 4 次仍是 401、未上锁",
              codes == [401] * 4 and st.get("fails") == 4 and not st.get("locked_until"),
              f"codes={codes} entry={st}")
        r5 = role(WRONG_PW, "10.0.0.4")
        st5 = snapshot().get("10.0.0.4", {})
        check("第 5 次错误才上锁",
              r5.status_code == 401 and st5.get("fails") == 5 and st5.get("locked_until", 0) > time.time(),
              f"status={r5.status_code} entry={st5}")
        r6 = role(ADMIN_PW, "10.0.0.4")
        check("上锁后正确密码 → 429", r6.status_code == 429, f"status={r6.status_code}")

        section("7. 锁定日志：含 IP 与次数，不含密码")
        reset_state()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            five_wrong("10.9.9.9")
            r6b = role(ADMIN_PW, "10.9.9.9")
        out = buf.getvalue()
        check("锁定日志出现 IP 10.9.9.9", "10.9.9.9" in out, f"log={out.strip()!r}")
        check("锁定日志出现次数 fails=5", "fails=5" in out, f"log={out.strip()!r}")
        check(
            "锁定日志不含正确/错误测试密码",
            ADMIN_PW not in out and WRONG_PW not in out and VIEWER_PW not in out,
            f"log={out.strip()!r}",
        )
        check("捕获窗口内第 6 次正确密码 → 429", r6b.status_code == 429, f"status={r6b.status_code}")

        section("8. check_admin / check_viewer / admin_role 三处都吃限流；viewer 语义不变")
        reset_state()
        five_wrong("10.0.0.5")
        hdr = {"x-admin-password": ADMIN_PW, "x-test-ip": "10.0.0.5"}
        r_role = client.get("/api/admin/role", headers=hdr)
        r_viewer = client.get("/api/admin/stats", headers=hdr)
        r_admin = client.get("/api/admin/douyin-cookie-status", headers=hdr)
        check("admin_role（直连端点）锁内 429", r_role.status_code == 429, f"status={r_role.status_code}")
        check("check_viewer（/api/admin/stats 依赖）锁内 429", r_viewer.status_code == 429, f"status={r_viewer.status_code}")
        check("check_admin（douyin-cookie-status 依赖）锁内 429", r_admin.status_code == 429, f"status={r_admin.status_code}")

        reset_state()
        rv = role(VIEWER_PW, "10.0.0.6")
        check(
            "访客密码仍返回 role=viewer（语义未变）",
            rv.status_code == 200 and rv.json().get("role") == "viewer",
            f"status={rv.status_code} body={rv.text}",
        )
        ok_hdr = {"x-admin-password": ADMIN_PW, "x-test-ip": "10.0.0.7"}
        viewer_hdr = {"x-admin-password": VIEWER_PW, "x-test-ip": "10.0.0.7"}
        rv_admin = client.get("/api/admin/stats", headers=ok_hdr)
        rv_viewer = client.get("/api/admin/stats", headers=viewer_hdr)
        rv_viewer_table = client.get("/api/admin/table/users?page=1&page_size=1", headers=viewer_hdr)
        ra_admin = client.get("/api/admin/douyin-cookie-status", headers=ok_hdr)
        check("check_viewer 成功路径（admin 密码）→ 200", rv_admin.status_code == 200, f"status={rv_admin.status_code}")
        check("check_viewer 成功路径（viewer 密码）→ 200", rv_viewer.status_code == 200, f"status={rv_viewer.status_code}")
        check(
            "viewer 读明细表 → 403（ADHOC-20261130-03 收紧后不再放行）",
            rv_viewer_table.status_code == 403,
            f"status={rv_viewer_table.status_code} body={rv_viewer_table.text}",
        )
        check("check_admin 成功路径（admin 密码）→ 200", ra_admin.status_code == 200, f"status={ra_admin.status_code}")
    finally:
        main._client_ip = original_client_ip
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
