"""短信验证码：发送 + 校验 + 送达回执。

阿里云短信未配置时（缺 AccessKey / 签名 / 模板），验证码打印到服务端日志（开发/内测兜底）；
配置齐全后走真实短信。校验通过即标记已用，防止重复登录。

关于「短信几分钟才到」：下发快慢由运营商通道决定，我们改不了；能做的是
（1）收到慢也不影响登录——旧码不再被重发作废、有效期放到 10 分钟；
（2）发送失败不占用频控额度；
（3）把发出/送达时刻记下来，后台能看到每条验证码到底走了多久。
"""
import os
import random
import threading
import time
from datetime import datetime, timedelta, timezone

import db

BJT = timezone(timedelta(hours=8))

CODE_EXPIRE_SECONDS = 600  # 10 分钟有效（运营商偶尔延迟数分钟，5 分钟容易「到手即过期」）
CODE_LENGTH = 6
SEND_INTERVAL_SECONDS = 60  # 同号发送间隔，防短信费被刷
MAX_ACTIVE_CODES = 3  # 同一手机号最多同时有效 3 条（容忍乱序到达，又限制暴力破解面）
CODE_RETENTION_SECONDS = 72 * 3600  # 记录（含明文验证码）保留 3 天供后台排查，之后清掉
LEGACY_EXPIRE_SECONDS = 300  # 老数据的有效期常量，用于反推旧记录的发出时刻

# ---- 每日发送配额（防短信轰炸 / 费用失控）----
# 三道日配额叠加在 60 秒/号频控之上：
#   单号 5 条 / 单 IP 20 条 / 全站 1000 条。
# 单号与全站维度数 sms_codes 表当天的 send_ok 记录（天然跨重启、跨实例）；
# IP 维度只能放进程内存（IPv6 / 反代场景无法稳定落库），按 BJT 自然日重置。
SMS_DAILY_PER_PHONE = 5
SMS_DAILY_PER_IP = 20
SMS_DAILY_GLOBAL = 1000

_ip_day_lock = threading.Lock()
_ip_day_count = {}  # ip -> {"day": "YYYY-MM-DD", "count": int}

# 送达回执：发出后等一会儿再去阿里云查，查到就停
DELIVERY_CHECK_MIN_AGE = 20  # 秒
DELIVERY_CHECK_MAX_AGE = 1800  # 秒
DELIVERY_CHECK_BATCH = 20

# 阿里云短信配置（环境变量）
ACCESS_KEY_ID = os.getenv("ALIYUN_ACCESS_KEY_ID", "")
ACCESS_KEY_SECRET = os.getenv("ALIYUN_ACCESS_KEY_SECRET", "")
SIGN_NAME = os.getenv("SMS_SIGN_NAME", "")
TEMPLATE_CODE = os.getenv("SMS_TEMPLATE_CODE", "")
# cookie 失效通知模板（通知管理员更新，无变量）
COOKIE_ALERT_TEMPLATE_CODE = os.getenv("COOKIE_ALERT_TEMPLATE_CODE", "")

SMS_CONFIGURED = all([ACCESS_KEY_ID, ACCESS_KEY_SECRET, SIGN_NAME, TEMPLATE_CODE])


def _gen_code():
    return f"{random.randint(0, 10 ** CODE_LENGTH - 1):0{CODE_LENGTH}d}"


def sent_at(row):
    """验证码的实际发出时刻。旧记录没有 created_at，用老的有效期常量反推。"""
    if row.created_at:
        return row.created_at
    return row.expires_at - LEGACY_EXPIRE_SECONDS


def mask_phone(phone):
    """日志用手机号打码（138****1234），日志里绝不出现完整号码。"""
    phone = (phone or "").strip()
    if len(phone) >= 7:
        return f"{phone[:3]}****{phone[-4:]}"
    return "****"


def _ip_day_key(ts):
    """内存 IP 计数用的「天」键：BJT 自然日，跨天自动重新计数。"""
    return datetime.fromtimestamp(ts, tz=BJT).strftime("%Y-%m-%d")


def _ip_quota_get(ip, now):
    """返回该 IP 今天已成功发送的条数；跨天自动归零。"""
    day = _ip_day_key(now)
    with _ip_day_lock:
        entry = _ip_day_count.get(ip)
        if not entry or entry["day"] != day:
            entry = {"day": day, "count": 0}
            _ip_day_count[ip] = entry
        return entry["count"]


