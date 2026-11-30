"""FastAPI 应用：REST API + 静态前端（路线 B）。

运行：uvicorn main:app --host 0.0.0.0 --port 7860
静态前端在 static/ 目录（阶段 2 接入）。
"""
import ipaddress
import os
import secrets
import threading
import time
from datetime import datetime, timezone

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import db
import payment
import service
import stats
from service import ServiceError

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")


MIN_ADMIN_PASSWORD_LEN = 8
DEFAULT_ADMIN_PASSWORD = "admin123"


def _load_admin_password():
    """读取并校验管理员密码：fail-closed，未配置 / 过短 / 默认值直接拒绝启动。

    历史写法是 os.getenv("ADMIN_PASSWORD", "admin123")，env 一旦丢失
    （换机器 / 重建容器 / compose 漏写）管理员密码就会静默变成弱口令。
    这里改成启动即校验，宁可起不来也不接受弱口令；admin123 虽然够 8 位，
    但它是历史默认值，显式禁止。错误信息只描述规则，不回显密码本身。
    """
    password = os.getenv("ADMIN_PASSWORD", "").strip()
    if not password:
        raise RuntimeError(
            "ADMIN_PASSWORD 未配置或为空，请在 .env / compose 环境变量中设置"
            f"（至少 {MIN_ADMIN_PASSWORD_LEN} 位）"
        )
    if password.lower() == DEFAULT_ADMIN_PASSWORD:
        raise RuntimeError(
            f"ADMIN_PASSWORD 不能使用默认密码 {DEFAULT_ADMIN_PASSWORD}，"
            f"请设置至少 {MIN_ADMIN_PASSWORD_LEN} 位的非默认密码"
        )
    if len(password) < MIN_ADMIN_PASSWORD_LEN:
        raise RuntimeError(
            f"ADMIN_PASSWORD 长度不足 {MIN_ADMIN_PASSWORD_LEN} 位，"
            f"请在 .env / compose 环境变量中设置至少 {MIN_ADMIN_PASSWORD_LEN} 位的密码"
        )
    return password


ADMIN_PASSWORD = _load_admin_password()
VIEWER_PASSWORD = os.getenv("VIEWER_PASSWORD", "").strip()

app = FastAPI(title="视频转笔记")


# ---------- 启动：初始化数据库（带重试，等 db 就绪）----------
def _init_db_with_retry(retries=15, delay=2):
    for i in range(retries):
        try:
            db.init_db()
            return
        except Exception:
            if i == retries - 1:
                raise
            time.sleep(delay)


_init_db_with_retry()
service._seed_recharge_whitelist()
service.backfill_task_presets()  # 历史任务补标签名（按 prompt_hash 反查，幂等）
service.start_bili_status_worker()
service.start_sms_delivery_worker()


# ---------- 异常处理 ----------
@app.exception_handler(ServiceError)
async def handle_service_error(request, exc: ServiceError):
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.message})


# ---------- 静态资源缓存策略（避免改版后浏览器用旧 js/css）----------
@app.middleware("http")
async def add_cache_headers(request, call_next):
    response = await call_next(request)
    path = request.url.path
    if path.endswith(".min.js"):
        # 第三方库基本不变，长缓存省流量
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    else:
        # 自研 html/js/css 频繁改版，强制每次拉最新，不依赖浏览器协商
        response.headers["Cache-Control"] = "no-store, must-revalidate"
    return response


# ---------- 鉴权依赖 ----------
def get_current_user(request: Request,
                     authorization: str = Header(default=""),
                     x_guest_key: str = Header(default="")):
    """登录用户走 token；没有 token 但有 X-Guest-Key 时按「体验账户」放行。

    游客身份也是 users 表里的一行（is_guest=True），所以任务、笔记、配额
    都能复用现有逻辑，登录后再把任务迁到正式账号。
    """
    token = authorization[7:].strip() if authorization.startswith("Bearer ") else ""
    user_id = service.get_user_id_by_token(token)
    if user_id:
        return user_id
    if x_guest_key:
        # 反代后面取真实 IP（nginx 会带 X-Forwarded-For）
        ip = (request.headers.get("x-forwarded-for", "").split(",")[0].strip()
              or (request.client.host if request.client else ""))
        return service.get_or_create_guest(x_guest_key, ip)
    raise HTTPException(status_code=401, detail="未登录或会话已过期")


