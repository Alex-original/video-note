"""业务逻辑层：与 UI 解耦，供 FastAPI 调用。

从 app.py（Gradio 版）抽离，去除所有 Gradio 依赖（gr.Error / gr.update），
抛 ServiceError 异常、返回纯数据结构。核心转换逻辑仍复用 video_to_note.py。
"""
import hashlib
import math
import os
import re
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone

import requests
from sqlalchemy import func, or_, text
from sqlalchemy.exc import IntegrityError

import db
import douyin
import payment
import sms
import video_to_note as vn

OUTDIR = vn.DATA_DIR
MAX_CONCURRENT = 4
PRICE_PER_UNIT = 0.6  # 元
UNIT_SECONDS = 900  # 15 分钟
SESSION_TTL_SECONDS = 7 * 24 * 3600  # 会话 7 天
INITIAL_BALANCE = 0.0  # 登录不再送钱；改为送 1 次免费转换（见 LOGIN_FREE_QUOTA）
# ---- 体验账户 ----
GUEST_QUOTA = 1              # 每个游客总共 1 次（一次性，不重置）
GUEST_IP_QUOTA = 6           # 同一 IP 下所有游客的总用量上限（≈6 个浏览器）
GUEST_MAX_DURATION = 2 * 3600  # 体验模式单次最长 2 小时
LOGIN_FREE_QUOTA = 1         # 登录后赠送 1 次免费转换
STALE_SECONDS = 600  # running 超时判定为 interrupted
# 可以删除的任务状态：只有已经结束的任务才允许删除（running / waiting_confirm 先停止）
TERMINAL_TASK_STATUSES = ("completed", "cancelled", "failed", "interrupted")
# 充值白名单：存数据库 recharge_whitelist 表；环境变量仅作首次启动的种子（表为空时写入）
RECHARGE_WHITELIST_ENV = [p.strip() for p in os.getenv("RECHARGE_WHITELIST", "").split(",") if p.strip()]

BJT = timezone(timedelta(hours=8))
# advisory lock 只有 PostgreSQL 有；本地用 SQLite 跑测试时跳过（不影响被测逻辑）
_IS_POSTGRES = db.engine.dialect.name == "postgresql"

# ---------- 行为事件类型（集中定义，避免散落字符串）----------
# 前端可通过 POST /api/event 上报的类型（白名单）。未知类型一律不入库，防刷库。
CLIENT_EVENT_TYPES = frozenset({
    "page_view",              # 页面浏览：还原「首页 → 提交」漏斗
    "submit_click",           # 点击开始转换
    "parse_success",          # 解析视频成功
    "recharge_click",         # 老前端已在用，必须保留兼容
    "recharge_order_created", # 充值订单创建（前端视角）
})

# 只允许服务端写入的权威事件：前端传同名类型会被上面的白名单拒绝。
EVENT_TASK_CREATED = "task_created"        # 任务创建成功（缓存命中/复用不记）
EVENT_FIRST_COMPLETE = "first_complete"    # 用户首次有任务完成
EVENT_RECHARGE_PAID = "recharge_paid"      # 支付宝真实回调确认到账（manual 不记）
SERVER_EVENT_TYPES = frozenset({
    EVENT_TASK_CREATED, EVENT_FIRST_COMPLETE, EVENT_RECHARGE_PAID,
})

# 全部事件类型（看板/分析口径用）
EVENT_TYPES = CLIENT_EVENT_TYPES | SERVER_EVENT_TYPES


class ServiceError(Exception):
    """业务异常，main.py 里转成 HTTPException。"""

    def __init__(self, message, status_code=400):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


# ---------- 停止事件 ----------
_stop_events = {}
_stop_events_lock = threading.Lock()


def _register_stop_event(task_id):
    ev = threading.Event()
    with _stop_events_lock:
        _stop_events[task_id] = ev
    return ev


def _set_stop_event(task_id):
    with _stop_events_lock:
        ev = _stop_events.get(task_id)
    if ev:
        ev.set()


_confirm_events = {}
_confirm_events_lock = threading.Lock()


def _register_confirm_event(task_id):
    ev = threading.Event()
    with _confirm_events_lock:
        _confirm_events[task_id] = ev
    return ev


def _set_confirm_event(task_id):
    with _confirm_events_lock:
        ev = _confirm_events.get(task_id)
    if ev:
        ev.set()


# ---------- 缓存去重 ----------
def _prompt_hash(merge_prompt):
    return hashlib.md5((merge_prompt or vn.DEFAULT_MERGE_PROMPT).encode("utf-8")).hexdigest()


def _note_suffix(page_numbers, merge_prompt):
    pk = "_".join(str(x) for x in sorted(page_numbers))
    return f"__p{pk}__{_prompt_hash(merge_prompt)[:6]}"


def _uniquify_note_path(path, page_numbers, merge_prompt):
    base, ext = os.path.splitext(path)
    unique_path = f"{base}{_note_suffix(page_numbers, merge_prompt)}{ext}"
    os.rename(path, unique_path)
    return unique_path


# ---------- 任务持久化 ----------
def _create_task(user_id, title, message, bvid="", page_key="", prompt_hash="",
                 preset_name="", platform="bilibili", session=None):
    """建任务。传入 session 时用调用方的事务（去重锁需要检查与建任务同事务）。"""
    own = session is None
    session = session or db.get_session()
    try:
        task = db.Task(user_id=user_id, title=title, status="running", message=message,
                       result_file="", cost=0.0, created_at=time.time(), updated_at=time.time(),
                       platform=platform, bvid=bvid, page_key=page_key, prompt_hash=prompt_hash,
                       preset_name=preset_name)
        session.add(task)
        session.flush()  # 拿到 id，但不提交——提交交给调用方（锁内）
        task_id = task.id
        if own:
            session.commit()
        return task_id
    finally:
        if own:
            session.close()


def _update_task(task_id, **kwargs):
    session = db.get_session()
    try:
        task = session.get(db.Task, task_id)
        if task:
            for k, v in kwargs.items():
                setattr(task, k, v)
            task.updated_at = time.time()
            session.commit()
    finally:
        session.close()


def _clamp_progress(value):
    """把事件里的 pct 夹到 0~1；None / 非法值返回 None，表示「保持原值不动」。"""
    if value is None:
        return None
    try:
        pct = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(pct):
        return None
    return min(1.0, max(0.0, pct))


def _count_running():
    session = db.get_session()
    try:
        return session.query(db.Task).filter(db.Task.status == "running").count()
    finally:
        session.close()


def _find_completed_note(user_id, platform, bvid, page_key, prompt_hash, session=None):
    own = session is None
    session = session or db.get_session()
    try:
        task = (session.query(db.Task)
                .filter(db.Task.user_id == user_id,
                        db.Task.platform == platform,
                        db.Task.bvid == bvid,
                        db.Task.page_key == page_key,
                        db.Task.prompt_hash == prompt_hash,
                        db.Task.status == "completed")
                .order_by(db.Task.id.desc())
                .first())
        if task and task.result_file and os.path.exists(task.result_file):
            return task.result_file
        return None
    finally:
        if own:
            session.close()


def _has_running_same(user_id, platform, bvid, page_key, prompt_hash, session=None):
    own = session is None
    session = session or db.get_session()
    try:
        return session.query(db.Task).filter(
            db.Task.user_id == user_id,
            db.Task.platform == platform,
            db.Task.bvid == bvid,
            db.Task.page_key == page_key,
            db.Task.prompt_hash == prompt_hash,
            db.Task.status == "running",
        ).count() > 0
    finally:
        if own:
            session.close()


def _dedup_lock_key(user_id, platform, bvid, page_key, prompt_hash):
    """把去重键压成一个 pg_advisory_xact_lock 用的 64 位整数。"""
    raw = f"{user_id}|{platform}|{bvid}|{page_key}|{prompt_hash}".encode("utf-8")
    return int.from_bytes(hashlib.blake2b(raw, digest_size=8).digest(), "big", signed=True)


# ---------- 计费 ----------
def calc_amount(duration_seconds):
    if duration_seconds <= 0:
        return PRICE_PER_UNIT
    units = math.ceil(duration_seconds / UNIT_SECONDS)
    return round(units * PRICE_PER_UNIT, 2)


def _get_balance(user_id, session=None):
    if not user_id:
        return 0.0
    own = session is None
    session = session or db.get_session()
    try:
        user = session.get(db.User, user_id)
        return user.balance if user else 0.0
    finally:
        if own:
            session.close()


def _charge(user_id, task_id, amount):
    session = db.get_session()
    try:
        user = session.get(db.User, user_id)
        if user:
            user.balance = round(user.balance - amount, 2)
            session.add(db.Billing(user_id=user_id, amount=-amount, type="consume",
                                   task_id=task_id, created_at=time.time()))
            session.commit()
    finally:
        session.close()


# ---------- 会话 ----------
def create_session(user_id):
    token = secrets.token_hex(32)
    now = time.time()
    session = db.get_session()
    try:
        session.add(db.Session(token=token, user_id=user_id,
                               created_at=now, expires_at=now + SESSION_TTL_SECONDS))
        session.commit()
        return token
    finally:
        session.close()


def get_user_id_by_token(token):
    if not token:
        return None
    session = db.get_session()
    try:
        s = session.query(db.Session).filter(db.Session.token == token).first()
        if not s or s.expires_at < time.time():
            return None
        return s.user_id
    finally:
        session.close()


def delete_session(token):
    if not token:
        return
    session = db.get_session()
    try:
        session.query(db.Session).filter(db.Session.token == token).delete()
        session.commit()
    finally:
        session.close()


def _insert_event(user_id, event_type):
    """向 events 表写一条事件。埋点失败只打日志、不抛异常（不能影响主流程）。"""
    if not user_id or not event_type:
        return False
    session = db.get_session()
    try:
        session.add(db.Event(user_id=user_id, type=event_type, created_at=time.time()))
        session.commit()
        return True
    except Exception as e:
        session.rollback()
        print(f"[埋点] 写入失败 user_id={user_id} type={event_type}: {type(e).__name__}: {e}", flush=True)
        return False
    finally:
        session.close()


def track_event(user_id, event_type):
    """记录前端上报的行为事件，返回 /api/event 的响应体。

    只接受 CLIENT_EVENT_TYPES 里的类型；task_created / first_complete / recharge_paid
    属于服务端权威事件，前端同名上报也按未知类型拒绝（不入库）。
    埋点失败返回 ok=False 但不影响接口本身（HTTP 仍 200）。
    """
    event_type = (event_type or "").strip()
    if event_type not in CLIENT_EVENT_TYPES:
        return {"ok": False, "reason": "unknown_type"}
    if not user_id:
        return {"ok": False, "reason": "no_user"}
    if not _insert_event(user_id, event_type):
        return {"ok": False, "reason": "write_failed"}
    return {"ok": True}