def _ip_quota_bump(ip, now):
    """发送成功后给该 IP 的当日计数 +1，返回新计数。"""
    day = _ip_day_key(now)
    with _ip_day_lock:
        entry = _ip_day_count.get(ip)
        if not entry or entry["day"] != day:
            entry = {"day": day, "count": 0}
            _ip_day_count[ip] = entry
        entry["count"] += 1
        return entry["count"]


def _day_start(now):
    """BJT 当天 00:00 的 Unix 时间戳。"""
    return datetime.fromtimestamp(now, tz=BJT).replace(
        hour=0, minute=0, second=0, microsecond=0).timestamp()


def _count_sent_today(session, now, phone=None):
    """统计当天（BJT 自然日）send_ok 的发送条数；phone 为空则统计全站。

    口径统一用 sent_at(row) 判断，不直接比较 created_at：旧数据 created_at 为
    NULL，发出时刻要靠 expires_at 反推，直接比 created_at 会漏算。先用
    expires_at >= 今天 0 点粗筛（sent_at 必然 <= expires_at，不会漏），再用
    sent_at 精确过滤。
    """
    start = _day_start(now)
    q = session.query(db.SmsCode).filter(
        db.SmsCode.send_ok.isnot(False),
        db.SmsCode.expires_at >= start,
    )
    if phone is not None:
        q = q.filter(db.SmsCode.phone == phone)
    return sum(1 for row in q.all() if sent_at(row) >= start)


def _mark(row_id, **fields):
    session = db.get_session()
    try:
        row = session.get(db.SmsCode, row_id)
        if row:
            for k, v in fields.items():
                setattr(row, k, v)
            session.commit()
    finally:
        session.close()


def _prune(session, phone, now):
    """只删 24 小时前的旧记录。

    注意不要「只留最新一条」：运营商通道偶尔延迟数分钟，用户等不及点了重发，
    旧码一旦被删，用户后来收到的那条就必然校验失败——越重发越登不上。
    """
    session.query(db.SmsCode).filter(
        db.SmsCode.phone == phone,
        db.SmsCode.expires_at < now - CODE_RETENTION_SECONDS,
    ).delete(synchronize_session=False)


def send_code(phone, ip=""):
    """发送验证码到指定手机号。返回 (ok, message)。

    ip 由 main._client_ip(request) 传入，用于单 IP 日配额；缺省时跳过 IP 维度
    （兼容 service 内部调用与老测试）。
    """
    phone = (phone or "").strip()
    ip = (ip or "").strip()
    if not (len(phone) == 11 and phone.isdigit()):
        return False, "手机号格式不正确"

    code = _gen_code()
    now = time.time()
    expires_at = now + CODE_EXPIRE_SECONDS

    session = db.get_session()
    try:
        # 1) 单号日配额：数 sms_codes 当天 send_ok 记录，跨重启仍然有效
        phone_today = _count_sent_today(session, now, phone=phone)
        if phone_today >= SMS_DAILY_PER_PHONE:
            print(f"[SMS-QUOTA] 单号日配额已满，拒绝发送 phone={mask_phone(phone)} "
                  f"ip={ip or '-'} today={phone_today} limit={SMS_DAILY_PER_PHONE}", flush=True)
            return False, "该手机号今日发送次数已达上限"
        # 2) 单 IP 日配额：内存计数，按 BJT 自然日重置
        if ip:
            ip_today = _ip_quota_get(ip, now)
            if ip_today >= SMS_DAILY_PER_IP:
                print(f"[SMS-QUOTA] 单 IP 日配额已满，拒绝发送 phone={mask_phone(phone)} "
                      f"ip={ip} today={ip_today} limit={SMS_DAILY_PER_IP}", flush=True)
                return False, "当前网络今日发送次数已达上限"
        # 3) 全站日配额：超限必须留告警日志（短信费用风险）
        global_today = _count_sent_today(session, now)
        if global_today >= SMS_DAILY_GLOBAL:
            print(f"[SMS-QUOTA] 全站今日短信量已达上限，拒绝发送 phone={mask_phone(phone)} "
                  f"ip={ip or '-'} today={global_today} limit={SMS_DAILY_GLOBAL}", flush=True)
            return False, "系统今日短信量已达上限，请稍后再试"
        # 4) 原有 60 秒/号频控：只看「阿里云受理成功」的那些次，发失败不占额度
        latest = (session.query(db.SmsCode)
                  .filter(db.SmsCode.phone == phone,
                          db.SmsCode.send_ok.isnot(False))
                  .order_by(db.SmsCode.id.desc())
                  .first())
        if latest:
            elapsed = now - sent_at(latest)
            if elapsed < SEND_INTERVAL_SECONDS:
                wait = int(SEND_INTERVAL_SECONDS - elapsed) + 1
                return False, f"发送太频繁，请 {wait} 秒后再试"
        _prune(session, phone, now)
        row = db.SmsCode(phone=phone, code=code, expires_at=expires_at, used=False,
                         created_at=now, send_ok=not SMS_CONFIGURED, err_code="",
                         biz_id="", delivered_at=None, delivery_checked=not SMS_CONFIGURED)
        session.add(row)
        session.commit()
        row_id = row.id
    finally:
        session.close()

    if SMS_CONFIGURED:
        ok, msg, biz_id = _send_via_aliyun(phone, TEMPLATE_CODE, f'{{"code":"{code}"}}')
        if not ok:
            # 留痕（后台能查到失败原因），但标记 send_ok=False 让它不参与频控/配额
            _mark(row_id, send_ok=False, err_code=(msg or "发送失败")[:80])
            return False, f"短信发送失败：{msg}"
        _mark(row_id, send_ok=True, biz_id=biz_id)
        if ip:
            _ip_quota_bump(ip, now)
        return True, "验证码已发送，请查收短信"
    # 开发兜底：打印到服务端日志（flush 确保 Docker 非 TTY 下立即可见）
    print(f"[验证码] 手机号 {phone} 验证码 {code}（{CODE_EXPIRE_SECONDS // 60} 分钟内有效）", flush=True)
    if ip:
        _ip_quota_bump(ip, now)
    return True, f"开发模式验证码：{code}（{CODE_EXPIRE_SECONDS // 60} 分钟内有效）"