@app.get("/api/me")
def me(user_id: int = Depends(get_current_user)):
    """前端用它显示「游客还剩几次 / 登录后免费次数 + 余额」。"""
    info = service.guest_quota_info(user_id)
    if not info:
        raise HTTPException(status_code=404, detail="用户不存在")
    return info


# ---------- 请求模型 ----------
class SendCodeReq(BaseModel):
    phone: str


class LoginReq(BaseModel):
    phone: str
    code: str = ""
    guest_key: str = ""   # 登录时带上，用于合并游客期间的任务


class ParseReq(BaseModel):
    url: str


class ConvertReq(BaseModel):
    url: str
    pages: list[int]
    preset: str = ""


class RechargeOrderReq(BaseModel):
    amount: float


class SimulatePayReq(BaseModel):
    order_id: int


class SavePresetReq(BaseModel):
    selected: str = ""
    name: str
    prompt: str


class DeletePresetReq(BaseModel):
    name: str


class RestorePresetReq(BaseModel):
    name: str


class EventReq(BaseModel):
    type: str


class FeedbackReq(BaseModel):
    content: str
    category: str = "问题反馈"


class AdminAdjustBalanceReq(BaseModel):
    phone: str
    delta: float


class AdminUpdateRowReq(BaseModel):
    updates: dict


class AdminBiliCookieReq(BaseModel):
    cookie: str


class AdminDouyinCookieReq(BaseModel):
    cookie: str


class AdminRechargeWhitelistReq(BaseModel):
    phone: str


class AdminRefundReq(BaseModel):
    phone: str
    out_trade_no: str
    refund_amount: float = None
    refund_reason: str = "用户申请退款"


# ---------- 认证 ----------
@app.post("/api/auth/send-code")
def send_code(req: SendCodeReq, request: Request):
    # IP 由 _client_ip 解析（可信反代才采信 XFF），用于单 IP 日发送配额
    return {"message": service.send_code(req.phone, _client_ip(request))}


@app.post("/api/auth/login")
def login(req: LoginReq, request: Request):
    # IP 用于单 IP 验证失败锁（20 次/10 分钟）
    return service.login(req.phone, req.code, req.guest_key, _client_ip(request))


@app.post("/api/auth/logout")
def logout(authorization: str = Header(default="")):
    token = authorization[7:].strip() if authorization.startswith("Bearer ") else ""
    service.delete_session(token)
    return {"ok": True}


# ---------- 标签 ----------
@app.get("/api/presets")
def list_presets(user_id: int = Depends(get_current_user)):
    return service.list_presets(user_id)


@app.get("/api/presets/preview")
def preview_preset(name: str = "", refresh: bool = False,
                   user_id: int = Depends(get_current_user)):
    """预览某个标签最终会输出成什么样（固定样例要点 + 该标签提示词，按提示词缓存）。"""
    return {"markdown": service.preview_preset(user_id, name, refresh=refresh)}


@app.post("/api/presets/save")
def save_preset(req: SavePresetReq, user_id: int = Depends(get_current_user)):
    return service.save_preset(user_id, req.selected, req.name, req.prompt)


@app.post("/api/presets/delete")
def delete_preset(req: DeletePresetReq, user_id: int = Depends(get_current_user)):
    return service.delete_preset(user_id, req.name)


@app.post("/api/presets/restore")
def restore_preset(req: RestorePresetReq, user_id: int = Depends(get_current_user)):
    """把某个标签恢复成内置默认版（改了提示词、或内置版更新过之后用）。"""
    return service.restore_preset(user_id, req.name)


# ---------- 转换 ----------
@app.post("/api/convert/parse")
def parse(req: ParseReq, user_id: int = Depends(get_current_user)):
    info = service.parse_video(req.url)
    # 带上该用户在这个视频上转过哪些（分P + 标签），前端据此提示「换标签会重新计费」
    info["history"] = service.convert_history(user_id, info["video_id"])
    return info


