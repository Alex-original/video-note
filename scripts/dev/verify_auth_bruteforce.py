#!/usr/bin/env python3
"""ADHOC-20261130-06-E1：登录验证码防爆破 + 短信发送日配额验证。

用法（仓库根目录）：

    .venv/bin/python scripts/dev/verify_auth_bruteforce.py

环境隔离（全部在 import main 之前就位）：
  - DATABASE_URL → 一次性 sqlite 临时库，绝不连生产库；
  - ADMIN_PASSWORD / VIEWER_PASSWORD 用假测试值；
  - 清掉 ALIYUN_* / SMS_* 环境变量 → SMS_CONFIGURED=False，验证码只打印不真发；
  - 再把 sms._send_via_aliyun 换成直接抛错的桩，双保险：任何情况下不会发真短信；
  - 手机号统一用 13800000xxx 这类明显的假号，验证码用固定假值。

覆盖：
  1. 同号连续 3 次失败 → 该号所有有效验证码作废；第 4 次用正确码也失败并提示重新发送；
     重新发码后正确码可以正常登录（不误伤正常用户）。
  2. 同号 5 次失败 → 锁 10 分钟：第 6 次即使正确码也 429；
     LOGIN_LOCK_SECONDS 临时改成 0.2，0.3s 后自动恢复可登录。
  3. 同一 IP 累计 20 次失败 → 锁 10 分钟：第 21 次（正确码）也 429；换 IP 正常。
  4. 成功登录清零手机号与 IP 计数：1 错 + 1 对 → 再错 4 次不锁，第 5 次才锁。
  5. 发送日配额：单号 5 条/天、单 IP 20 条/天、全站 1000 条/天（测试改 2）三条都拒；
     成功发送计入 IP 内存计数。
  6. 失败/锁定日志：含打码手机号与 IP、失败次数，绝不出现 6 位验证码。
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

ADMIN_PW = "TestAdmin-8x"   # 假值：>=8 位且不是 admin123
VIEWER_PW = "TestViewer-9y"  # 假值

TMPDIR = Path(tempfile.mkdtemp(prefix="vn-authbf-"))

# 环境变量必须在 import main 之前就位（main 顶层会读 ADMIN_PASSWORD 并初始化 DB）
for _name in (
    "ADMIN_PASSWORD", "VIEWER_PASSWORD", "DATABASE_URL",
    "ALIYUN_ACCESS_KEY_ID", "ALIYUN_ACCESS_KEY_SECRET", "SMS_SIGN_NAME",
    "SMS_TEMPLATE_CODE", "COOKIE_ALERT_TEMPLATE_CODE",
):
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

import db  # noqa: E402
import main  # noqa: E402
import service  # noqa: E402
import sms  # noqa: E402

client = TestClient(main.app)  # peer="testclient"（不可信，靠 x-test-ip 注入）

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


# ---------- 安全网：测试期间禁止任何真实短信 ----------
def _forbidden_send(*_args, **_kwargs):
    raise AssertionError("测试禁止真实发送短信（sms._send_via_aliyun 被调用）")


_original_send_via_aliyun = sms._send_via_aliyun
sms._send_via_aliyun = _forbidden_send
assert sms.SMS_CONFIGURED is False, "测试环境不得配置阿里云短信，否则会真发短信"

# TestClient 默认 peer 不可信，真实 _client_ip 会忽略 XFF；这里用 x-test-ip 注入来源 IP
_original_client_ip = main._client_ip


def _ip_from_test_header(request):
    ip = request.headers.get("x-test-ip")
    if ip:
        return ip
    return request.client.host if request.client else "unknown"


main._client_ip = _ip_from_test_header


# ---------- 状态 / DB 辅助 ----------
def reset_login_state():
    with service._login_guard_lock:
        service._login_phone_state.clear()
        service._login_ip_state.clear()


def reset_sms_state():
    with sms._ip_day_lock:
        sms._ip_day_count.clear()
    session = db.get_session()
    try:
        session.query(db.SmsCode).delete()
        session.commit()
    finally:
        session.close()


def add_code(phone, code, expires_in=600, send_ok=True):
    """直接写一条可用验证码（不经过发送链路，避免触发频控/真发短信）。"""
    now = time.time()
    session = db.get_session()
    try:
        row = db.SmsCode(phone=phone, code=code, expires_at=now + expires_in, used=False,
                         created_at=now, send_ok=send_ok, err_code="", biz_id="",
                         delivered_at=None, delivery_checked=True)
        session.add(row)
        session.commit()
        return row.id
    finally:
        session.close()


def add_sent_row(phone, code, sent_ts):
    """造一条「当天已发送成功」的历史记录（用于日配额统计）。"""
    session = db.get_session()
    try:
        row = db.SmsCode(phone=phone, code=code,
                         expires_at=sent_ts + sms.CODE_EXPIRE_SECONDS, used=False,
                         created_at=sent_ts, send_ok=True, err_code="", biz_id="",
                         delivered_at=None, delivery_checked=True)
        session.add(row)
        session.commit()
    finally:
        session.close()


def add_legacy_sent_row(phone, code, sent_ts):
    """旧数据：created_at 为 NULL，发出时刻只能靠 expires_at - LEGACY_EXPIRE_SECONDS 反推。"""
    session = db.get_session()
    try:
        row = db.SmsCode(phone=phone, code=code,
                         expires_at=sent_ts + sms.LEGACY_EXPIRE_SECONDS, used=True,
                         created_at=None, send_ok=True, err_code="", biz_id="",
                         delivered_at=None, delivery_checked=True)
        session.add(row)
        session.commit()
    finally:
        session.close()


def code_rows(phone):
    session = db.get_session()
    try:
        return (session.query(db.SmsCode)
                .filter(db.SmsCode.phone == phone)
                .order_by(db.SmsCode.id)
                .all())
    finally:
        session.close()


def post_login(phone, code, ip):
    return client.post("/api/auth/login", json={"phone": phone, "code": code},
                       headers={"x-test-ip": ip})


def post_send(phone, ip):
    return client.post("/api/auth/send-code", json={"phone": phone},
                       headers={"x-test-ip": ip})


def detail(resp):
    try:
        return resp.json().get("detail", "")
    except Exception:
        return resp.text


def main_() -> int:
    section("1. 同号连续 3 次失败 → 作废该号全部有效验证码")
    reset_login_state()
    reset_sms_state()
    phone, code, ip = "13800000001", "123456", "10.10.0.1"
    add_code(phone, code)
    add_code(phone, "123457")  # 第二条有效码，验证「全部作废」而不是只删最新
    codes = [post_login(phone, "000000", ip).status_code for _ in range(3)]
    check("前 3 次错误码均 400", codes == [400, 400, 400], f"codes={codes}")
    rows = code_rows(phone)
    check("该号所有有效验证码均被标记 used=True",
          len(rows) == 2 and all(r.used for r in rows),
          f"used={[r.used for r in rows]}")
    r4 = post_login(phone, code, ip)
    check("第 4 次用正确码仍失败（400，码已作废）",
          r4.status_code == 400, f"status={r4.status_code} body={r4.text}")
    check("失败提示要求重新发送验证码", "重新发送" in detail(r4), f"detail={detail(r4)!r}")
    add_code(phone, "135790")
    r5 = post_login(phone, "135790", ip)
    check("重新发码后正确码可登录（3 次作废不误伤正常用户）",
          r5.status_code == 200, f"status={r5.status_code} body={r5.text}")

    section("2. 同号 5 次失败 → 锁 10 分钟；锁到期自动恢复")
    reset_login_state()
    reset_sms_state()
    phone, code, ip = "13800000002", "654321", "10.10.0.2"
    old_lock = service.LOGIN_LOCK_SECONDS
    service.LOGIN_LOCK_SECONDS = 0.2  # 缩短锁定时间，验证自动恢复
    try:
        add_code(phone, code)
        codes = [post_login(phone, "111111", ip).status_code for _ in range(5)]
        check("前 5 次错误码均 400（第 5 次触发锁定）",
              codes == [400] * 5, f"codes={codes}")
        r6 = post_login(phone, code, ip)
        check("第 6 次即使正确码也 429", r6.status_code == 429,
              f"status={r6.status_code} body={r6.text}")
        check("锁定文案为「尝试次数过多，请 10 分钟后再试」",
              detail(r6) == "尝试次数过多，请 10 分钟后再试", f"detail={detail(r6)!r}")
        time.sleep(0.3)
        add_code(phone, "222222")
        r7 = post_login(phone, "222222", ip)
        check("锁到期（0.3s 后）正确码可登录 → 200",
              r7.status_code == 200, f"status={r7.status_code} body={r7.text}")
    finally:
        service.LOGIN_LOCK_SECONDS = old_lock

    section("3. 同一 IP 累计 20 次失败 → 锁；换 IP 正常")
    reset_login_state()
    reset_sms_state()
    ip_locked = "10.10.0.3"
    codes = []
    for i in range(4):  # 4 个号 × 每个 5 次 = 20 次失败
        p = f"1380001{i:04d}"
        codes.extend(post_login(p, "000000", ip_locked).status_code for _ in range(5))
    check("4 个手机号各错 5 次，共 20 次均 400（第 20 次触发 IP 锁）",
          codes == [400] * 20, f"codes={codes}")
    add_code("13800020000", "333333")
    r21 = post_login("13800020000", "333333", ip_locked)
    check("第 21 次（全新手机号 + 正确码）仍 429", r21.status_code == 429,
          f"status={r21.status_code} body={r21.text}")
    check("IP 锁文案含「当前网络」与「尝试次数过多」",
          "当前网络" in detail(r21) and "尝试次数过多" in detail(r21),
          f"detail={detail(r21)!r}")
    add_code("13800020001", "444444")
    r_other = post_login("13800020001", "444444", "10.10.0.4")
    check("换另一个 IP + 正确码 → 200（IP 之间互不连坐）",
          r_other.status_code == 200, f"status={r_other.status_code} body={r_other.text}")

    section("4. 成功登录清零手机号与 IP 的失败计数")
    reset_login_state()
    reset_sms_state()
    phone, code, ip = "13800000004", "555555", "10.10.0.5"
    add_code(phone, code)
    r1 = post_login(phone, "999999", ip)
    r2 = post_login(phone, code, ip)
    check("1 次错误 → 400，随后 1 次正确 → 200",
          r1.status_code == 400 and r2.status_code == 200,
          f"wrong={r1.status_code} ok={r2.status_code}")
    with service._login_guard_lock:
        check("成功登录后手机号计数已清空", phone not in service._login_phone_state)
        check("成功登录后 IP 计数已清空", ip not in service._login_ip_state)
    codes = [post_login(phone, "000000", ip).status_code for _ in range(4)]
    check("清零后再错 4 次仍 400、未上锁", codes == [400] * 4, f"codes={codes}")
    r5 = post_login(phone, "000000", ip)
    r6 = post_login(phone, code, ip)
    check("第 5 次错误才上锁（本次仍 400）", r5.status_code == 400, f"status={r5.status_code}")
    check("上锁后即使正确码也 429", r6.status_code == 429, f"status={r6.status_code}")

    section("5. 短信发送日配额（单号 5 / 单 IP 20 / 全站 1000）")
    today_start = sms._day_start(time.time())
    # 5a 单号日配额
    reset_login_state()
    reset_sms_state()
    phone, ip = "13800000005", "10.10.0.6"
    for i in range(5):
        add_sent_row(phone, f"10000{i}", today_start + 10 + i)
    r = post_send(phone, ip)
    check("同号当日已有 5 条 send_ok → 第 6 次被拒（400）",
          r.status_code == 400, f"status={r.status_code} body={r.text}")
    check("文案含「该手机号今日发送次数已达上限」",
          "该手机号今日发送次数已达上限" in detail(r), f"detail={detail(r)!r}")
    # 5a-2 旧数据 created_at=NULL：必须用 sent_at()（expires_at - 300 反推）判断今天
    reset_sms_state()
    phone, ip = "13800000013", "10.10.0.13"
    for i in range(5):
        add_legacy_sent_row(phone, f"50000{i}", today_start + 30 + i)
    r = post_send(phone, ip)
    check("旧数据（created_at=NULL）也计入单号日配额 → 第 6 次被拒",
          r.status_code == 400 and "该手机号今日发送次数已达上限" in detail(r),
          f"status={r.status_code} detail={detail(r)!r}")
    # 5a-3 昨天的 5 条不计入今天（BJT 自然日边界）
    reset_sms_state()
    phone, ip = "13800000014", "10.10.0.14"
    for i in range(5):
        add_sent_row(phone, f"60000{i}", today_start - 100 + i)
    r = post_send(phone, ip)
    check("昨天的 5 条不占今天配额 → 正常发送 200",
          r.status_code == 200, f"status={r.status_code} body={r.text}")
    # 5b 单 IP 日配额（内存计数）
    reset_sms_state()
    phone, ip = "13800000006", "10.10.0.7"
    with sms._ip_day_lock:
        sms._ip_day_count[ip] = {"day": sms._ip_day_key(time.time()), "count": 20}
    r = post_send(phone, ip)
    check("同 IP 内存计数已达 20 → 被拒（400）",
          r.status_code == 400, f"status={r.status_code} body={r.text}")
    check("文案含「当前网络今日发送次数已达上限」",
          "当前网络今日发送次数已达上限" in detail(r), f"detail={detail(r)!r}")
    # 5b-2 端到端：同 IP 用 20 个不同手机号各发 1 条 → 第 21 个号被 IP 配额拒绝
    # （同时验证路由确实把 main._client_ip(request) 传给了 sms.send_code）
    reset_sms_state()
    ip = "10.10.0.20"
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        codes = [post_send(f"1380002{i:04d}", ip).status_code for i in range(20)]
        r21 = post_send("13800020999", ip)
    check("同 IP 20 个不同手机号各发 1 条均成功",
          codes == [200] * 20, f"codes={codes}")
    check("该 IP 第 21 条被 IP 日配额拒绝（400）",
          r21.status_code == 400 and "当前网络今日发送次数已达上限" in detail(r21),
          f"status={r21.status_code} detail={detail(r21)!r}")
    # 5c 全站日配额（monkeypatch 成 2）
    reset_sms_state()
    old_global = sms.SMS_DAILY_GLOBAL
    sms.SMS_DAILY_GLOBAL = 2
    try:
        for i in range(2):
            add_sent_row(f"1380000001{i}", f"20000{i}", today_start + 20 + i)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            r = post_send("13800000008", "10.10.0.8")
        out = buf.getvalue()
        check("全站当日 2 条（上限临时改 2）→ 第 3 次被拒（400）",
              r.status_code == 400, f"status={r.status_code} body={r.text}")
        check("文案为「系统今日短信量已达上限，请稍后再试」",
              detail(r) == "系统今日短信量已达上限，请稍后再试", f"detail={detail(r)!r}")
        check("全站超限产生 [SMS-QUOTA] 告警日志",
              "[SMS-QUOTA]" in out and "全站今日短信量已达上限" in out,
              f"log={out.strip()!r}")
    finally:
        sms.SMS_DAILY_GLOBAL = old_global
    # 5d 成功发送计入 IP 内存计数
    reset_sms_state()
    phone, ip = "13800000009", "10.10.0.9"
    r = post_send(phone, ip)
    with sms._ip_day_lock:
        ip_count = sms._ip_day_count.get(ip, {}).get("count")
    check("开发模式发送成功 → 200 且该 IP 当日计数 +1",
          r.status_code == 200 and ip_count == 1,
          f"status={r.status_code} ip_count={ip_count} body={r.text}")
    r2 = post_send(phone, ip)
    with sms._ip_day_lock:
        ip_count_after = sms._ip_day_count.get(ip, {}).get("count")
    check("原有 60 秒/号频控仍然生效（立即重发 → 400 发送太频繁）",
          r2.status_code == 400 and "发送太频繁" in detail(r2),
          f"status={r2.status_code} detail={detail(r2)!r}")
    check("被频控拒绝的发送不占用 IP 计数", ip_count_after == 1, f"ip_count={ip_count_after}")

    section("6. 失败/锁定日志：打码手机号 + IP，不含验证码")
    reset_login_state()
    reset_sms_state()
    phone, code, ip = "13800000010", "777777", "10.10.0.10"
    wrong = "000001"
    add_code(phone, code)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        for _ in range(5):
            post_login(phone, wrong, ip)
        r6 = post_login(phone, code, ip)
    out = buf.getvalue()

    def check_log(name, cond):
        # 通过时不刷屏；失败时把完整日志打出来方便定位
        check(name, cond, "" if cond else f"log={out.strip()!r}")

    check_log("日志含打码手机号 138****0010", "138****0010" in out)
    check_log("日志含来源 IP 10.10.0.10", ip in out)
    check_log("日志含失败次数 fails=5", "fails=5" in out)
    check_log("日志含锁定记录（已锁定）", "已锁定" in out)
    check_log("日志不含正确验证码", code not in out)
    check_log("日志不含错误验证码", wrong not in out)
    six_digit = re.search(r"(?<!\d)\d{6}(?!\d)", out)
    check_log("日志不含任何 6 位数字串", six_digit is None)
    check("捕获窗口内第 6 次仍 429", r6.status_code == 429, f"status={r6.status_code}")

    print()
    total = TOTAL
    passed = total - len(FAILS)
    print(f"结果：{passed}/{total} 通过" + ("" if not FAILS else f"，失败：{FAILS}"))
    return 0 if not FAILS else 1


if __name__ == "__main__":
    try:
        sys.exit(main_())
    finally:
        main._client_ip = _original_client_ip
        sms._send_via_aliyun = _original_send_via_aliyun
        shutil.rmtree(TMPDIR, ignore_errors=True)