def verify_code(phone, code):
    """校验验证码，通过则把该手机号所有未过期验证码一并标记已用。返回 bool。"""
    phone = (phone or "").strip()
    code = (code or "").strip()
    if not code:
        return False
    session = db.get_session()
    try:
        now = time.time()
        live = (session.query(db.SmsCode)
                .filter(db.SmsCode.phone == phone,
                        db.SmsCode.used == False,
                        db.SmsCode.send_ok.isnot(False),
                        db.SmsCode.expires_at > now)
                .order_by(db.SmsCode.id.desc())
                .limit(MAX_ACTIVE_CODES)
                .all())
        row = next((r for r in live if r.code == code), None)
        if not row:
            return False
        for r in live:  # 登录成功即作废同号其余验证码
            r.used = True
        session.commit()
        return True
    finally:
        session.close()


def invalidate_codes(phone):
    """作废该号所有「未用、未过期、send_ok」的验证码，返回作废条数。

    登录连续失败达到阈值时调用：即使攻击者已经撞对了码，也没有可继续登录的
    验证码；正常用户必须重新发码才能再试。
    """
    phone = (phone or "").strip()
    if not phone:
        return 0
    now = time.time()
    session = db.get_session()
    try:
        n = (session.query(db.SmsCode)
             .filter(db.SmsCode.phone == phone,
                     db.SmsCode.used == False,
                     db.SmsCode.send_ok.isnot(False),
                     db.SmsCode.expires_at > now)
             .update({db.SmsCode.used: True}, synchronize_session=False))
        session.commit()
        return int(n or 0)
    finally:
        session.close()


def _sdk():
    """延迟导入阿里云短信 SDK。返回 (Client, models, open_api_models) 或 None。"""
    try:
        from alibabacloud_dysmsapi20170525.client import Client
        from alibabacloud_dysmsapi20170525 import models as dysmsapi_models
        from alibabacloud_tea_openapi import models as open_api_models
    except ImportError:
        return None
    config = open_api_models.Config(
        access_key_id=ACCESS_KEY_ID,
        access_key_secret=ACCESS_KEY_SECRET,
        endpoint="dysmsapi.aliyuncs.com",
    )
    return Client(config), dysmsapi_models