@app.post("/api/convert/start")
def start(req: ConvertReq, user_id: int = Depends(get_current_user)):
    task_id, cached = service.start_conversion(req.url, req.pages, req.preset, user_id)
    return {"task_id": task_id, "cached": cached}


@app.post("/api/task/{task_id}/stop")
def stop(task_id: int, user_id: int = Depends(get_current_user)):
    return service.stop_task(task_id, user_id)


@app.post("/api/task/{task_id}/confirm")
def confirm(task_id: int, user_id: int = Depends(get_current_user)):
    return service.confirm_task(task_id, user_id)


@app.delete("/api/task/{task_id}")
def delete_task(task_id: int, user_id: int = Depends(get_current_user)):
    """删除自己的已结束任务；进行中返回 409，别人/不存在返回 404。"""
    return service.delete_task(user_id, task_id)


# ---------- 任务 / 余额 ----------
@app.get("/api/tasks")
def tasks(user_id: int = Depends(get_current_user)):
    return {"balance": service._get_balance(user_id), "tasks": service.list_tasks(user_id)}


@app.get("/api/task/{task_id}/preview")
def preview(task_id: int, user_id: int = Depends(get_current_user)):
    return {"content": service.task_preview(user_id, task_id)}


@app.get("/api/task/{task_id}/asset/{rel_path:path}")
def task_asset(task_id: int, rel_path: str, user_id: int = Depends(get_current_user)):
    """笔记里引用的图片（预览/下载时由前端取回）。"""
    return FileResponse(service.task_asset_path(user_id, task_id, rel_path))


@app.get("/api/task/{task_id}/download")
def download(task_id: int, user_id: int = Depends(get_current_user)):
    path = service.task_download_path(user_id, task_id)
    return FileResponse(path, filename=os.path.basename(path))


# ---------- 充值 ----------
def _is_mobile_ua(ua):
    ua = (ua or "").lower()
    return any(k in ua for k in ("mobile", "android", "iphone", "ipad", "ipod", "windows phone", "blackberry"))


@app.post("/api/recharge/order")
def recharge_order(req: RechargeOrderReq, request: Request, user_id: int = Depends(get_current_user)):
    is_pc = not _is_mobile_ua(request.headers.get("user-agent", ""))
    return service.create_recharge_order(req.amount, user_id, is_pc=is_pc)


@app.post("/api/recharge/simulate")
def simulate_pay(req: SimulatePayReq, user_id: int = Depends(get_current_user)):
    return service.simulate_pay(req.order_id, user_id)


@app.get("/api/recharge/order/{order_id}")
def recharge_order_status(order_id: int, user_id: int = Depends(get_current_user)):
    return service.order_status(user_id, order_id)


@app.post("/api/recharge/callback")
async def recharge_callback(request: Request):
    """支付宝异步回调（公开，无鉴权，靠验签保证安全）。"""
    try:
        form = await request.form()
    except Exception as e:
        print(f"[支付回调] 解析表单失败: {type(e).__name__}: {e}", flush=True)
        raise
    data = {k: v for k, v in form.items()}
    out_trade_no = data.get("out_trade_no", "")
    trade_status = data.get("trade_status", "")
    trade_no = data.get("trade_no", "")
    total_amount = data.get("total_amount", "")
    print(f"[支付回调] 收到 out_trade_no={out_trade_no} status={trade_status} trade_no={trade_no} amount={total_amount}", flush=True)
    if not payment.verify_callback_signature("alipay", data):
        print(f"[支付回调] 验签失败 out_trade_no={out_trade_no}", flush=True)
        return JSONResponse(status_code=400, content={"detail": "验签失败"})
    if trade_status in ("TRADE_SUCCESS", "TRADE_FINISHED") and out_trade_no:
        try:
            ok = payment.mark_paid(out_trade_no, trade_no, provider="alipay",
                                   expected_amount=total_amount)
            print(f"[支付回调] mark_paid 结果={ok} out_trade_no={out_trade_no}", flush=True)
        except Exception as e:
            print(f"[支付回调] mark_paid 异常: {type(e).__name__}: {e}", flush=True)
            raise
    else:
        print(f"[支付回调] 非成功状态，忽略 status={trade_status}", flush=True)
    return PlainTextResponse("success")