def record_task_created(user_id):
    """服务端权威事件：任务创建成功时记一条（缓存命中/复用不记）。"""
    _insert_event(user_id, EVENT_TASK_CREATED)


def record_recharge_paid(user_id):
    """服务端权威事件：支付宝真实回调确认到账时记一条（manual 模拟支付不记）。"""
    _insert_event(user_id, EVENT_RECHARGE_PAID)


def record_first_complete(user_id, task_id):
    """服务端权威事件：用户第一次有任务完成时记一条，后续完成不再记。

    独立事务内先锁 users 行（PostgreSQL SELECT ... FOR UPDATE；SQLite 本地调试无锁），
    再统计该用户「除本任务外」的 completed 任务数，只有 0 条才写事件。
    并发下后到的事务会等前一个提交，所以不会重复记；判断与插入在同一事务内完成。
    极端时序下宁可少记（两个都判成「已有完成」）也不重复记。
    埋点异常只打日志，不影响任务完成。
    """
    if not user_id or not task_id:
        return False
    session = db.get_session()
    try:
        (session.query(db.User)
         .filter(db.User.id == user_id)
         .with_for_update()
         .first())
        other_completed = (session.query(db.Task)
                           .filter(db.Task.user_id == user_id,
                                   db.Task.status == "completed",
                                   db.Task.id != task_id)
                           .count())
        if other_completed:
            session.rollback()  # 不是首次完成，释放行锁即可
            return False
        session.add(db.Event(user_id=user_id, type=EVENT_FIRST_COMPLETE,
                             created_at=time.time()))
        session.commit()
        return True
    except Exception as e:
        session.rollback()
        print(f"[埋点] first_complete 写入失败 user_id={user_id} task_id={task_id}: "
              f"{type(e).__name__}: {e}", flush=True)
        return False
    finally:
        session.close()