def _send_via_aliyun(phone, template_code, template_param=""):
    """调用阿里云短信 SDK 发送。返回 (ok, message, biz_id)。"""
    sdk = _sdk()
    if not sdk:
        return False, "未安装阿里云短信 SDK（alibabacloud_dysmsapi20170525）", ""
    client, dysmsapi_models = sdk
    try:
        resp = client.send_sms(dysmsapi_models.SendSmsRequest(
            phone_numbers=phone,
            sign_name=SIGN_NAME,
            template_code=template_code,
            template_param=template_param,
        ))
        if resp.body.code == "OK":
            return True, "", resp.body.biz_id or ""
        return False, resp.body.message or "未知错误", ""
    except Exception as e:
        return False, str(e), ""


def send_cookie_alert(phone):
    """发送「B站登录态失效」通知到管理员手机。返回 (ok, message)。"""
    phone = (phone or "").strip()
    if not (len(phone) == 11 and phone.isdigit()):
        return False, "管理员手机号格式不正确"
    if not (ACCESS_KEY_ID and ACCESS_KEY_SECRET and SIGN_NAME and COOKIE_ALERT_TEMPLATE_CODE):
        return False, "短信未配置（缺 AccessKey/签名/cookie 告警模板号）"
    ok, msg, _ = _send_via_aliyun(phone, COOKIE_ALERT_TEMPLATE_CODE)
    return ok, msg


def _query_send_details(client, dysmsapi_models, phone, day):
    """查某号码某天的阿里云发送明细。返回 DTO 列表，失败返回 None。"""
    try:
        resp = client.query_send_details(dysmsapi_models.QuerySendDetailsRequest(
            phone_number=phone, send_date=day, page_size=50, current_page=1))
        if resp.body.code != "OK":
            return None
        return (resp.body.to_map().get("SmsSendDetailDTOs") or {}).get("SmsSendDetailDTO") or []
    except Exception:
        return None


def _parse_bjt(s):
    try:
        return datetime.strptime(s, "%Y-%m-%d %H:%M:%S").replace(tzinfo=BJT).timestamp()
    except (TypeError, ValueError):
        return None


def check_pending_deliveries():
    """回填运营商回执时间：发出 20 秒后去阿里云查一次「什么时候到的」。

    下发快慢由运营商决定，我们能做的是把它量出来——后台「验证码」表直接显示送达耗时，
    以后再有人说「短信几分钟才到」，看板上有据可查。
    """
    if not SMS_CONFIGURED:
        return 0
    now = time.time()

    session = db.get_session()
    try:
        # 过期记录定期清掉，别让表无限长
        session.query(db.SmsCode).filter(
            db.SmsCode.expires_at < now - CODE_RETENTION_SECONDS,
        ).delete(synchronize_session=False)
        session.commit()

        pending = (session.query(db.SmsCode)
                   .filter(db.SmsCode.send_ok.is_(True),
                           db.SmsCode.delivery_checked.isnot(True),
                           db.SmsCode.created_at.isnot(None),
                           db.SmsCode.created_at <= now - DELIVERY_CHECK_MIN_AGE,
                           db.SmsCode.created_at >= now - DELIVERY_CHECK_MAX_AGE)
                   .order_by(db.SmsCode.id.desc())
                   .limit(DELIVERY_CHECK_BATCH).all())
        batch = [(r.id, r.phone, r.code, r.created_at) for r in pending]
    finally:
        session.close()
    if not batch:
        return 0

    sdk = _sdk()
    if not sdk:
        return 0
    client, dysmsapi_models = sdk

    details = {}  # (phone, day) -> DTO 列表，同一号码同一天只查一次
    updates = {}
    for row_id, phone, code, created in batch:
        key = (phone, datetime.fromtimestamp(created, tz=BJT).strftime("%Y%m%d"))
        if key not in details:
            details[key] = _query_send_details(client, dysmsapi_models, *key)
        dtos = details[key]
        if dtos is None:  # 查询本身失败，下次再试
            continue
        # 同一天可能发过多条，按短信内容里的验证码认领自己那条
        hit = next((d for d in dtos if code in (d.get("Content") or "")), None)
        if hit is None:
            updates[row_id] = {"delivery_checked": True}
            continue
        updates[row_id] = {"delivery_checked": True,
                           "delivered_at": _parse_bjt(hit.get("ReceiveDate")),
                           "err_code": hit.get("ErrCode") or "",
                           "send_ok": str(hit.get("SendStatus")) == "3"}

    for row_id, fields in updates.items():
        _mark(row_id, **fields)
    return len(updates)
