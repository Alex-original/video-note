"""管理看板统计（只读），供 /api/admin/stats 调用。"""
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Mapping, Optional

import psutil
from sqlalchemy import func, or_, select, union

import db
import metrics
import payment

BJT = timezone(timedelta(hours=8))

FAIL_LABELS = {
    "resolve": "解析失败",
    "download": "下载失败",
    "transcribe": "转写失败",
    "summarize": "摘要失败",
    "merge": "汇总失败",
    "unknown": "其他",
}


def _today_start():
    now = datetime.now(tz=BJT)
    return now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def _sum(session, col, *filters):
    q = session.query(func.coalesce(func.sum(col), 0.0))
    for f in filters:
        q = q.filter(f)
    return float(q.scalar() or 0.0)


def _count(session, model, *filters):
    q = session.query(model)
    for f in filters:
        q = q.filter(f)
    return q.count()


def _exclude_internal(user_id_col):
    """SQL 条件：user_id 不属于内部账号（users.is_internal = TRUE）。

    用 NOT IN 子查询（users.id 非空），内部账号列表为空时条件恒真，不影响原口径。
    """
    return ~user_id_col.in_(select(db.User.id).where(db.User.is_internal.is_(True)))


def _external_user_filter():
    """users 表「外部账号」条件（is_internal 为 NULL 的旧数据按外部账号算）。"""
    return or_(db.User.is_internal.is_(None), db.User.is_internal.is_(False))


def _active_users(session, since, external=False):
    """活跃用户数（DAU 口径）：since 之后有行为事件或有任务的去重用户数。

    external=True 时剔除内部账号。用 UNION 合并两张表再 count distinct，
    避免「有事件又有任务」的用户被算两次。
    """
    internal_ids = select(db.User.id).where(db.User.is_internal.is_(True))
    event_ids = select(db.Event.user_id).where(db.Event.created_at >= since)
    task_ids = select(db.Task.user_id).where(db.Task.created_at >= since)
    if external:
        event_ids = event_ids.where(~db.Event.user_id.in_(internal_ids))
        task_ids = task_ids.where(~db.Task.user_id.in_(internal_ids))
    active = union(event_ids, task_ids).subquery()
    return int(session.query(func.count()).select_from(active).scalar() or 0)


def _day_key(ts):
    return datetime.fromtimestamp(ts, tz=BJT).strftime("%m-%d")


def _fmt_ts(ts):
    if not ts:
        return ""
    return datetime.fromtimestamp(ts, tz=BJT).strftime("%m-%d %H:%M")


def _source_url(platform, video_id):
    """按平台拼原站链接。

    tasks.bvid 存的是「平台内的视频 ID」：B站是 BV 号，抖音是 aweme_id。
    两个平台域名不同，不能都往 bilibili.com 上拼（抖音 ID 拼出来是死链）。
    """
    if not video_id:
        return ""
    if (platform or "") == "douyin":
        return f"https://www.douyin.com/video/{video_id}"
    return f"https://www.bilibili.com/video/{video_id}"


def _trend_7d(session):
    """近 7 天：每日任务数、消费、成本、新增用户。"""
    now = time.time()
    start = now - 7 * 24 * 3600
    days = [(datetime.now(tz=BJT) - timedelta(days=6 - i)).strftime("%m-%d") for i in range(7)]
    task_cnt = {d: 0 for d in days}
    cost_sum = {d: 0.0 for d in days}
    revenue_sum = {d: 0.0 for d in days}
    user_cnt = {d: 0 for d in days}

    for t in session.query(db.Task).filter(db.Task.created_at >= start).all():
        k = _day_key(t.created_at)
        if k in task_cnt:
            task_cnt[k] += 1
            cost_sum[k] += t.cost
    for b in session.query(db.Billing).filter(db.Billing.created_at >= start, db.Billing.type == "consume").all():
        k = _day_key(b.created_at)
        if k in revenue_sum:
            revenue_sum[k] += -b.amount  # consume 为负数
    for u in session.query(db.User).filter(db.User.created_at >= start).all():
        k = _day_key(u.created_at)
        if k in user_cnt:
            user_cnt[k] += 1

    return {
        "labels": days,
        "tasks": [task_cnt[d] for d in days],
        "cost": [round(cost_sum[d], 4) for d in days],
        "revenue": [round(revenue_sum[d], 2) for d in days],
        "new_users": [user_cnt[d] for d in days],
    }