def _to_bool(value):
    """管理端编辑用的布尔转换：接受 true/false、1/0、yes/no 等常见写法。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "y", "on", "是"):
        return True
    if text in ("0", "false", "no", "n", "off", "否", ""):
        return False
    raise ValueError(f"无法解析为布尔值: {value}")


# 管理员可直接编辑的表和字段（白名单，防止误改 id/token/时间戳等）
EDITABLE_FIELDS = {
    "users": {"balance": float, "phone": str, "is_internal": _to_bool},
    "tasks": {"status": str, "title": str},
    "orders": {"status": str},
    "billing": {"amount": float, "type": str},
    "feedback": {"category": str, "content": str},
}

_MODELS = {
    "users": db.User, "tasks": db.Task, "orders": db.Order,
    "billing": db.Billing, "feedback": db.Feedback,
}


def admin_update_row(table, row_id, updates):
    """管理员直接修改某条记录的可编辑字段。updates: {column: value}。"""
    if table not in EDITABLE_FIELDS:
        raise ServiceError("该表不支持编辑")
    model = _MODELS[table]
    session = db.get_session()
    try:
        row = session.get(model, row_id)
        if not row:
            raise ServiceError("记录不存在", status_code=404)
        for column, value in (updates or {}).items():
            if column not in EDITABLE_FIELDS[table]:
                raise ServiceError(f"字段「{column}」不支持编辑")
            caster = EDITABLE_FIELDS[table][column]
            try:
                value = caster(value)
            except (TypeError, ValueError):
                raise ServiceError(f"字段「{column}」值格式不正确")
            setattr(row, column, value)
        session.commit()
        return {"ok": True}
    finally:
        session.close()


def admin_task_file(task_id):
    """管理端下载某任务的笔记文件。返回 (磁盘路径, 建议的下载文件名)。

    只认库里存的 result_file，并且校验它确实落在数据目录内（防越权读任意文件）。
    """
    session = db.get_session()
    try:
        task = session.get(db.Task, task_id)
        if not task or not task.result_file:
            raise ServiceError("该任务没有可下载的文档", status_code=404)
        path = task.result_file
        title = task.title or ""
        page_key = task.page_key or ""
        preset = task.preset_name or ""
    finally:
        session.close()
    real = os.path.realpath(path)
    root = os.path.realpath(OUTDIR)
    if not real.startswith(root + os.sep) or not os.path.exists(real):
        raise ServiceError("文档不存在或已被清理", status_code=404)

    # 磁盘上的文件名带 __p1__6bbbdd 这种内部去重后缀，给人看不友好。
    # 下载时换成「标题_P分P_标签.md」，管理员一眼认出是哪个视频哪个标签。
    def clean(s):
        return re.sub(r'[/\\:*?"<>|\x00-\x1f]', "_", s).strip()

    bits = [clean(title) or f"task_{task_id}"]
    if page_key:
        bits.append("P" + page_key.replace(",", "-"))
    if preset:
        bits.append(clean(preset))
    return real, "_".join(bits) + ".md"


def admin_adjust_balance(phone, delta):
    """管理员手动调整余额（正=加，负=减），写 billing 流水。"""
    phone = (phone or "").strip()
    if not phone:
        raise ServiceError("请输入手机号")
    try:
        delta = float(delta)
    except (TypeError, ValueError):
        raise ServiceError("调整金额格式不正确")
    if delta == 0:
        raise ServiceError("调整金额不能为 0")
    session = db.get_session()
    try:
        user = session.query(db.User).filter(db.User.phone == phone).first()
        if not user:
            raise ServiceError("用户不存在", status_code=404)
        user.balance = round(user.balance + delta, 2)
        btype = "recharge" if delta > 0 else "consume"
        session.add(db.Billing(user_id=user.id, amount=delta, type=btype, created_at=time.time()))
        session.commit()
        return {"phone": phone, "balance": user.balance}
    finally:
        session.close()


def submit_feedback(user_id, content, category="问题反馈"):
    """用户意见反馈。"""
    content = (content or "").strip()
    if not content:
        raise ServiceError("反馈内容不能为空")
    if len(content) > 2000:
        raise ServiceError("反馈内容过长（最多 2000 字）")
    session = db.get_session()
    try:
        session.add(db.Feedback(user_id=user_id, category=category,
                                content=content, created_at=time.time()))
        session.commit()
    finally:
        session.close()
    return {"ok": True}


def update_bili_cookie(cookie_text):
    """更新 B站 cookie 文件（管理后台）。返回 (ok, message)。"""
    cookie_text = (cookie_text or "").strip()
    if not cookie_text:
        raise ServiceError("cookie 内容为空")
    if "SESSDATA" not in cookie_text:
        raise ServiceError("cookie 格式不正确：缺少 SESSDATA 字段")
    path = vn.BILI_COOKIES_FILE
    if not path:
        raise ServiceError("服务端未配置 BILI_COOKIES_FILE 路径")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(cookie_text)
    invalidate_bili_status_cache()
    uname = _verify_bili_login(path)
    if uname:
        return {"ok": True, "message": f"已更新，当前登录账号：{uname}"}
    return {"ok": True, "message": "已写入，但未能验证登录（cookie 可能已失效）"}


def _verify_bili_login(cookie_path):
    """用 cookie 文件调 B站 nav 接口，返回登录昵称或 None。"""
    try:
        import requests
        cookies = {}
        for line in open(cookie_path, encoding="utf-8"):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) >= 7:
                cookies[parts[5]] = parts[6]
        r = requests.get("https://api.bilibili.com/x/web-interface/nav",
                         cookies=cookies,
                         headers={"User-Agent": "Mozilla/5.0", "Referer": "https://www.bilibili.com"},
                         timeout=10)
        data = r.json().get("data", {})
        if data.get("isLogin"):
            return data.get("uname") or str(data.get("mid"))
        return None
    except Exception:
        return None


def _check_bili_login_state(cookie_path):
    """检查 cookie 登录态，区分「明确未登录」与「检查失败」。返回 (state, uname)，state ∈ ok/invalid/error。"""
    try:
        import requests
        cookies = {}
        for line in open(cookie_path, encoding="utf-8"):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) >= 7:
                cookies[parts[5]] = parts[6]
        r = requests.get("https://api.bilibili.com/x/web-interface/nav",
                         cookies=cookies,
                         headers={"User-Agent": "Mozilla/5.0", "Referer": "https://www.bilibili.com"},
                         timeout=10)
        data = r.json().get("data", {})
        if data.get("isLogin"):
            return "ok", data.get("uname") or str(data.get("mid"))
        return "invalid", None
    except Exception:
        return "error", None


# ---------- B站 扫码登录 + 登录态检测 ----------
_BILI_STATUS_CACHE = {"logged_in": None, "uname": "", "checked_at": 0, "state": "error"}
_BILI_STATUS_LOCK = threading.Lock()
BILI_CHECK_INTERVAL = 6 * 3600  # 后台定时检查间隔（6 小时）
BILI_STATUS_TTL = 300  # 登录态缓存有效期（5 分钟）
COOKIE_ALERT_PHONE = os.getenv("COOKIE_ALERT_PHONE", "").strip()  # 失效时短信通知的管理员手机号
COOKIE_ALERT_INTERVAL = 24 * 3600  # 同一失效期间短信提醒的最小间隔（1 天）
_cookie_alert_last_ts = 0  # 上次发送 cookie 失效短信的时间戳


def bili_qr_generate():
    """生成 B站 扫码登录二维码。返回 (qrcode_key, url)。"""
    import requests
    r = requests.get(
        "https://passport.bilibili.com/x/passport-login/web/qrcode/generate",
        headers={"User-Agent": "Mozilla/5.0", "Referer": "https://www.bilibili.com"},
        timeout=15,
    )
    data = r.json()
    if data.get("code") != 0 or not data.get("data"):
        raise ServiceError(f"生成二维码失败：{data.get('message', '未知错误')}")
    return data["data"]["qrcode_key"], data["data"]["url"]


def _extract_auth_from_poll(r, data):
    """从扫码确认响应提取登录 cookie（兼容新旧格式）。返回 {name: value}。"""
    cookies = {}
    # 1. Set-Cookie 响应头（新版：cookie 直接由响应头下发）
    for c in r.cookies:
        if c.name and c.value:
            cookies[c.name] = c.value
    # 2. JSON body 里的 cookie_info.cookies 数组（新版）
    cookie_info = data.get("cookie_info") or {}
    for c in cookie_info.get("cookies") or []:
        name = c.get("name"); value = c.get("value")
        if name and value:
            cookies[name] = value
    # 3. 旧版：crossDomain url 的查询参数里带 SESSDATA 等
    if data.get("url"):
        for k, v in _parse_qr_confirm_url(data["url"]).items():
            cookies[k] = v
    return cookies


def bili_qr_poll(qrcode_key):
    """轮询扫码状态。返回 (status, message, auth)；确认成功时 auth 为解析出的 cookie dict，不写文件。"""
    import requests
    r = requests.get(
        "https://passport.bilibili.com/x/passport-login/web/qrcode/poll",
        params={"qrcode_key": qrcode_key},
        headers={"User-Agent": "Mozilla/5.0", "Referer": "https://passport.bilibili.com/login",
                 "Cookie": "SESSDATA="},
        timeout=15,
    )
    data = r.json().get("data") or {}
    code = data.get("code")
    if code == 86101:
        return "pending", "未扫码", None
    if code == 86090:
        return "scanned", "已扫码，请在手机上确认", None
    if code == 86038:
        return "expired", "二维码已过期，请重新生成", None
    if code == 0:
        auth = _extract_auth_from_poll(r, data)
        if auth.get("SESSDATA"):
            return "confirmed", "确认成功", auth
        print(f"[B站扫码] 确认成功但未解析到 cookie，data={data}", flush=True)
        print(f"[B站扫码] Set-Cookie={dict(r.cookies)}", flush=True)
        return "error", "确认成功但未解析到 SESSDATA", None
    return "error", data.get("message") or "扫码失败", None


def admin_bili_qr_poll(qrcode_key):
    """管理员扫码登录轮询：确认成功后写全局 cookie 文件。"""
    status, message, auth = bili_qr_poll(qrcode_key)
    if status == "confirmed":
        _write_bili_cookie_from_qr(auth)
        invalidate_bili_status_cache()
        uname = _verify_bili_login(vn.BILI_COOKIES_FILE)
        message = f"登录成功：{uname}" if uname else "登录成功"
    return status, message


def user_bili_qr_poll(user_id, qrcode_key):
    """用户扫码登录轮询：确认成功后保存到该用户。"""
    status, message, auth = bili_qr_poll(qrcode_key)
    if status == "confirmed":
        save_user_bili_cookie(user_id, auth)
        uname = _verify_bili_login(_user_bili_cookie_path(user_id))
        message = f"登录成功：{uname}" if uname else "登录成功"
    return status, message


def _parse_qr_confirm_url(url):
    """从确认后的 crossDomain URL 解析登录 cookie（保留 URL 编码原样）。"""
    from urllib.parse import urlparse
    result = {}
    for pair in urlparse(url).query.split("&"):
        if "=" in pair:
            k, v = pair.split("=", 1)
            result[k] = v
    return result


def _read_device_cookies(path):
    """从现有 cookie 文件读设备指纹 cookie（buvid3/buvid4/b_nut/_uuid/buvid_fp）。"""
    device = {}
    try:
        for line in open(path, encoding="utf-8"):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) >= 7 and parts[0] == ".bilibili.com" and parts[5] in (
                    "buvid3", "buvid4", "b_nut", "_uuid", "buvid_fp"):
                device[parts[5]] = parts[6]
    except Exception:
        pass
    return device


def _fetch_buvid():
    """从 B站 finger/spi 接口取 buvid3/buvid4（WBI 反爬必需，缺失时兜底）。"""
    import requests
    try:
        r = requests.get("https://api.bilibili.com/x/frontend/finger/spi",
                         headers={"User-Agent": "Mozilla/5.0", "Referer": "https://www.bilibili.com"},
                         timeout=10)
        d = r.json().get("data", {}) or {}
        return {"buvid3": d.get("b_3", ""), "buvid4": d.get("b_4", "")}
    except Exception:
        return {}


def _build_bili_cookie_text(auth, existing_path=None):
    """根据扫码登录结果构建 Netscape cookie 文本（认证 cookie + 设备指纹）。"""
    device = {}
    if existing_path:
        device = _read_device_cookies(existing_path)
    for k, v in _fetch_buvid().items():
        if v:
            device[k] = v

    expires = auth.get("Expires") or "1800000000"
    lines = ["# Netscape HTTP Cookie File", "# 由扫码登录生成"]
    for name in ("buvid3", "buvid4", "b_nut", "_uuid", "buvid_fp"):
        val = device.get(name)
        if val:
            lines.append(f".bilibili.com\tTRUE\t/\tTRUE\t{expires}\t{name}\t{val}")
    for name in ("SESSDATA", "DedeUserID", "DedeUserID__ckMd5", "bili_jct"):
        val = auth.get(name)
        if val:
            lines.append(f".bilibili.com\tTRUE\t/\tTRUE\t{expires}\t{name}\t{val}")
    return "\n".join(lines) + "\n"


def _write_bili_cookie_from_qr(auth):
    """管理员扫码登录：写全局 cookie 文件。"""
    path = vn.BILI_COOKIES_FILE
    if not path:
        raise ServiceError("服务端未配置 BILI_COOKIES_FILE 路径")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    text = _build_bili_cookie_text(auth, existing_path=path)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def _user_bili_cookie_path(user_id):
    """该用户自己的 B站 cookie 文件路径。"""
    return os.path.join(OUTDIR, str(user_id), "user_bili_cookie.txt")


def save_user_bili_cookie(user_id, auth):
    """用户扫码登录：保存 cookie 文本到 DB，并写 per-user 文件供 yt-dlp 使用。"""
    text = _build_bili_cookie_text(auth, existing_path=vn.BILI_COOKIES_FILE)
    session = db.get_session()
    try:
        user = session.get(db.User, user_id)
        if not user:
            raise ServiceError("用户不存在", status_code=404)
        user.bili_cookie = text
        session.commit()
    finally:
        session.close()
    path = _user_bili_cookie_path(user_id)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def clear_user_bili_cookie(user_id):
    """用户退出自己的 B站 登录，回退到共享 cookie。"""
    session = db.get_session()
    try:
        user = session.get(db.User, user_id)
        if user:
            user.bili_cookie = ""
            session.commit()
    finally:
        session.close()
    path = _user_bili_cookie_path(user_id)
    if os.path.exists(path):
        os.remove(path)
    return {"ok": True}


# ---------- 抖音 cookie（全局共享，不分用户）----------
# 抖音的 cookie 是匿名的、不绑账号也不绑 IP，所有用户共用一份即可，
# 所以这里没有 B站 那套 per-user 的复杂度。
def _douyin_browser_available():
    """自动刷新能不能用：装了 playwright 且浏览器已下载。"""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return False
    try:
        with sync_playwright() as p:
            return os.path.exists(p.chromium.executable_path)
    except Exception:
        return False


def douyin_cookie_status():
    """抖音 cookie 状态，给后台看。

    只做本地判断（文件在不在、关键字段全不全），不额外发请求——
    真正的失效检测发生在解析时，那时会自动刷新。
    """
    cookies = douyin.load_cookies()
    state = "missing"
    if cookies:
        state = "ok" if douyin.cookies_look_valid(cookies) else "invalid"
    return {
        "state": state,
        "count": len(cookies),
        "has_s_v_web_id": bool(cookies.get("s_v_web_id")),
        "has_ttwid": bool(cookies.get("ttwid")),
        "updated_at": os.path.getmtime(douyin.DOUYIN_COOKIES_FILE)
                      if os.path.exists(douyin.DOUYIN_COOKIES_FILE) else 0,
        "browser_available": _douyin_browser_available(),
    }


def update_douyin_cookie(text):
    """手动粘贴抖音 cookie（兜底路径）。

    两种格式都收：浏览器 F12 复制的请求头格式，和 Netscape 文件格式。
    """
    cookies = douyin.parse_cookie_text(text)
    if not cookies:
        raise ServiceError("没能从这段文本里解析出 cookie，请检查是否复制完整")
    if not douyin.cookies_look_valid(cookies):
        raise ServiceError("这段 cookie 里缺少 s_v_web_id / ttwid，解析抖音时会失败")
    douyin.save_cookies(cookies)
    return {"ok": True, "count": len(cookies), "message": f"已保存 {len(cookies)} 个 cookie"}


def refresh_douyin_cookie():
    """手动触发一次浏览器刷新（后台按钮）。"""
    try:
        cookies = douyin.ensure_cookies(force=True)
    except douyin.DouyinError as e:
        raise ServiceError(str(e), status_code=502)
    return {"ok": True, "count": len(cookies),
            "message": f"已通过浏览器获取 {len(cookies)} 个 cookie"}


def get_effective_bili_cookie(user_id):
    """返回该用户生效的 cookie 文件路径；无则返回 None（走共享）。"""
    session = db.get_session()
    try:
        user = session.get(db.User, user_id)
        text = (user.bili_cookie or "").strip() if user else ""
    finally:
        session.close()
    if not text:
        return None
    path = _user_bili_cookie_path(user_id)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    return path


def check_user_bili_status(user_id):
    """返回该用户当前生效 cookie 的登录态：{logged_in, uname, source, state}。

    state ∈ ok / invalid / error（error=检查失败/超时，前端不据此提示，避免误报）。
    """
    cookie_file = get_effective_bili_cookie(user_id)
    if cookie_file:
        state, uname = _check_bili_login_state(cookie_file)
        return {"logged_in": state == "ok", "uname": uname or "", "source": "user", "state": state}
    state, uname = _check_bili_login_state(vn.BILI_COOKIES_FILE)
    return {"logged_in": state == "ok", "uname": uname or "", "source": "shared", "state": state}


def invalidate_bili_status_cache():
    """共享 cookie 变更后清空登录态缓存，让状态立即可见。"""
    global _BILI_STATUS_CACHE
    with _BILI_STATUS_LOCK:
        _BILI_STATUS_CACHE = {"logged_in": None, "uname": "", "checked_at": 0, "state": "error"}


def check_bili_login_status(force=False):
    """检查 B站 共享 cookie 登录态（带缓存）。返回 dict：{logged_in, uname, checked_at, state}。

    state ∈ ok / invalid / error（error=检查失败/超时）。
    """
    global _BILI_STATUS_CACHE
    now = time.time()
    with _BILI_STATUS_LOCK:
        cached = dict(_BILI_STATUS_CACHE)
    if not force and cached.get("logged_in") is not None and now - cached["checked_at"] < BILI_STATUS_TTL:
        return cached
    state, uname = _check_bili_login_state(vn.BILI_COOKIES_FILE)
    status = {"logged_in": state == "ok", "uname": uname or "", "checked_at": now, "state": state}
    with _BILI_STATUS_LOCK:
        _BILI_STATUS_CACHE = status
    return dict(status)


def _bili_status_worker():
    """后台线程：定时检查 B站 登录态，失效时短信通知管理员（限频）。"""
    global _cookie_alert_last_ts
    while True:
        time.sleep(BILI_CHECK_INTERVAL)
        try:
            status = check_bili_login_status(force=True)
            if status["logged_in"]:
                # 恢复后重置，下次失效能立即提醒
                _cookie_alert_last_ts = 0
                continue
            now = time.time()
            if COOKIE_ALERT_PHONE and now - _cookie_alert_last_ts > COOKIE_ALERT_INTERVAL:
                _cookie_alert_last_ts = now
                ok, msg = sms.send_cookie_alert(COOKIE_ALERT_PHONE)
                if ok:
                    print(f"[B站登录态] Cookie 已失效，已短信通知 {COOKIE_ALERT_PHONE}", flush=True)
                else:
                    print(f"[B站登录态] Cookie 已失效，短信通知失败：{msg}", flush=True)
            else:
                print("[B站登录态] Cookie 已失效，请及时扫码登录", flush=True)
        except Exception as e:
            print(f"[B站登录态] 检查失败: {e}", flush=True)


def start_bili_status_worker():
    """启动 B站 登录态定时检查线程（幂等）。"""
    for t in threading.enumerate():
        if t.name == "bili-status-worker":
            return
    t = threading.Thread(target=_bili_status_worker, name="bili-status-worker", daemon=True)
    t.start()


# ---------- 短信送达回执 ----------
SMS_DELIVERY_CHECK_INTERVAL = 20  # 秒


def _sms_delivery_worker():
    """后台线程：回填验证码的运营商回执时间（看板「验证码」表能看到送达耗时）。"""
    while True:
        time.sleep(SMS_DELIVERY_CHECK_INTERVAL)
        try:
            n = sms.check_pending_deliveries()
            if n:
                print(f"[短信回执] 回填 {n} 条送达状态", flush=True)
        except Exception as e:
            print(f"[短信回执] 检查失败: {e}", flush=True)


def start_sms_delivery_worker():
    """启动短信送达回执线程（幂等）。"""
    for t in threading.enumerate():
        if t.name == "sms-delivery-worker":
            return
    threading.Thread(target=_sms_delivery_worker, name="sms-delivery-worker", daemon=True).start()


# ---------- 登录 ----------
# 验证码只有 6 位（100 万组合），失败无限制就能被穷举；这里按手机号 + 来源 IP
# 双维度计数并锁定。单实例 uvicorn 用内存计数即可（重启清零可接受）；同步路由
# 跑在线程池里，状态读写必须加锁。失败日志只记打码手机号 / IP / 次数，绝不记码。
LOGIN_ATTEMPT_WINDOW_SECONDS = 600  # 计数窗口：10 分钟
LOGIN_FAILS_TO_INVALIDATE = 3       # 同号连续失败 3 次 → 作废当前验证码
LOGIN_MAX_ATTEMPTS_PHONE = 5        # 同号 10 分钟内失败 5 次 → 锁 10 分钟
LOGIN_MAX_ATTEMPTS_IP = 20          # 同 IP 10 分钟内失败 20 次 → 锁 10 分钟
LOGIN_LOCK_SECONDS = 600            # 锁定时长（测试会临时改小以验证自动恢复）
LOGIN_LOCK_MESSAGE = "尝试次数过多，请 10 分钟后再试"
LOGIN_IP_LOCK_MESSAGE = "当前网络尝试次数过多，请 10 分钟后再试"
LOGIN_CODE_INVALID_MESSAGE = "验证码错误或已过期"
LOGIN_CODE_INVALIDATED_MESSAGE = "验证码错误次数过多，请重新发送验证码后再试"

_login_guard_lock = threading.Lock()
_login_phone_state = {}  # phone -> {"fails": [ts, ...], "locked_until": float}
_login_ip_state = {}     # ip    -> {"fails": [ts, ...], "locked_until": float}


def _prune_login_fails(entry, now):
    """丢掉计数窗口外的旧失败记录。"""
    cutoff = now - LOGIN_ATTEMPT_WINDOW_SECONDS
    if entry["fails"] and entry["fails"][0] <= cutoff:
        entry["fails"] = [t for t in entry["fails"] if t > cutoff]


def _login_state_entry(store, key, now):
    """取（或新建）某个 key 的计数状态；锁已到期则整条清掉、重新计数。"""
    entry = store.get(key)
    if entry and entry["locked_until"] and entry["locked_until"] <= now:
        store.pop(key, None)
        entry = None
    if entry is None:
        entry = {"fails": [], "locked_until": 0.0}
        store[key] = entry
    _prune_login_fails(entry, now)
    return entry


def _purge_stale_login_states(store, now):
    """状态表过大时清掉已过期且无锁的条目，防止随机手机号把内存撑爆。"""
    cutoff = now - LOGIN_ATTEMPT_WINDOW_SECONDS
    for key in [k for k, e in store.items()
                if not e["locked_until"] and all(t <= cutoff for t in e["fails"])]:
        store.pop(key, None)


def _check_login_locks(phone, ip):
    """锁定期内直接 429（手机号 / IP 任一命中）；锁到期自动清理。"""
    now = time.time()
    with _login_guard_lock:
        for store, key, message in (
            (_login_phone_state, phone, LOGIN_LOCK_MESSAGE),
            (_login_ip_state, ip, LOGIN_IP_LOCK_MESSAGE),
        ):
            if not key:
                continue
            entry = store.get(key)
            if not entry:
                continue
            if entry["locked_until"] > now:
                raise ServiceError(message, status_code=429)
            if entry["locked_until"]:
                store.pop(key, None)


def _record_login_failure(phone, ip):
    """记录一次验证码校验失败，返回 {phone_fails, ip_fails, invalidated}。

    达到 3 次作废该号当前验证码；达到 5 次（号）/ 20 次（IP）上锁。作废要写库，
    放在锁外做，避免拿着计数锁做 I/O。
    """
    now = time.time()
    lock_seconds = LOGIN_LOCK_SECONDS
    with _login_guard_lock:
        for store in (_login_phone_state, _login_ip_state):
            if len(store) > 5000:
                _purge_stale_login_states(store, now)
        entry = _login_state_entry(_login_phone_state, phone, now)
        entry["fails"].append(now)
        phone_fails = len(entry["fails"])
        phone_locked_now = False
        if phone_fails >= LOGIN_MAX_ATTEMPTS_PHONE and not entry["locked_until"]:
            entry["locked_until"] = now + lock_seconds
            phone_locked_now = True
        ip_fails = 0
        ip_locked_now = False
        if ip:
            ip_entry = _login_state_entry(_login_ip_state, ip, now)
            ip_entry["fails"].append(now)
            ip_fails = len(ip_entry["fails"])
            if ip_fails >= LOGIN_MAX_ATTEMPTS_IP and not ip_entry["locked_until"]:
                ip_entry["locked_until"] = now + lock_seconds
                ip_locked_now = True

    should_invalidate = (phone_fails >= LOGIN_FAILS_TO_INVALIDATE
                         and phone_fails % LOGIN_FAILS_TO_INVALIDATE == 0)
    invalidated = sms.invalidate_codes(phone) if should_invalidate else 0
    action = f"invalidate_codes({invalidated})" if should_invalidate else "wrong_code"
    print(
        f"[LOGIN-AUTH] 验证码校验失败 phone={sms.mask_phone(phone)} ip={ip or '-'} "
        f"fails={phone_fails}/{LOGIN_MAX_ATTEMPTS_PHONE} "
        f"ip_fails={ip_fails}/{LOGIN_MAX_ATTEMPTS_IP} action={action}",
        flush=True,
    )
    if phone_locked_now:
        print(
            f"[LOGIN-AUTH] 手机号验证码失败次数过多，已锁定 phone={sms.mask_phone(phone)} "
            f"ip={ip or '-'} fails={phone_fails} lock_seconds={lock_seconds:g}",
            flush=True,
        )
    if ip_locked_now:
        print(
            f"[LOGIN-AUTH] IP 验证码失败次数过多，已锁定 ip={ip} fails={ip_fails} "
            f"lock_seconds={lock_seconds:g}",
            flush=True,
        )
    return {"phone_fails": phone_fails, "ip_fails": ip_fails,
            "invalidated": invalidated}


def _reset_login_attempts(phone, ip):
    """登录成功：清零该手机号及来源 IP 的失败计数。"""
    with _login_guard_lock:
        _login_phone_state.pop(phone, None)
        if ip:
            _login_ip_state.pop(ip, None)


def send_code(phone, ip=""):
    ok, msg = sms.send_code(phone, ip)
    if not ok:
        raise ServiceError(msg)
    return msg


def _merge_guest_tasks(session, guest_ids, user_id):
    """把游客行（可能有多行影子行）的任务迁到登录账号，返回实际搬动的条数。

    逐条用 SAVEPOINT：撞 uniq_task_running（同一视频已有进行中任务）时只跳过那一条，
    不能整批回滚把前面的也丢掉。只改 user_id 已是登录账号的行不会被查出来，所以重复
    登录不会重复搬（幂等）。事务由 _merge_guest_accounts 统一提交，这样 advisory lock
    能一直持有到整轮合并结束。
    """
    moved = 0
    for guest_id in guest_ids:
        tasks = (session.query(db.Task)
                 .filter(db.Task.user_id == guest_id)
                 .order_by(db.Task.id)
                 .all())
        for t in tasks:
            try:
                with session.begin_nested():
                    t.user_id = user_id
                moved += 1
            except IntegrityError:
                continue
    return moved


# 影子游客行上可能挂着引用的表（都要归并到登录账号，否则删行会撞外键）
_GUEST_REF_MODELS = (
    db.Event, db.Billing, db.Session, db.Preset, db.Order, db.Feedback,
)


def _merge_guest_refs(session, guest_ids, user_id):
    """把影子游客行上的其它引用（事件/账单/会话/标签/订单/反馈）改挂到登录账号。

    返回 {表名: 搬迁条数}。先归并引用再删行，能避免外键报错丢掉数据。
    """
    counts = {}
    for model in _GUEST_REF_MODELS:
        total = 0
        for guest_id in guest_ids:
            try:
                with session.begin_nested():
                    total += (session.query(model)
                              .filter(model.user_id == guest_id)
                              .update({model.user_id: user_id}, synchronize_session=False))
            except IntegrityError:
                continue
        counts[model.__tablename__] = total
    return counts


def _drop_guest_rows(session, guest_ids):
    """删除已经并空的影子游客行，返回 (删除数, 降级数)。

    删不掉（仍有外键引用）时把 guest_key 置 NULL 保留行，绝不为清理丢数据。
    """
    deleted = downgraded = 0
    for guest_id in guest_ids:
        try:
            with session.begin_nested():
                session.query(db.User).filter(db.User.id == guest_id).delete(
                    synchronize_session=False)
            deleted += 1
            continue
        except IntegrityError as e:
            print(f"[登录合并] 影子游客行 {guest_id} 删除失败（外键引用），改为置空 guest_key：{e}",
                  flush=True)
        except Exception as e:
            print(f"[登录合并] 影子游客行 {guest_id} 删除异常，改为置空 guest_key：{e}", flush=True)
        try:
            with session.begin_nested():
                session.query(db.User).filter(db.User.id == guest_id).update(
                    {db.User.guest_key: None}, synchronize_session=False)
            downgraded += 1
        except Exception as e:
            print(f"[登录合并] 影子游客行 {guest_id} 降级失败，保留原样：{e}", flush=True)
    return deleted, downgraded


def _merge_guest_accounts(session, guest_key, user_id):
    """把该 guest_key 下**所有**游客行的数据并进登录账号，返回实际搬动的任务数。

    以前只取 .first() 一行：命中的是空行时，另一个影子行里的任务就漏搬，用户看到的
    就是「体验任务消失」（生产：游客 168 的任务 205 至今留在游客名下）。现在遍历全部
    游客行，搬完任务再归并其它引用。

    canonical（= get_or_create_guest 会命中的那行，即 id 最小）**保留不删**，只把
    quota_used 封顶，其它影子行才删除。原因：如果把游客行全删了，用户退出登录后同一个
    guest_key 会重新建号、又白拿 GUEST_QUOTA 次体验额度，GUEST_IP_QUOTA 的合计也会被
    重置；保留已用完额度的 canonical 行（含 ip）就把这条路堵上了。
    重复登录时任务已是登录账号的、影子行已删，只剩 quota 封顶这一步幂等操作。
    """
    _lock_guest_key(session, guest_key)
    guests = (session.query(db.User)
              .filter(db.User.guest_key == guest_key,
                      db.User.is_guest == True,
                      db.User.id != user_id)
              .order_by(db.User.id)
              .all())
    # 先取出 id / 配额：后面 commit 会让 ORM 对象过期，删行后再读属性会报 ObjectDeletedError
    guest_ids = [g.id for g in guests]
    if not guest_ids:
        return 0
    canonical_id = guest_ids[0]   # get_or_create_guest 命中的就是它，保留
    shadow_ids = guest_ids[1:]    # 其余影子行合并完删除
    quota_sum = sum((g.quota_used or 0) for g in guests)
    quota_total = guests[0].quota_total or GUEST_QUOTA
    quota_after = min(quota_sum, quota_total)
    try:
        moved = _merge_guest_tasks(session, guest_ids, user_id)
        refs = _merge_guest_refs(session, guest_ids, user_id)
        session.query(db.User).filter(db.User.id == canonical_id).update(
            {db.User.quota_used: quota_after}, synchronize_session=False)
        deleted, downgraded = _drop_guest_rows(session, shadow_ids)
        session.commit()
    except Exception:
        session.rollback()
        raise
    print(f"[登录合并] guest_key={guest_key} → user_id={user_id} "
          f"canonical=#{canonical_id}(保留) 影子行={shadow_ids} 搬任务={moved} "
          f"其它引用={refs} 配额={quota_sum}→{quota_after} "
          f"删除行={deleted} 降级行={downgraded}", flush=True)
    return moved


def login(phone, code, guest_key="", ip=""):
    phone = (phone or "").strip()
    code = (code or "").strip()
    ip = (ip or "").strip()
    if not phone:
        raise ServiceError("请输入手机号")
    if not (len(phone) == 11 and phone.isdigit()):
        raise ServiceError("手机号格式不正确")
    if not code:
        raise ServiceError("请输入验证码")
    # 锁定检查在验码之前：锁定期内即使验证码正确也拒绝，避免攻击者用「正确码
    # 是否通过」探测锁定状态，也避免锁内继续消耗尝试次数。
    _check_login_locks(phone, ip)
    if not sms.verify_code(phone, code):
        info = _record_login_failure(phone, ip)
        if info["phone_fails"] >= LOGIN_FAILS_TO_INVALIDATE:
            # 达到作废阈值后统一提示重新发码，别只说「验证码错误」让用户反复试
            raise ServiceError(LOGIN_CODE_INVALIDATED_MESSAGE)
        raise ServiceError(LOGIN_CODE_INVALID_MESSAGE)
    # 成功即清零该手机号与来源 IP 的失败计数（用户正常登录不该被历史失败连累）
    _reset_login_attempts(phone, ip)

    merged_tasks = 0
    session = db.get_session()
    try:
        user = session.query(db.User).filter(db.User.phone == phone).first()
        if not user:
            # 新用户：不送钱，送 1 次免费转换
            user = db.User(phone=phone, balance=INITIAL_BALANCE,
                           free_quota=LOGIN_FREE_QUOTA, created_at=time.time())
            session.add(user)
            session.commit()
        user_id = user.id
        # 把当前浏览器的游客任务合并到登录账号
        guest_key = (guest_key or "").strip()
        if guest_key:
            try:
                merged_tasks = _merge_guest_accounts(session, guest_key, user_id)
            except Exception as e:
                # 合并失败不能让用户登不进来；打出日志，下次登录会接着搬（幂等）
                session.rollback()
                print(f"[登录合并] 失败（登录继续）：guest_key={guest_key} "
                      f"user_id={user_id} {e}", flush=True)
    finally:
        session.close()

    token = create_session(user_id)
    whitelist = _get_recharge_whitelist()
    blacklist = _get_recharge_blacklist()
    can_recharge = phone not in blacklist and (not whitelist or phone in whitelist)
    q = guest_quota_info(user_id) or {}
    return {"token": token, "phone": phone, "can_recharge": can_recharge,
            "free_quota": q.get("free_quota", 0), "balance": q.get("balance", 0.0),
            # 本次登录实际搬过来的体验任务数，前端用来提示「已同步 N 个体验任务」
            "merged_tasks": int(merged_tasks or 0)}


# ---------- 体验账户（游客）----------
def _find_guest(session, guest_key):
    """按 guest_key 取游客行（确定性：统一取 id 最小的那一行）。

    以前是裸 .first()，没有 ORDER BY：命中的行由执行计划决定（生产是 Bitmap Heap
    Scan），行顺序会随更新/VACUUM 变化——同一个浏览器两次刷新可能看到不同账户。
    """
    return (session.query(db.User)
            .filter(db.User.guest_key == guest_key, db.User.is_guest == True)
            .order_by(db.User.id)
            .first())


def _lock_guest_key(session, guest_key):
    """把同一 guest_key 的「查游客 + 建游客」串行化（事务级 advisory lock）。

    锁随事务结束（commit/rollback）自动释放。SQLite 没有 advisory lock，本地调试跳过。
    """
    if not _IS_POSTGRES:
        return
    session.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"),
                    {"k": f"guest_key|{guest_key}"})


def get_or_create_guest(guest_key, ip):
    """按浏览器标识找游客账户；没有就建。

    IP 只是辅助防刷：同一 IP 下所有游客的总用量达到 GUEST_IP_QUOTA 后，
    新的浏览器标识也不再发放配额（清缓存重刷会被拦住）。

    「查+建」必须串行：原来先 SELECT 再 INSERT 中间没有互斥，同一浏览器的并发请求
    （一次页面加载通常 2~3 个）会各建一行影子游客，免费额度被翻倍使用。生产实测 46 个
    guest_key 重复、共 96 行。现在用事务级 advisory lock 串行化，拿锁后再查一次，
    仍不存在才插入；users 上的部分唯一索引（db.ensure_guest_unique_index）是第二道保险。
    """
    guest_key = (guest_key or "").strip()
    if not guest_key:
        raise ServiceError("缺少游客标识", status_code=400)
    session = db.get_session()
    try:
        user = _find_guest(session, guest_key)
        if user:
            return user.id
        # 快路径没命中才去抢锁：已存在的游客（绝大多数请求）不用排队
        _lock_guest_key(session, guest_key)
        # 拿到锁再查一次：可能刚被前一个并发请求建好了
        user = _find_guest(session, guest_key)
        if user:
            return user.id
        if ip:
            used = (session.query(func.coalesce(func.sum(db.User.quota_used), 0))
                    .filter(db.User.ip == ip, db.User.is_guest == True).scalar())
            if used >= GUEST_IP_QUOTA:
                raise ServiceError("当前网络的试用次数已用完，请登录后继续使用", status_code=403)
        user = db.User(phone=None, balance=0.0, created_at=time.time(),
                       guest_key=guest_key, ip=ip or "", is_guest=True,
                       quota_total=GUEST_QUOTA, quota_used=0, free_quota=0)
        session.add(user)
        try:
            session.commit()
        except IntegrityError:
            # 唯一索引兜底（别的进程绕过锁建好了同一 key）：回滚后取已存在的行
            session.rollback()
            user = _find_guest(session, guest_key)
            if not user:
                raise
        return user.id
    finally:
        session.close()


def is_guest(user_id):
    session = db.get_session()
    try:
        u = session.get(db.User, user_id)
        return bool(u and u.is_guest)
    finally:
        session.close()


def _guest_can_convert(user_id, session):
    """游客配额检查：已成功 + 进行中的任务 < 总配额。

    把进行中也算进去，避免同时提交 3 个任务超额。
    """
    user = session.get(db.User, user_id)
    if not user or not user.is_guest:
        return True
    running = (session.query(db.Task)
               .filter(db.Task.user_id == user_id,
                       db.Task.status.in_(("running", "waiting_confirm")))
               .count())
    return (user.quota_used or 0) + running < (user.quota_total or GUEST_QUOTA)


def _consume_guest_quota(user_id):
    session = db.get_session()
    try:
        u = session.get(db.User, user_id)
        if u and u.is_guest:
            u.quota_used = (u.quota_used or 0) + 1
            session.commit()
    finally:
        session.close()


def _has_free_quota(user_id, session):
    u = session.get(db.User, user_id)
    return bool(u and (u.free_quota or 0) > 0)


def _consume_free_quota(user_id):
    session = db.get_session()
    try:
        u = session.get(db.User, user_id)
        if u and (u.free_quota or 0) > 0:
            u.free_quota -= 1
            session.commit()
            return True
    finally:
        session.close()
    return False


def guest_quota_info(user_id):
    """给前端显示「还剩几次」。"""
    session = db.get_session()
    try:
        u = session.get(db.User, user_id)
        if not u:
            return None
        if u.is_guest:
            return {"is_guest": True, "used": u.quota_used or 0,
                    "total": u.quota_total or GUEST_QUOTA,
                    "remaining": max((u.quota_total or GUEST_QUOTA) - (u.quota_used or 0), 0)}
        return {"is_guest": False, "free_quota": u.free_quota or 0,
                "balance": round(u.balance or 0, 2)}
    finally:
        session.close()


# ---------- 转换 ----------
# 解析失败的「人话」文案：技术细节只写日志，绝不进 ServiceError 的 message。
PARSE_ERR_NO_LINK = "没找到视频链接：请粘贴 B 站或抖音的视频链接，或从 App 分享里复制的整段文字"
PARSE_ERR_UNSUPPORTED = "暂时只支持 B 站和抖音的视频链接，换一个试试？"
PARSE_ERR_NETWORK = "这个链接暂时打不开，可能是网络问题，请稍后再试"
PARSE_ERR_UNKNOWN = "解析视频失败，请换一个视频链接试试"

# 没找到链接 / 链接格式不对（requests 的 MissingSchema / InvalidURL 也落在这里）
_PARSE_NO_LINK_KEYWORDS = (
    "invalid url", "no scheme supplied", "missing schema", "invalid schema",
    "no host supplied", "找不到", "没找到", "未能找到", "没能从这段文本里找到",
)
# 链接打开了、但解析不出 B站/抖音的视频 ID
_PARSE_BV_KEYWORDS = ("bv 号", "bv号", "解析出 bv", "bvid")
# 网络/请求类异常（requests 全家桶 + 常见底层错误）
_PARSE_NETWORK_KEYWORDS = (
    "httpsconnectionpool", "httpconnectionpool", "max retries", "connectionerror",
    "connection aborted", "connection refused", "connection reset", "timeout",
    "timed out", "network is unreachable", "name or service not known",
    "temporary failure in name resolution", "proxyerror", "ssl",
)
_NETWORK_EXC_NAMES = frozenset({
    "ConnectionError", "ConnectTimeout", "ReadTimeout", "Timeout",
    "ConnectionResetError", "ConnectionAbortedError", "ConnectionRefusedError",
    "gaierror", "SSLError", "ProxyError", "ChunkedEncodingError",
})


def _is_network_error(exc, text):
    """异常类型优先，类型认不出来再退回关键字匹配。"""
    if isinstance(exc, requests.exceptions.RequestException):
        return True
    if any(cls.__name__ in _NETWORK_EXC_NAMES for cls in type(exc).__mro__):
        return True
    return any(k in text for k in _PARSE_NETWORK_KEYWORDS)


def _friendly_parse_error(exc):
    """把解析阶段的内部异常翻译成用户能看懂的一句话。

    判定顺序：没找到链接 → 不支持/解析不出 ID → 网络问题 → 未知兜底。
    注意 requests 的 InvalidURL 同时是 RequestException，必须放在网络判断之前，
    否则用户会看到「网络问题」而不是「没找到链接」。
    """
    text = f"{type(exc).__name__}: {exc}".lower()
    if any(k in text for k in _PARSE_NO_LINK_KEYWORDS):
        return PARSE_ERR_NO_LINK
    if any(k in text for k in _PARSE_BV_KEYWORDS):
        return PARSE_ERR_UNSUPPORTED
    if _is_network_error(exc, text):
        return PARSE_ERR_NETWORK
    return PARSE_ERR_UNKNOWN


def parse_video(url):
    url = (url or "").strip()
    if not url:
        raise ServiceError("请先粘贴视频链接")
    try:
        info = vn.resolve_source(url)
    except Exception as e:
        # 原始异常只进服务端日志，方便排查；用户只看人话文案。
        print(f"[parse] url={url} error={type(e).__name__}: {e}", flush=True)
        raise ServiceError(_friendly_parse_error(e)) from e
    return {
        "platform": info["platform"],
        "video_id": info["video_id"],
        # bvid 是旧前端的字段名，留一个版本做兼容（浏览器缓存里的旧 app.js 还在用它）
        "bvid": info["video_id"],
        "title": info["title"],
        "owner": info["owner"],
        "pages": [{"page": p["page"], "title": p["title"], "duration": p["duration"]}
                  for p in info["pages"]],
    }


def convert_history(user_id, bvid):
    """该用户在这个视频上已经转过的（分P, 标签）组合。

    给前端用来提示「这个分P已经用别的标签转过了，换标签要重新计费」——
    缓存去重键含标签，换个标签就是一次全新的转换，不是复用。
    """
    if not user_id or not bvid:
        return []
    session = db.get_session()
    try:
        rows = (session.query(db.Task.page_key, db.Task.preset_name)
                .filter(db.Task.user_id == user_id,
                        db.Task.bvid == bvid,
                        db.Task.status == "completed")
                .order_by(db.Task.id.desc()).all())
    finally:
        session.close()
    seen, out = set(), []
    for page_key, name in rows:
        if (page_key, name) in seen:
            continue
        seen.add((page_key, name))
        out.append({"page_key": page_key or "", "preset": name or ""})
    return out


def backfill_task_presets():
    """给加 preset_name 之前的历史任务补标签名：按 prompt_hash 反查。

    老任务只存了 prompt_hash（md5），看不出人话。内置标签和用户自定义标签的
    提示词我们都拿得到，逐一对哈希就能还原标签名；对不上的留空，不猜。
    """
    name_by_hash = {_prompt_hash(p["prompt"]): p["name"] for p in vn.DEFAULT_PRESETS}
    session = db.get_session()
    try:
        for p in session.query(db.Preset).all():
            name_by_hash.setdefault(_prompt_hash(p.prompt), p.name)
        rows = session.query(db.Task).filter(
            or_(db.Task.preset_name.is_(None), db.Task.preset_name == "")).all()
        n = 0
        for t in rows:
            t.preset_name = name_by_hash.get(t.prompt_hash or "", "")
            n += 1
        session.commit()
        return n
    finally:
        session.close()


# ---------- 标签「格式样例」预览 ----------
# 一段固定的样例要点，内容刻意选得中性（有数字、有对立观点、有时间线），
# 这样金融/学术/观点/学习几类标签都能套出像样的结构。不下载视频、不做 ASR，只调一次模型。
PREVIEW_SAMPLE_CHUNKS = [
    "视频讨论的是小区电动车充电桩安装难的问题。背景：全国电动车保有量已突破 3500 万辆，"
    "但小区固定车位充电桩覆盖率不足 30%。物业的顾虑集中在电路容量、消防责任、改造费用三点，"
    "其中消防责任被反复提及；业主的核心诉求是「我自己花钱装，为什么不让装」。",
    "作者给了三组数据：一个 1000 户小区增容改造约需 40~60 万元；"
    "充电引发的火灾中约 70% 发生在飞线充电场景；已改造小区的充电桩日均使用率约 45%。"
    "由此得出的判断是：成本不是主要障碍，责任划分才是。",
    "中间列举了两种相反主张：一种认为应由物业统一建设、费用计入物业费；"
    "另一种认为应放开个人自装、谁用谁付。作者倾向前者，理由是统一建设能摊薄增容成本。"
    "最后给出分三步推进的建议，并提示各地政策差异较大，需以当地规定为准。",
]

_PREVIEW_CACHE = {}  # prompt_hash -> 生成的样例（同一个标签只花一次模型调用）
_PREVIEW_LOCK = threading.Lock()


def preview_preset(user_id, preset_name, refresh=False):
    """用当前标签的提示词，拿固定样例要点生成一份「输出格式样例」。

    按提示词哈希缓存：同一标签第一次点要等一次模型调用，之后秒回。
    """
    prompt = _lookup_prompt(user_id, preset_name)
    key = _prompt_hash(prompt)
    if not refresh:
        with _PREVIEW_LOCK:
            if key in _PREVIEW_CACHE:
                return _PREVIEW_CACHE[key]
    try:
        md = vn.merge_note("示例视频：小区充电桩为什么装不上", "示例UP主", 900,
                           PREVIEW_SAMPLE_CHUNKS, system_prompt=prompt, max_tokens=4000)
    except Exception as e:
        raise ServiceError(f"生成格式样例失败：{e}", status_code=502)
    if not (md or "").strip():
        raise ServiceError("生成格式样例失败：模型返回为空", status_code=502)
    with _PREVIEW_LOCK:
        _PREVIEW_CACHE[key] = md
    return md


def build_estimate(pages, selected_pages, user_id):
    sel = {int(x) for x in selected_pages} if selected_pages else set()
    total_dur = sum(p["duration"] for p in pages if p["page"] in sel)
    return {
        "duration_seconds": total_dur,
        "amount": calc_amount(total_dur),
        "balance": _get_balance(user_id),
    }


def start_conversion(url, page_numbers, preset_name, user_id):
    """确认转换：去重 + 预检 + 建任务 + 后台执行。返回 (task_id, cached)。"""
    if not user_id:
        raise ServiceError("请先登录")
    if _count_running() >= MAX_CONCURRENT:
        raise ServiceError(f"当前已有 {MAX_CONCURRENT} 个任务在转换，请稍后再提交", status_code=429)

    info = parse_video(url)
    platform = info["platform"]
    bvid = info["video_id"]  # 平台内的视频 ID：B站是 BV 号，抖音是 aweme_id
    pages = info["pages"]
    sel = {int(x) for x in page_numbers} if page_numbers else set()
    if not sel:
        raise ServiceError("请至少选择一个分P")
    sel = {p for p in sel if any(pg["page"] == p for pg in pages)}
    if not sel:
        raise ServiceError("所选分P无效")

    merge_prompt = _lookup_prompt(user_id, preset_name)
    page_key = ",".join(str(x) for x in sorted(sel))
    prompt_hash = _prompt_hash(merge_prompt)

    total_dur = sum(pg["duration"] for pg in pages if pg["page"] in sel)

    # 「查重 → 建任务」必须在同一把锁里做完。原来这两步各开一个连接，中间没有互斥：
    # 用户连点两下（或客户端重试）时两个请求会双双查到「没有进行中的任务」，
    # 于是各建一个任务、各扣一次费——那才是真正的重复扣费。
    # 用事务级 advisory lock，锁随事务结束自动释放，不会漏。
    session = db.get_session()
    try:
        if _IS_POSTGRES:
            session.execute(text("SELECT pg_advisory_xact_lock(:k)"),
                            {"k": _dedup_lock_key(user_id, platform, bvid, page_key, prompt_hash)})

        # 去重 1：进行中
        if _has_running_same(user_id, platform, bvid, page_key, prompt_hash, session=session):
            raise ServiceError("该视频（相同分P与标签）正在转换中，请勿重复提交")

        # 去重 2：已完成 → 复用（不新建记录、不重复计费）
        if _find_completed_note(user_id, platform, bvid, page_key, prompt_hash, session=session):
            return None, True

        # 计费模式：游客按次数、登录用户先扣免费次数、再走余额
        user = session.get(db.User, user_id)
        if not user:
            raise ServiceError("用户不存在，请重新登录", status_code=401)
        is_guest_user = bool(user.is_guest)
        use_free = (not is_guest_user) and (user.free_quota or 0) > 0

        if is_guest_user:
            if total_dur > GUEST_MAX_DURATION:
                raise ServiceError("体验模式单次限 2 小时，登录后可转换更长视频", status_code=403)
            if not _guest_can_convert(user_id, session):
                raise ServiceError("试用次数已用完，请登录并充值", status_code=403)

        amount = 0 if (is_guest_user or use_free) else calc_amount(total_dur)
        if not is_guest_user and not use_free:
            balance = _get_balance(user_id, session=session)
            if balance < amount:
                raise ServiceError(f"余额不足：本次需 ¥{amount:.2f}，当前余额 ¥{balance:.2f}")
        charge_mode = "guest" if is_guest_user else ("free" if use_free else "balance")

        page_numbers = sorted(sel)
        task_id = _create_task(user_id, info["title"], "任务已提交",
                               bvid=bvid, page_key=page_key, prompt_hash=prompt_hash,
                               preset_name=preset_name or "", platform=platform, session=session)
        try:
            session.commit()
        except IntegrityError:
            # 撞上了 uniq_task_running——说明有另一个请求抢先建了同样的任务。
            # 给用户一个能看懂的提示，别抛 500。
            session.rollback()
            raise ServiceError("该视频（相同分P与标签）正在转换中，请勿重复提交")
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()

    # 服务端权威事件：只有真正新建了任务才记（上面的缓存复用分支已提前 return）
    record_task_created(user_id)
    stop_event = _register_stop_event(task_id)
    threading.Thread(
        target=_run_task,
        args=(task_id, user_id, url, stop_event, page_numbers, merge_prompt, amount, charge_mode),
        daemon=True,
    ).start()
    return task_id, False


def _run_task(task_id, user_id, url, stop_event, page_numbers, merge_prompt, amount,
              charge_mode="balance"):
    user_dir = os.path.join(OUTDIR, str(user_id))
    stage = "unknown"
    confirm_event = _register_confirm_event(task_id)
    cookie_file = get_effective_bili_cookie(user_id)  # 用户自己的 cookie > 共享 cookie
    last_pct = None  # 最近一次有效进度；终态 cancelled/failed 保留它
    prog = {}        # 本轮要写库的进度参数（没拿到 pct 时为空，不覆盖旧值）
    try:
        for ev in vn.run(url, user_dir, should_stop=stop_event.is_set,
                         page_numbers=page_numbers, merge_prompt=merge_prompt,
                         confirm_event=confirm_event, cookie_file=cookie_file):
            stage = ev.get("stage", stage)
            pct = _clamp_progress(ev.get("pct"))
            if pct is not None:
                last_pct = pct
            # 不是每个事件都带 pct，没带就不覆盖上一次的进度
            prog = {"progress": last_pct} if last_pct is not None else {}
            if ev.get("title"):
                _update_task(task_id, title=ev["title"])
            if ev.get("stage") == "confirm":
                _update_task(task_id, status="waiting_confirm", message=ev["message"], **prog)
                continue
            if ev.get("done"):
                path = ev["path"]
                unique_path = _uniquify_note_path(path, page_numbers, merge_prompt)
                usage = ev.get("usage", {})
                _update_task(task_id, status="completed", message=ev["message"],
                             result_file=unique_path, cost=ev.get("cost", 0.0),
                             input_tokens=usage.get("input_tokens", 0),
                             output_tokens=usage.get("output_tokens", 0),
                             asr_seconds=usage.get("asr_seconds", 0.0),
                             progress=1.0)
                # 成功才扣：游客扣次数、登录用户体验次数、其余走余额
                if charge_mode == "guest":
                    _consume_guest_quota(user_id)
                elif charge_mode == "free":
                    _consume_free_quota(user_id)
                else:
                    _charge(user_id, task_id, amount)
                # 服务端权威事件：仅该用户第一次有任务完成时记一条
                record_first_complete(user_id, task_id)
                return
            _update_task(task_id, status="running", message=ev["message"], **prog)
    except vn.CancelledError:
        _update_task(task_id, status="cancelled", message="已停止转换", **prog)
    except Exception as e:
        print(f"[task {task_id}] 转换失败 stage={stage} error={type(e).__name__}: {e}", flush=True)
        _update_task(task_id, status="failed", message=f"出错：{e}", fail_reason=stage, **prog)


def stop_task(task_id, user_id):
    task = _get_task_for_user(user_id, task_id)
    if not task:
        raise ServiceError("任务不存在", status_code=404)
    _set_stop_event(task_id)
    return {"ok": True}


def confirm_task(task_id, user_id):
    """确认付费视频提示后继续转换。"""
    task = _get_task_for_user(user_id, task_id)
    if not task:
        raise ServiceError("任务不存在", status_code=404)
    if task.status != "waiting_confirm":
        raise ServiceError("任务不在待确认状态")
    _set_confirm_event(task_id)
    return {"ok": True}


def _remove_task_result_file(user_id, result_file):
    """尽力删除任务产物文件：只删该用户 data 目录内的文件，失败只打日志。

    删库是主操作，文件清理是附属动作——文件被占用/权限不足都不能让接口失败。
    """
    if not result_file:
        return
    user_root = os.path.realpath(os.path.join(OUTDIR, str(user_id)))
    full = os.path.realpath(result_file)
    if not full.startswith(user_root + os.sep):
        print(f"[delete] 跳过用户目录外的文件：{result_file}", flush=True)
        return
    try:
        if os.path.isfile(full):
            os.remove(full)
            print(f"[delete] 已删除任务文件：{full}", flush=True)
    except Exception as e:
        print(f"[delete] 删除任务文件失败：{full} error={type(e).__name__}: {e}", flush=True)


def _task_deletable(task):
    """任务是否允许删除：终态直接放行，服务重启遗留的 running 也放行。

    服务重启后内存里的 stop_event 没了，DB 里还是 running，列表接口早已把它
    显示成「已中断」（_effective_status）——这类僵尸任务必须能删，否则用户永远
    清不掉。反过来，本进程里登记过停止事件的 running 说明线程还活着，一律 409，
    避免删掉正在跑的任务导致产物/计费错乱。
    """
    if task.status in TERMINAL_TASK_STATUSES:
        return True
    if task.status != "running":
        return False  # waiting_confirm 等：先停止/确认再删
    if (time.time() - (task.updated_at or 0)) <= STALE_SECONDS:
        return False
    with _stop_events_lock:
        return task.id not in _stop_events


def delete_task(user_id, task_id):
    """删除自己的「已结束」任务（记录 + 产物文件）。

    - 只能删自己的：别人的任务统一按 404，避免泄露是否存在；
    - 只能删终态（completed/cancelled/failed/interrupted）：
      running / waiting_confirm 返回 409，让用户先停止（重启遗留的僵尸
      running 按 interrupted 处理，见 _task_deletable）；
    - billing / events 一律不删，对账需要。
    """
    session = db.get_session()
    try:
        task = (session.query(db.Task)
                .filter(db.Task.id == task_id, db.Task.user_id == user_id).first())
        if not task:
            raise ServiceError("任务不存在", status_code=404)
        if not _task_deletable(task):
            raise ServiceError("任务还在进行中，先停止再删除", status_code=409)
        result_file = task.result_file or ""
        session.delete(task)
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
    _remove_task_result_file(user_id, result_file)
    return {"ok": True}


# ---------- 任务查询 ----------
def _effective_status(task):
    if task["status"] == "running" and (time.time() - task["updated_at"]) > STALE_SECONDS:
        return "interrupted"
    return task["status"]


def list_tasks(user_id):
    session = db.get_session()
    try:
        tasks = (session.query(db.Task)
                 .filter(db.Task.user_id == user_id)
                 .order_by(db.Task.id.desc())
                 .limit(50).all())
        result = []
        for t in tasks:
            d = {"id": t.id, "title": t.title, "status": t.status, "message": t.message,
                 "cost": t.cost, "created_at": t.created_at, "updated_at": t.updated_at,
                 # 旧库 progress 可能是 NULL，按 0 处理，读接口不能因此 500
                 "progress": round(float(t.progress or 0), 3)}
            d["status"] = _effective_status(d)
            d["has_file"] = bool(t.result_file and os.path.exists(t.result_file))
            result.append(d)
        return result
    finally:
        session.close()


def _get_task_for_user(user_id, task_id):
    session = db.get_session()
    try:
        task = (session.query(db.Task)
                .filter(db.Task.id == task_id, db.Task.user_id == user_id).first())
        return task
    finally:
        session.close()


def task_asset_path(user_id, task_id, rel_path):
    """笔记里引用的图片（图表/<笔记名>/xxx.jpg）。

    只允许访问**该任务笔记所在目录**内的文件：rel_path 来自笔记内容，
    必须做 realpath 归一化后再比前缀，否则 `../../` 能读到别的用户的数据。
    """
    task = _get_task_for_user(user_id, task_id)
    if not task or not task.result_file:
        raise ServiceError("任务不存在", status_code=404)
    base = os.path.realpath(os.path.dirname(task.result_file))
    full = os.path.realpath(os.path.join(base, rel_path))
    if not full.startswith(base + os.sep):
        raise ServiceError("非法路径", status_code=400)
    if not os.path.isfile(full):
        raise ServiceError("文件不存在", status_code=404)
    return full


def task_preview(user_id, task_id):
    task = _get_task_for_user(user_id, task_id)
    if not task:
        raise ServiceError("任务不存在", status_code=404)
    if not task.result_file:
        raise ServiceError("笔记尚未生成", status_code=404)
    try:
        with open(task.result_file, encoding="utf-8") as f:
            return f.read()
    except Exception:
        raise ServiceError("笔记文件读取失败", status_code=500)


def task_download_path(user_id, task_id):
    task = _get_task_for_user(user_id, task_id)
    if not task or not task.result_file or not os.path.exists(task.result_file):
        raise ServiceError("笔记文件不存在", status_code=404)
    return task.result_file


# ---------- 充值 ----------
def _get_recharge_whitelist():
    """从数据库读充值白名单手机号集合。"""
    session = db.get_session()
    try:
        rows = session.query(db.RechargeWhitelist).all()
        return {r.phone for r in rows}
    finally:
        session.close()


def _get_recharge_blacklist():
    """从数据库读充值黑名单手机号集合。"""
    session = db.get_session()
    try:
        rows = session.query(db.RechargeBlacklist).all()
        return {r.phone for r in rows}
    finally:
        session.close()


def _seed_recharge_whitelist():
    """首次启动：数据库白名单为空时，把环境变量种子写入。"""
    session = db.get_session()
    try:
        if session.query(db.RechargeWhitelist).count() == 0 and RECHARGE_WHITELIST_ENV:
            for phone in RECHARGE_WHITELIST_ENV:
                session.add(db.RechargeWhitelist(phone=phone, created_at=time.time()))
            session.commit()
    finally:
        session.close()


def list_recharge_whitelist():
    session = db.get_session()
    try:
        rows = (session.query(db.RechargeWhitelist)
                .order_by(db.RechargeWhitelist.id.asc()).all())
        return [{"phone": r.phone} for r in rows]
    finally:
        session.close()


def add_recharge_whitelist(phone):
    phone = (phone or "").strip()
    if not (len(phone) == 11 and phone.isdigit()):
        raise ServiceError("手机号格式不正确")
    session = db.get_session()
    try:
        if session.query(db.RechargeWhitelist).filter(db.RechargeWhitelist.phone == phone).first():
            raise ServiceError("该手机号已在白名单中")
        session.add(db.RechargeWhitelist(phone=phone, created_at=time.time()))
        session.commit()
    finally:
        session.close()
    return {"ok": True}


def remove_recharge_whitelist(phone):
    phone = (phone or "").strip()
    session = db.get_session()
    try:
        session.query(db.RechargeWhitelist).filter(db.RechargeWhitelist.phone == phone).delete()
        session.commit()
    finally:
        session.close()
    return {"ok": True}


def list_recharge_blacklist():
    session = db.get_session()
    try:
        rows = (session.query(db.RechargeBlacklist)
                .order_by(db.RechargeBlacklist.id.asc()).all())
        return [{"phone": r.phone} for r in rows]
    finally:
        session.close()


def add_recharge_blacklist(phone):
    phone = (phone or "").strip()
    if not (len(phone) == 11 and phone.isdigit()):
        raise ServiceError("手机号格式不正确")
    session = db.get_session()
    try:
        if session.query(db.RechargeBlacklist).filter(db.RechargeBlacklist.phone == phone).first():
            raise ServiceError("该手机号已在黑名单中")
        session.add(db.RechargeBlacklist(phone=phone, created_at=time.time()))
        session.commit()
    finally:
        session.close()
    return {"ok": True}


def remove_recharge_blacklist(phone):
    phone = (phone or "").strip()
    session = db.get_session()
    try:
        session.query(db.RechargeBlacklist).filter(db.RechargeBlacklist.phone == phone).delete()
        session.commit()
    finally:
        session.close()
    return {"ok": True}


def refund_order(phone, out_trade_no, refund_amount=None, refund_reason="用户申请退款"):
    """管理员退款：调支付宝退款 + 扣减余额 + 记录流水。"""
    phone = (phone or "").strip()
    out_trade_no = (out_trade_no or "").strip()
    if not phone:
        raise ServiceError("请输入手机号")
    if not out_trade_no:
        raise ServiceError("请输入订单号")
    session = db.get_session()
    try:
        user = session.query(db.User).filter(db.User.phone == phone).first()
        if not user:
            raise ServiceError("用户不存在", status_code=404)
        order = (session.query(db.Order)
                 .filter(db.Order.out_trade_no == out_trade_no).first())
        if not order:
            raise ServiceError("订单不存在", status_code=404)
        if order.user_id != user.id:
            raise ServiceError("订单与用户不匹配")
        if order.status != "paid":
            raise ServiceError("订单未支付，无法退款")
        if refund_amount is None:
            refund_amount = order.amount
        else:
            try:
                refund_amount = round(float(refund_amount), 2)
            except (TypeError, ValueError):
                raise ServiceError("退款金额格式不正确")
        if refund_amount <= 0 or refund_amount > order.amount:
            raise ServiceError("退款金额不合法")
        if user.balance < refund_amount:
            raise ServiceError("用户余额不足以退款")
        ok, msg = payment.refund(out_trade_no, refund_amount, refund_reason)
        if not ok:
            raise ServiceError(msg)
        user.balance = round(user.balance - refund_amount, 2)
        order.status = "refunded"
        session.add(db.Billing(user_id=user.id, amount=-refund_amount,
                               type="refund", task_id=order.id, created_at=time.time()))
        session.commit()
        print(f"[退款] 本地入账 user_id={user.id} 扣减余额={refund_amount} 剩余={user.balance} out_trade_no={out_trade_no}", flush=True)
        return {"ok": True, "balance": user.balance}
    finally:
        session.close()


def create_recharge_order(amount, user_id, is_pc=True):
    if not user_id:
        raise ServiceError("请先登录")
    # 下单前先清掉该用户已过期的 pending 订单，避免用户同时挂一堆无效订单
    payment.expire_stale_orders(user_id)
    session = db.get_session()
    try:
        user = session.get(db.User, user_id)
        phone = user.phone if user else ""
    finally:
        session.close()
    if phone in _get_recharge_blacklist():
        raise ServiceError("该手机号已被禁止充值")
    whitelist = _get_recharge_whitelist()
    if whitelist and phone not in whitelist:
        raise ServiceError("充值暂未开放")
    try:
        order_id, out_trade_no, pay_url = payment.create_order(user_id, amount, is_pc)
    except (ValueError, RuntimeError) as e:
        raise ServiceError(str(e))
    return {"order_id": order_id, "out_trade_no": out_trade_no,
            "amount": round(float(amount), 2),
            "pay_url": pay_url}


def order_status(user_id, order_id):
    # 查询前先清理该用户的过期订单：过期订单返回 status="expired" 让前端提示重新生成
    payment.expire_stale_orders(user_id)
    session = db.get_session()
    try:
        order = session.get(db.Order, order_id)
        if not order or order.user_id != user_id:
            raise ServiceError("订单不存在", status_code=404)
        return {"status": order.status, "balance": _get_balance(user_id)}
    finally:
        session.close()


def simulate_pay(order_id, user_id):
    if not user_id:
        raise ServiceError("请先登录")
    session = db.get_session()
    try:
        order = session.get(db.Order, order_id)
        if not order or order.user_id != user_id:
            raise ServiceError("订单不存在", status_code=404)
        out_trade_no = order.out_trade_no
    finally:
        session.close()
    payment.mark_paid(out_trade_no, f"SIMULATED-{order_id}", provider="manual")
    return {"balance": _get_balance(user_id)}


# ---------- 标签（per-user，存 DB）----------
def _user_presets(user_id):
    """该用户自己的标签列表；无记录返回 None（表示用默认种子）。"""
    session = db.get_session()
    try:
        rows = (session.query(db.Preset)
                .filter(db.Preset.user_id == user_id)
                .order_by(db.Preset.id.asc()).all())
        if not rows:
            return None
        return [{"name": r.name, "prompt": r.prompt} for r in rows]
    finally:
        session.close()


def _write_user_presets(user_id, presets):
    """把完整标签列表写入该用户（先删后插）。"""
    session = db.get_session()
    try:
        session.query(db.Preset).filter(db.Preset.user_id == user_id).delete()
        for p in presets:
            session.add(db.Preset(user_id=user_id, name=p["name"], prompt=p["prompt"], created_at=time.time()))
        session.commit()
    finally:
        session.close()


def _can_restore(name, prompt):
    """这个标签有没有内置默认版、且当前内容和默认版不一样（不一样才需要「恢复默认」）。"""
    default = next((p for p in vn.DEFAULT_PRESETS if p["name"] == name), None)
    return bool(default) and default["prompt"].strip() != (prompt or "").strip()


def list_presets(user_id):
    """用户的标签列表。没存过就用内置版——所以没动过标签的用户永远自动跟着内置版走。"""
    presets = _user_presets(user_id)
    presets = presets if presets is not None else list(vn.DEFAULT_PRESETS)
    return [dict(p, can_restore=_can_restore(p["name"], p.get("prompt", ""))) for p in presets]


def restore_preset(user_id, name):
    """把某个标签的内容恢复成内置默认版（标签名和位置都不动）。"""
    name = (name or "").strip()
    default = next((p for p in vn.DEFAULT_PRESETS if p["name"] == name), None)
    if not default:
        raise ServiceError(f"没有叫「{name}」的内置标签，无法恢复")
    presets = [dict(p) for p in list_presets(user_id)]
    if not any(p["name"] == name for p in presets):
        raise ServiceError("标签不存在", status_code=404)
    for p in presets:
        if p["name"] == name:
            p["prompt"] = default["prompt"]
            break
    _write_user_presets(user_id, presets)
    return list_presets(user_id)


def _lookup_prompt(user_id, name):
    if not name:
        return None
    for p in list_presets(user_id):
        if p["name"] == name:
            return p["prompt"]
    return None


def save_preset(user_id, selected, name, prompt):
    name = (name or "").strip()
    prompt = (prompt or "").strip()
    if not name or not prompt:
        raise ServiceError("标签名称和输出格式要求都不能为空")
    presets = list(list_presets(user_id))
    if selected:
        for p in presets:
            if p["name"] == selected:
                p["name"] = name
                p["prompt"] = prompt
                break
        else:
            presets.append({"name": name, "prompt": prompt})
    else:
        if any(p["name"] == name for p in presets):
            raise ServiceError(f"标签「{name}」已存在")
        presets.append({"name": name, "prompt": prompt})
    _write_user_presets(user_id, presets)
    return list_presets(user_id)  # 重读一遍，让 can_restore 标记跟着变


def delete_preset(user_id, name):
    if not name:
        raise ServiceError("请先选择要删除的标签")
    presets = list(list_presets(user_id))
    presets = [p for p in presets if p["name"] != name]
    if not presets:
        raise ServiceError("至少保留一个标签")
    _write_user_presets(user_id, presets)
    return list_presets(user_id)