@app.post("/api/event")
def track_event(req: EventReq, user_id: int = Depends(get_current_user)):
    """前端埋点上报：只接受白名单类型，未知/服务端专属类型返回 ok=False 且不入库。"""
    return service.track_event(user_id, req.type)


@app.post("/api/feedback")
def feedback(req: FeedbackReq, user_id: int = Depends(get_current_user)):
    return service.submit_feedback(user_id, req.content, req.category)


# ---------- 合规文档（公开，无需登录）----------
def _load_doc(name):
    p = os.path.join(BASE_DIR, "docs", f"{name}.md")
    try:
        with open(p, encoding="utf-8") as f:
            return f.read()
    except Exception:
        return f"（{name} 文档缺失）"


@app.get("/api/docs/terms")
def docs_terms():
    return {"content": _load_doc("用户协议")}


@app.get("/api/docs/privacy")
def docs_privacy():
    return {"content": _load_doc("隐私政策")}


# ---------- 管理看板（密码鉴权）----------
# 登录失败限流：同一来源 IP 连续 LOGIN_MAX_FAILS 次密码错误 → 锁定 LOGIN_LOCK_SECONDS 秒。
# 8 位密码比 12 位更容易被暴力破解，这里按 IP 计数兜底（单实例 uvicorn，内存计数即可；
# 同步端点跑在线程池里，所以计数必须加锁）。锁定期内即使密码正确也拒绝（防时序侧信道）。
LOGIN_MAX_FAILS = 5
LOGIN_LOCK_SECONDS = 300