def _system():
    import os
    cpu = psutil.cpu_percent(interval=0.5)
    mem = psutil.virtual_memory()
    disk = psutil.disk_usage("/data")
    try:
        load = os.getloadavg()
    except Exception:
        load = [0, 0, 0]
    c = metrics.snapshot()
    return {
        "cpu": round(cpu, 1),
        "mem_percent": mem.percent,
        "mem_used_gb": round(mem.used / 1024 ** 3, 1),
        "mem_total_gb": round(mem.total / 1024 ** 3, 1),
        "disk_percent": disk.percent,
        "disk_used_gb": round(disk.used / 1024 ** 3, 1),
        "disk_total_gb": round(disk.total / 1024 ** 3, 1),
        "load": [round(x, 2) for x in load],
        "llm_rate_limits": c.get("llm_rate_limits", 0),
        "llm_errors": c.get("llm_errors", 0),
        "asr_errors": c.get("asr_errors", 0),
    }


def get_admin_stats():
    """管理看板全量指标。打开看板时顺带做一次全局过期订单清理（幂等）。

    核心指标同时给出「全部」与「剔除内部账号」两套：后者字段以 _external 结尾，
    原有字段保持不变，避免管理端页面因字段缺失而挂掉。
    """
    payment.expire_stale_orders()
    session = db.get_session()
    try:
        today = _today_start()

        # 概览
        users_total = _count(session, db.User)
        users_today = _count(session, db.User, db.User.created_at >= today)
        revenue_total = -_sum(session, db.Billing.amount, db.Billing.type == "consume")
        revenue_today = -_sum(session, db.Billing.amount, db.Billing.type == "consume", db.Billing.created_at >= today)
        recharge_total = _sum(session, db.Billing.amount, db.Billing.type == "recharge")
        cost_total = _sum(session, db.Task.cost)
        cost_today = _sum(session, db.Task.cost, db.Task.created_at >= today)
        balance_total = _sum(session, db.User.balance)

        # 对外口径（剔除内部账号 id=3 之类）
        users_total_ext = _count(session, db.User, _external_user_filter())
        users_today_ext = _count(session, db.User, _external_user_filter(), db.User.created_at >= today)
        active_users_today = _active_users(session, today)
        active_users_today_ext = _active_users(session, today, external=True)
        revenue_total_ext = -_sum(session, db.Billing.amount, db.Billing.type == "consume",
                                  _exclude_internal(db.Billing.user_id))
        revenue_today_ext = -_sum(session, db.Billing.amount, db.Billing.type == "consume",
                                  db.Billing.created_at >= today,
                                  _exclude_internal(db.Billing.user_id))
        recharge_total_ext = _sum(session, db.Billing.amount, db.Billing.type == "recharge",
                                  _exclude_internal(db.Billing.user_id))
        balance_total_ext = _sum(session, db.User.balance, _external_user_filter())

        # 任务状态
        status = {k: _count(session, db.Task, db.Task.status == k)
                  for k in ("running", "completed", "failed", "cancelled")}
        completed = status["completed"]
        failed = status["failed"]
        cancelled = status["cancelled"]
        denom = completed + failed + cancelled
        stale = time.time() - 600
        stuck = _count(session, db.Task, db.Task.status == "running", db.Task.updated_at < stale)

        # 任务状态（对外口径）
        tasks_total_ext = _count(session, db.Task, _exclude_internal(db.Task.user_id))
        tasks_today_ext = _count(session, db.Task, db.Task.created_at >= today,
                                 _exclude_internal(db.Task.user_id))
        status_ext = {k: _count(session, db.Task, db.Task.status == k,
                                _exclude_internal(db.Task.user_id))
                      for k in ("running", "completed", "failed", "cancelled")}
        completed_ext = status_ext["completed"]
        denom_ext = status_ext["completed"] + status_ext["failed"] + status_ext["cancelled"]

        # 失败原因
        fail_rows = (session.query(db.Task.fail_reason, func.count())
                     .filter(db.Task.status == "failed")
                     .group_by(db.Task.fail_reason).all())
        fail_reasons = {FAIL_LABELS.get(r[0] or "unknown", "其他"): r[1] for r in fail_rows}

        # 成本明细
        cost_detail = {
            "input_tokens": int(_sum(session, db.Task.input_tokens)),
            "output_tokens": int(_sum(session, db.Task.output_tokens)),
            "asr_seconds": round(_sum(session, db.Task.asr_seconds), 0),
            "avg_cost": round(cost_total / completed, 4) if completed else 0.0,
            "subtitle": _count(session, db.Task, db.Task.status == "completed", db.Task.asr_seconds == 0),
            "transcribe": _count(session, db.Task, db.Task.status == "completed", db.Task.asr_seconds > 0),
        }

        trend = _trend_7d(session)

        # 充值意向（点击充值按钮次数）
        recharge_clicks_total = _count(session, db.Event, db.Event.type == "recharge_click")
        recharge_clicks_today = _count(session, db.Event, db.Event.type == "recharge_click", db.Event.created_at >= today)
        recharge_clicks_users = session.query(func.count(func.distinct(db.Event.user_id))).filter(db.Event.type == "recharge_click").scalar() or 0

        return {
            "overview": {
                "users_total": users_total, "users_today": users_today,
                "revenue_total": round(revenue_total, 2), "revenue_today": round(revenue_today, 2),
                "recharge_total": round(recharge_total, 2),
                "cost_total": round(cost_total, 4), "cost_today": round(cost_today, 4),
                "margin_total": round(revenue_total - cost_total, 4),
                "balance_total": round(balance_total, 2),
                # 对外口径：剔除内部账号（is_internal = TRUE）
                "users_total_external": users_total_ext,
                "users_today_external": users_today_ext,
                "active_users_today": active_users_today,
                "active_users_today_external": active_users_today_ext,
                "revenue_total_external": round(revenue_total_ext, 2),
                "revenue_today_external": round(revenue_today_ext, 2),
                "recharge_total_external": round(recharge_total_ext, 2),
                "balance_total_external": round(balance_total_ext, 2),
            },
            "tasks": {
                "total": sum(status.values()), "today": _count(session, db.Task, db.Task.created_at >= today),
                "status": status,
                "success_rate": round(completed / denom * 100, 1) if denom else 0.0,
                "stuck": stuck,
                # 对外口径：剔除内部账号
                "total_external": tasks_total_ext,
                "today_external": tasks_today_ext,
                "completed_external": completed_ext,
                "success_rate_external": round(completed_ext / denom_ext * 100, 1) if denom_ext else 0.0,
            },
            "recharge_intent": {
                "clicks_total": recharge_clicks_total,
                "clicks_today": recharge_clicks_today,
                "users": recharge_clicks_users,
            },
            "fail_reasons": fail_reasons,
            "cost_detail": cost_detail,
            "trend_7d": trend,
            "system": _system(),
        }
    finally:
        session.close()