# 只有来自可信反代（本机回环 / docker 私有网桥）的请求才信任 X-Forwarded-For。
# 直连 7860 时 request.client.host 就是真实客户端 IP，此时 XFF 可被任意伪造，必须忽略。
TRUSTED_PROXY_NETS = (
    ipaddress.ip_network("127.0.0.1/32"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("172.16.0.0/12"),
)

_login_fail_lock = threading.Lock()
_login_failures = {}  # ip -> {"fails": int, "locked_until": float}


def _is_trusted_proxy(peer: str) -> bool:
    """peer 是否在可信反代网段内（127.0.0.1 / ::1 / 172.16.0.0/12）。"""
    try:
        addr = ipaddress.ip_address(peer)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    return any(addr in net for net in TRUSTED_PROXY_NETS)


def _client_ip(request: Request) -> str:
    """取真实来源 IP：只有可信代理转发时才采信 X-Forwarded-For。

    经 nginx 的请求 peer 是 docker 网关（如 172.18.0.1），nginx 用
    $proxy_add_x_forwarded_for 把真实来源追加在最后一段；直连 7860 的请求
    peer 就是客户端自己的公网 IP，此时 XFF 完全由客户端伪造，必须忽略，
    否则轮换 XFF 就能绕过登录失败限流。
    """
    peer = request.client.host if request.client else "unknown"
    if not _is_trusted_proxy(peer):
        return peer
    xff = request.headers.get("x-forwarded-for", "")
    if xff:
        parts = [p.strip() for p in xff.split(",") if p.strip()]
        if parts:
            return parts[-1]
    return peer


def _audit_ts() -> str:
    """审计日志时间戳：UTC ISO8601（例：2026-11-30T07:35:00Z）。"""
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _rate_limit_check(ip: str) -> None:
    """锁定期内直接 429；锁到期则清掉计数，自动恢复。"""
    now = time.time()
    locked = False
    with _login_fail_lock:
        entry = _login_failures.get(ip)
        if entry and entry["locked_until"] > now:
            locked = True
        elif entry and entry["locked_until"]:
            _login_failures.pop(ip, None)
    if locked:
        raise HTTPException(status_code=429, detail="尝试次数过多，请 5 分钟后再试")


def _record_login_failure(ip: str) -> None:
    """记录一次密码错误；达到阈值时上锁并打日志（只记 IP 与次数，绝不记密码）。"""
    now = time.time()
    log_fails = None
    lock_seconds = LOGIN_LOCK_SECONDS
    with _login_fail_lock:
        entry = _login_failures.setdefault(ip, {"fails": 0, "locked_until": 0.0})
        entry["fails"] += 1
        if entry["fails"] >= LOGIN_MAX_FAILS and not entry["locked_until"]:
            entry["locked_until"] = now + lock_seconds
            log_fails = entry["fails"]
    if log_fails is not None:
        print(
            f"[ADMIN-AUTH] 登录失败次数过多，已锁定 ip={ip} fails={log_fails} "
            f"lock_seconds={lock_seconds:g}",
            flush=True,
        )


def _reset_login_failures(ip: str) -> None:
    """成功登录即清零该 IP 的失败计数。"""
    with _login_fail_lock:
        _login_failures.pop(ip, None)


def check_admin(request: Request, x_admin_password: str = Header(default="")):
    """管理员鉴权：只有管理员密码通过。

    访客密码是**有效凭证但权限不够**，返回 403（前端据此提示「仅管理员可操作」），
    只有真正错误的密码才 401——避免把「没登录」和「登录了但没权限」混为一谈，
    也让 viewer 访问名单 / 明细表时稳定拿到 403。
    """
    ip = _client_ip(request)
    _rate_limit_check(ip)
    if secrets.compare_digest(x_admin_password, ADMIN_PASSWORD):
        _reset_login_failures(ip)
        return True
    if VIEWER_PASSWORD and secrets.compare_digest(x_admin_password, VIEWER_PASSWORD):
        _reset_login_failures(ip)
        raise HTTPException(status_code=403, detail="仅管理员可操作")
    _record_login_failure(ip)
    raise HTTPException(status_code=401, detail="管理员密码错误")


def check_admin_or_viewer(request: Request, x_admin_password: str = Header(default="")):
    """管理看板鉴权，返回角色 "admin" / "viewer"（仅读接口用）。

    管理员密码优先；未配置访客密码时只有管理员能通过。登录失败同样计入限流，
    语义与原来的 check_viewer 一致（锁定期内即使密码正确也 429）。
    """
    ip = _client_ip(request)
    _rate_limit_check(ip)
    if secrets.compare_digest(x_admin_password, ADMIN_PASSWORD):
        _reset_login_failures(ip)
        return "admin"
    if VIEWER_PASSWORD and secrets.compare_digest(x_admin_password, VIEWER_PASSWORD):
        _reset_login_failures(ip)
        return "viewer"
    _record_login_failure(ip)
    raise HTTPException(status_code=401, detail="密码错误")


def check_viewer(request: Request, x_admin_password: str = Header(default="")):
    """访客鉴权：管理员密码或访客密码均可（仅读权限）。

    只给聚合指标（/api/admin/stats）用；明细表 / 名单接口一律走 check_admin。
    """
    return check_admin_or_viewer(request, x_admin_password)


@app.get("/api/admin/role")
def admin_role(request: Request, x_admin_password: str = Header(default="")):
    ip = _client_ip(request)
    _rate_limit_check(ip)
    if secrets.compare_digest(x_admin_password, ADMIN_PASSWORD):
        _reset_login_failures(ip)
        return {"role": "admin"}
    if VIEWER_PASSWORD and secrets.compare_digest(x_admin_password, VIEWER_PASSWORD):
        _reset_login_failures(ip)
        return {"role": "viewer"}
    _record_login_failure(ip)
    raise HTTPException(status_code=401, detail="密码错误")


@app.get("/api/admin/viewer-login")
def admin_viewer_login(_: bool = Depends(check_admin)):
    """访客一键登录：返回访客密码。

    访客密码是只读凭证，但仍不能公开：否则任何人都能拿到 viewer 身份去看
    聚合看板。所以这里要求管理员密码；未配置访客密码时按「未启用」处理。
    """
    if not VIEWER_PASSWORD:
        raise HTTPException(status_code=403, detail="访客模式未启用")
    return {"password": VIEWER_PASSWORD}


@app.get("/api/admin/stats")
def admin_stats(_: str = Depends(check_viewer)):
    """聚合指标：viewer 唯一保留的读取入口（返回体不含手机号 / 订单号等 PII）。"""
    return stats.get_admin_stats()


@app.get("/api/admin/table/{table}")
def admin_table(table: str, request: Request, page: int = 1, page_size: int = 20,
                full_phone: bool = False,
                role: str = Depends(check_admin_or_viewer)):
    """数据库表查看：默认拒绝 + 显式白名单（fail-closed）。

    - admin：可读 TABLE_SPECS 注册且不在 NEVER_READABLE 的表，默认手机号脱敏；
      full_phone=true 时返回完整号码并写一条审计日志（只记表名 / 来源 IP / 角色 /
      时间，不记手机号或返回内容）。
    - viewer：VIEWER_ALLOWED 未列出的表一律 403「数据表不可见」；字段级白名单在
      stats.get_table 的查询层生效（只 SELECT 白名单列）。viewer 带 full_phone
      同样 403，不静默降级。
    - sms_codes 对任何角色都不可读：stats.get_table 返回 None → 404「表不存在」。
    """
    if full_phone and role != "admin":
        raise HTTPException(status_code=403, detail="full_phone 仅管理员可用")
    if role != "admin":
        # viewer：默认拒绝。只有 stats.VIEWER_ALLOWED 里显式列出的表才继续，
        # 且字段过滤交给查询层，main 不接触任何列选择。
        allowed = stats.VIEWER_ALLOWED.get(table)
        if not allowed:
            raise HTTPException(status_code=403, detail="数据表不可见")
        data = stats.get_table(table, page=page, page_size=page_size,
                               viewer_fields=allowed)
        if data is None:
            # 表未注册 / 含不可投影字段 / 被 NEVER_READABLE 硬拦，统一按不可见处理。
            raise HTTPException(status_code=403, detail="数据表不可见")
        return data
    if full_phone:
        print(
            f"[ADMIN-AUDIT] full_phone table={table} ip={_client_ip(request)} "
            f"role=admin at={_audit_ts()}",
            flush=True,
        )
    data = stats.get_table(table, page=page, page_size=page_size, full_phone=full_phone)
    if data is None:
        raise HTTPException(status_code=404, detail="表不存在")
    return data


@app.get("/api/admin/task/{task_id}/download")
def admin_task_download(task_id: int, _: bool = Depends(check_admin)):
    """管理员下载某个任务的笔记文档（逐个检查用）。"""
    path, filename = service.admin_task_file(task_id)
    return FileResponse(path, filename=filename)


@app.post("/api/admin/adjust-balance")
def admin_adjust_balance(req: AdminAdjustBalanceReq, _: bool = Depends(check_admin)):
    return service.admin_adjust_balance(req.phone, req.delta)


@app.post("/api/admin/table/{table}/{row_id}")
def admin_update_row(table: str, row_id: int, req: AdminUpdateRowReq, _: bool = Depends(check_admin)):
    return service.admin_update_row(table, row_id, req.updates)


@app.post("/api/admin/bili-cookie")
def admin_bili_cookie(req: AdminBiliCookieReq, _: bool = Depends(check_admin)):
    return service.update_bili_cookie(req.cookie)


# ---------- 抖音 cookie（全局共享）----------
@app.get("/api/admin/douyin-cookie-status")
def admin_douyin_cookie_status(_: bool = Depends(check_admin)):
    return service.douyin_cookie_status()


@app.post("/api/admin/douyin-cookie")
def admin_douyin_cookie(req: AdminDouyinCookieReq, _: bool = Depends(check_admin)):
    return service.update_douyin_cookie(req.cookie)


@app.post("/api/admin/douyin-cookie/refresh")
def admin_douyin_cookie_refresh(_: bool = Depends(check_admin)):
    return service.refresh_douyin_cookie()


# ---------- B站 扫码登录（统一接口：管理员密码→共享 cookie，用户 token→用户 cookie）----------
def get_bili_cookie_target(authorization: str = Header(default=""),
                           x_admin_password: str = Header(default=""),
                           x_guest_key: str = Header(default="")):
    """鉴权并返回 cookie 目标：('shared', None) / ('user', user_id) / ('guest', None)。

    'guest' 是体验账户：**只读共享状态**，不能扫码登录或清除共享 cookie。
    """
    if x_admin_password and secrets.compare_digest(x_admin_password, ADMIN_PASSWORD):
        return "shared", None
    token = authorization[7:].strip() if authorization.startswith("Bearer ") else ""
    user_id = service.get_user_id_by_token(token)
    if user_id:
        return "user", user_id
    if x_guest_key:
        return "guest", None
    raise HTTPException(status_code=401, detail="未登录或会话已过期")


@app.post("/api/bili/qrcode/generate")
def bili_qrcode_generate(target: tuple = Depends(get_bili_cookie_target)):
    if target[0] == "guest":
        raise HTTPException(status_code=403, detail="体验账户无法登录 B站，请先登录")
    qrcode_key, url = service.bili_qr_generate()
    return {"qrcode_key": qrcode_key, "url": url, "qr_data_url": payment.qr_to_data_url(url)}


@app.get("/api/bili/qrcode/poll")
def bili_qrcode_poll(qrcode_key: str, target: tuple = Depends(get_bili_cookie_target)):
    kind, user_id = target
    if kind == "guest":
        raise HTTPException(status_code=403, detail="体验账户无法登录 B站，请先登录")
    if kind == "shared":
        status, message = service.admin_bili_qr_poll(qrcode_key)
    else:
        status, message = service.user_bili_qr_poll(user_id, qrcode_key)
    return {"status": status, "message": message}


@app.get("/api/bili/cookie-status")
def bili_cookie_status(target: tuple = Depends(get_bili_cookie_target)):
    kind, user_id = target
    if kind in ("shared", "guest"):   # 游客和登录用户一样看共享 cookie 的状态
        return service.check_bili_login_status()
    return service.check_user_bili_status(user_id)


@app.post("/api/bili/cookie/clear")
def bili_cookie_clear(target: tuple = Depends(get_bili_cookie_target)):
    kind, user_id = target
    if kind == "guest":
        raise HTTPException(status_code=403, detail="体验账户无法操作 B站账号")
    if kind == "shared":
        raise HTTPException(status_code=400, detail="共享 cookie 不支持清除")
    return service.clear_user_bili_cookie(user_id)


@app.get("/api/admin/recharge-whitelist")
def admin_recharge_whitelist(_: bool = Depends(check_admin)):
    return service.list_recharge_whitelist()


@app.post("/api/admin/recharge-whitelist")
def admin_add_recharge_whitelist(req: AdminRechargeWhitelistReq, _: bool = Depends(check_admin)):
    return service.add_recharge_whitelist(req.phone)


@app.delete("/api/admin/recharge-whitelist/{phone}")
def admin_remove_recharge_whitelist(phone: str, _: bool = Depends(check_admin)):
    return service.remove_recharge_whitelist(phone)


@app.get("/api/admin/recharge-blacklist")
def admin_recharge_blacklist(_: bool = Depends(check_admin)):
    return service.list_recharge_blacklist()


@app.post("/api/admin/recharge-blacklist")
def admin_add_recharge_blacklist(req: AdminRechargeWhitelistReq, _: bool = Depends(check_admin)):
    return service.add_recharge_blacklist(req.phone)


@app.delete("/api/admin/recharge-blacklist/{phone}")
def admin_remove_recharge_blacklist(phone: str, _: bool = Depends(check_admin)):
    return service.remove_recharge_blacklist(phone)


@app.post("/api/admin/refund")
def admin_refund(req: AdminRefundReq, _: bool = Depends(check_admin)):
    return service.refund_order(req.phone, req.out_trade_no, req.refund_amount, req.refund_reason)


# ---------- 静态前端（阶段 2 接入）----------
os.makedirs(STATIC_DIR, exist_ok=True)
app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