def mask_phone(phone):
    """手机号脱敏（展示层默认口径）。

    - 11 位号码：保留前 3 后 4，中间 ****（138****1234）；
    - 其他非空号码：保留首 3 与末 2，中间 ****；
    - 去掉首尾空白后不足 7 位：整体 ****，避免短号/脏数据漏出。
    None / 空串原样返回（游客账号没有手机号，前端按空值渲染）。
    """
    if phone is None:
        return None
    s = str(phone).strip()
    if not s:
        return s
    if len(s) == 11:
        return f"{s[:3]}****{s[-4:]}"
    if len(s) >= 7:
        return f"{s[:3]}****{s[-2:]}"
    return "****"


def _paginate(data, total, page, page_size, full_phone=False):
    """组装分页响应；默认把 rows 里的 phone 脱敏。

    脱敏收口在这一层而不是各表分支里：以后新增含 phone 的表也不会漏。
    full_phone=True 时原样返回（调用方负责鉴权 + 审计，见 main.admin_table）。
    """
    if not full_phone:
        for row in data:
            if "phone" in row:
                row["phone"] = mask_phone(row["phone"])
    return {
        "rows": data,
        "total": total,
        "page": page,
        "page_size": page_size,
        "pages": max(1, (total + page_size - 1) // page_size),
    }


# ---------------------------------------------------------------------------
# 表读取：注册表 + 显式白名单（默认拒绝）
# ---------------------------------------------------------------------------

# viewer 显式白名单：表名 -> 允许读取的字段集合。
#
# 为什么放在 stats.py 而不是 main.py：
#   1) 字段级过滤必须在查询层落地（session.query 只 SELECT 白名单列）。这个
#      能力和「表 -> 查询构造器」注册表都在 stats.py，白名单与注册表放在一起，
#      新增表时在同一处就能看到「未列出 = 不可见」的约束，不会出现 main 已放行、
#      stats 却按全列查询的错位。
#   2) main.py 只负责鉴权和 HTTP 语义（403/404），不持有数据面策略。
#
# 当前为空：viewer 访问任何明细表都返回 403「数据表不可见」，与上一轮 lead
# 批准的「viewer 只保留 /api/admin/stats」一致。以后要开放某张表，必须在这里
# 显式写表名和字段集合；未列出的表 / 字段一律不可见（fail-closed）。
VIEWER_ALLOWED: dict[str, set[str]] = {}

# 任何角色都永远不可读的表（连字段级也不给）。
# 优先级高于 VIEWER_ALLOWED：即使有人误把 sms_codes 写进白名单，get_table 也会
# 在打开查询前返回 None，接口层按 404/403 拒绝，绝不会查这一张表。
NEVER_READABLE = frozenset({"sms_codes"})


@dataclass(frozen=True)
class TableSpec:
    """一张表的读取规格（注册表 value）。

    - read_all: admin 完整读取，保留原有行构造（join / 展示字段 / 格式化）。
    - model: 统计总数用。
    - columns: viewer 字段级白名单**可投影**的列（公开字段名 -> SQLAlchemy 列）。
      不在 columns 里的字段不能被白名单选中，避免放行一个查不出来的字段。
      只依赖单列的展示字段（如 preset / fail_reason）可配 formatters；
      url / download 这类由多列派生的字段不在此开放，白名单若写了会整表拒绝。
    - order_by: 统一按主键倒序。
    - join / join_fields: 只有选中的字段命中 join_fields 才 JOIN，白名单只选
      本表字段时不会多一次关联。
    - formatters: 查询后的展示格式化（时间戳 / 布尔等），不额外查列。
    """
    read_all: Callable[[Any, int, int], tuple[list[dict], int]]
    model: Any = None
    columns: Mapping[str, Any] = field(default_factory=dict)
    order_by: Any = None
    join: Optional[tuple[Any, Any]] = None
    join_fields: frozenset = frozenset()
    formatters: Mapping[str, Callable[[Any], Any]] = field(default_factory=dict)


def _read_users(session, offset, limit):
    total = session.query(db.User).count()
    rows = (session.query(db.User).order_by(db.User.id.desc())
            .offset(offset).limit(limit).all())
    return ([{"id": u.id, "phone": u.phone, "balance": u.balance,
              "is_internal": bool(u.is_internal),
              "created_at": _fmt_ts(u.created_at)} for u in rows], total)


def _read_tasks(session, offset, limit):
    total = session.query(db.Task).count()
    rows = (session.query(db.Task, db.User.phone)
            .join(db.User, db.Task.user_id == db.User.id)
            .order_by(db.Task.id.desc())
            .offset(offset).limit(limit).all())
    result = []
    for t, phone in rows:
        fr = t.fail_reason or ""
        result.append({
            "id": t.id, "phone": phone, "title": t.title, "status": t.status,
            "preset": t.preset_name or "",
            "fail_reason": FAIL_LABELS.get(fr, "其他") if fr else "",
            "message": t.message or "",
            "cost": round(t.cost, 4), "bvid": t.bvid or "",
            "platform": t.platform or "bilibili",
            # 原站链接：bvid 列存的是「平台内的视频 ID」，两个平台域名不同，不能都拼 bilibili
            "url": _source_url(t.platform, t.bvid),
            # 有产物的任务给个下载入口（前端见到这个键就渲染按钮）
            "download": t.id if (t.status == "completed" and t.result_file) else "",
            "created_at": _fmt_ts(t.created_at),
        })
    return result, total


def _read_billing(session, offset, limit):
    total = session.query(db.Billing).count()
    rows = (session.query(db.Billing, db.User.phone)
            .join(db.User, db.Billing.user_id == db.User.id)
            .order_by(db.Billing.id.desc())
            .offset(offset).limit(limit).all())
    return ([{"id": b.id, "phone": phone, "amount": b.amount, "type": b.type,
              "task_id": b.task_id, "created_at": _fmt_ts(b.created_at)}
             for b, phone in rows], total)


def _read_orders(session, offset, limit):
    total = session.query(db.Order).count()
    rows = (session.query(db.Order, db.User.phone)
            .join(db.User, db.Order.user_id == db.User.id)
            .order_by(db.Order.id.desc())
            .offset(offset).limit(limit).all())
    return ([{"id": o.id, "phone": phone, "amount": o.amount, "status": o.status,
              "provider": o.provider, "out_trade_no": o.out_trade_no,
              "created_at": _fmt_ts(o.created_at),
              "paid_at": _fmt_ts(o.paid_at) if o.paid_at else ""}
             for o, phone in rows], total)


def _read_events(session, offset, limit):
    total = session.query(db.Event).count()
    rows = (session.query(db.Event, db.User.phone)
            .join(db.User, db.Event.user_id == db.User.id)
            .order_by(db.Event.id.desc())
            .offset(offset).limit(limit).all())
    return ([{"id": e.id, "phone": phone, "type": e.type,
              "created_at": _fmt_ts(e.created_at)} for e, phone in rows], total)


def _read_feedback(session, offset, limit):
    total = session.query(db.Feedback).count()
    rows = (session.query(db.Feedback, db.User.phone)
            .join(db.User, db.Feedback.user_id == db.User.id)
            .order_by(db.Feedback.id.desc())
            .offset(offset).limit(limit).all())
    return ([{"id": f.id, "phone": phone, "category": f.category,
              "content": f.content, "created_at": _fmt_ts(f.created_at)}
             for f, phone in rows], total)


# 表名 -> 读取规格。**默认行为是“未注册即 None”（默认拒绝）**：
# 以后新增表必须在这里显式注册一次；不注册的表在接口层就是 404，viewer 永远
# 无法通过“加一张表”顺带获得可见性。
TABLE_SPECS: dict[str, TableSpec] = {
    "users": TableSpec(
        read_all=_read_users,
        model=db.User,
        columns={
            "id": db.User.id,
            "phone": db.User.phone,
            "balance": db.User.balance,
            "is_internal": db.User.is_internal,
            "created_at": db.User.created_at,
        },
        order_by=db.User.id.desc(),
        formatters={"is_internal": bool, "created_at": _fmt_ts},
    ),
    "tasks": TableSpec(
        read_all=_read_tasks,
        model=db.Task,
        columns={
            "id": db.Task.id,
            "phone": db.User.phone,
            "title": db.Task.title,
            "status": db.Task.status,
            "preset": db.Task.preset_name,
            "fail_reason": db.Task.fail_reason,
            "message": db.Task.message,
            "cost": db.Task.cost,
            "bvid": db.Task.bvid,
            "platform": db.Task.platform,
            "created_at": db.Task.created_at,
        },
        order_by=db.Task.id.desc(),
        join=(db.User, db.Task.user_id == db.User.id),
        join_fields=frozenset({"phone"}),
        formatters={
            "preset": lambda v: v or "",
            "fail_reason": lambda v: FAIL_LABELS.get(v, "其他") if v else "",
            "message": lambda v: v or "",
            "cost": lambda v: round(v, 4),
            "bvid": lambda v: v or "",
            "platform": lambda v: v or "bilibili",
            "created_at": _fmt_ts,
        },
    ),
    "billing": TableSpec(
        read_all=_read_billing,
        model=db.Billing,
        columns={
            "id": db.Billing.id,
            "phone": db.User.phone,
            "amount": db.Billing.amount,
            "type": db.Billing.type,
            "task_id": db.Billing.task_id,
            "created_at": db.Billing.created_at,
        },
        order_by=db.Billing.id.desc(),
        join=(db.User, db.Billing.user_id == db.User.id),
        join_fields=frozenset({"phone"}),
        formatters={"created_at": _fmt_ts},
    ),
    "orders": TableSpec(
        read_all=_read_orders,
        model=db.Order,
        columns={
            "id": db.Order.id,
            "phone": db.User.phone,
            "amount": db.Order.amount,
            "status": db.Order.status,
            "provider": db.Order.provider,
            "out_trade_no": db.Order.out_trade_no,
            "created_at": db.Order.created_at,
            "paid_at": db.Order.paid_at,
        },
        order_by=db.Order.id.desc(),
        join=(db.User, db.Order.user_id == db.User.id),
        join_fields=frozenset({"phone"}),
        formatters={"created_at": _fmt_ts, "paid_at": lambda v: _fmt_ts(v) if v else ""},
    ),
    "events": TableSpec(
        read_all=_read_events,
        model=db.Event,
        columns={
            "id": db.Event.id,
            "phone": db.User.phone,
            "type": db.Event.type,
            "created_at": db.Event.created_at,
        },
        order_by=db.Event.id.desc(),
        join=(db.User, db.Event.user_id == db.User.id),
        join_fields=frozenset({"phone"}),
        formatters={"created_at": _fmt_ts},
    ),
    "feedback": TableSpec(
        read_all=_read_feedback,
        model=db.Feedback,
        columns={
            "id": db.Feedback.id,
            "phone": db.User.phone,
            "category": db.Feedback.category,
            "content": db.Feedback.content,
            "created_at": db.Feedback.created_at,
        },
        order_by=db.Feedback.id.desc(),
        join=(db.User, db.Feedback.user_id == db.User.id),
        join_fields=frozenset({"phone"}),
        formatters={"created_at": _fmt_ts},
    ),
}


def get_table(name, page=1, page_size=20, full_phone=False, viewer_fields=None):
    """数据库表查看器：分页返回指定表（默认手机号脱敏）。

    - viewer_fields=None：admin 完整读取，行构造与历史行为一致。
    - viewer_fields=集合：viewer 字段级读取。只有集合里的字段会进入 SELECT
      （session.query 只列这些列），未注册的表 / 未列出的字段一律返回 None，
      由 main.admin_table 转成 403；viewer 永远拿不到 full_phone。

    默认拒绝：TABLE_SPECS 未注册的表返回 None（新增表默认不可读）；
    NEVER_READABLE 里的表对任何角色都返回 None（sms_codes 连字段级都不给）。
    """
    if page < 1:
        page = 1
    if page_size < 1:
        page_size = 20
    if name in NEVER_READABLE:
        return None
    spec = TABLE_SPECS.get(name)
    if spec is None:
        return None
    offset = (page - 1) * page_size
    session = db.get_session()
    try:
        if viewer_fields is None:
            rows, total = spec.read_all(session, offset, page_size)
            return _paginate(rows, total, page, page_size, full_phone=full_phone)

        # viewer：字段级白名单。空集合 / 含不可投影字段 → 整表拒绝，不静默降级。
        fields = set(viewer_fields)
        selected = [f for f in spec.columns if f in fields]  # 按注册顺序，结果稳定
        if not fields or len(selected) != len(fields) or spec.model is None:
            return None
        cols = [spec.columns[f].label(f) for f in selected]
        query = session.query(*cols)
        if spec.join is not None and (set(selected) & spec.join_fields):
            target, onclause = spec.join
            query = query.join(target, onclause)
        rows = query.order_by(spec.order_by).offset(offset).limit(page_size).all()
        data = []
        for row in rows:
            mapping = row._mapping
            data.append({
                f: (spec.formatters[f](mapping[f]) if f in spec.formatters else mapping[f])
                for f in selected
            })
        total = int(session.query(func.count()).select_from(spec.model).scalar() or 0)
        # 即使调用方误传 full_phone=True，viewer 路径也强制脱敏。
        return _paginate(data, total, page, page_size, full_phone=False)
    finally:
        session.close()

