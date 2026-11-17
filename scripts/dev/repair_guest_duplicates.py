#!/usr/bin/env python3
"""ADHOC-20261118-01 存量清理：合并重复的游客账户（影子行）。

背景：service.get_or_create_guest 原来「先 SELECT 再 INSERT」没有互斥，同一浏览器的并发
请求会各建一行游客账户。生产实测 46 个 guest_key 重复、共 96 行（多出 50 个影子账号），
导致免费额度翻倍、任务分散在多行上（页面只显示 id 最小的那一行）。

用法（默认 dry-run，只打印不改库）：
    export DATABASE_URL='postgresql+psycopg2://...'        # 生产必须先 pg_dump 备份
    .venv/bin/python scripts/dev/repair_guest_duplicates.py            # 预演
    .venv/bin/python scripts/dev/repair_guest_duplicates.py --apply    # 真正写库

规则：
  * 按 guest_key 分组（is_guest 且 guest_key 非空），只处理 >1 行的组；
    单行的 key 不动（本来就没有重复）。
  * canonical（保留行）= 组内任务数最多者，并列取 id 最小；**canonical 保留不删**，
    guest_key 不动、quota_used 封顶——这样浏览器退出登录后仍是「已用完」，
    不会重新建号白拿体验额度，GUEST_IP_QUOTA 的合计也不会被重置。
  * 其它行的 tasks / events / billing / sessions / presets / orders / feedback 的 user_id
    全部改到 canonical；任务逐条搬（撞 uniq_task_running 的跳过并计数，不整批失败）。
  * canonical.quota_used = min(组内各行 quota_used 之和, quota_total)，避免合并后额度翻倍。
  * 只删影子行；删不掉（仍有外键引用）时把该行 guest_key 置 NULL 保留行，记日志，不丢数据。
  * --apply 成功后尝试建唯一索引 uq_users_guest_key；失败只打印原因，不中断（存量可能还没清干净）。

报告：scripts/dev/repair_guest_duplicates_report.txt（dry-run / apply 都写）。
      --apply 另外写一份带时间戳的副本 repair_guest_duplicates_report.apply-<时间>.txt 留档。
"""
import argparse
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

# 只为让 import db 通过；脚本不会调模型/短信
os.environ.setdefault("OPENAI_API_KEY", "dummy")
os.environ.setdefault("DEEPSEEK_API_KEY", "dummy")
os.environ.setdefault("RECHARGE_WHITELIST", "")

from sqlalchemy import func, text  # noqa: E402
from sqlalchemy.exc import IntegrityError  # noqa: E402

import db  # noqa: E402

# 与 service.GUEST_QUOTA 保持一致。这里不 import service：它会把 video_to_note
# （模块级就建 OpenAI client）一起拉进来，清理脚本不该依赖模型配置。
DEFAULT_GUEST_QUOTA = 2

REPORT_PATH = ROOT / "scripts" / "dev" / "repair_guest_duplicates_report.txt"

# 影子行上可能挂着引用的表：除 tasks 外都可以整批 UPDATE
REF_MODELS = (db.Event, db.Billing, db.Session, db.Preset, db.Order, db.Feedback)


def _dup_keys(session):
    """列出有重复行的 guest_key 及行数（确定性排序，便于对照报告）。"""
    return (session.query(db.User.guest_key, func.count(db.User.id).label("n"))
            .filter(db.User.is_guest == True,  # noqa: E712  SQLAlchemy 需要 ==
                    db.User.guest_key.isnot(None),
                    db.User.guest_key != "")
            .group_by(db.User.guest_key)
            .having(func.count(db.User.id) > 1)
            .order_by(db.User.guest_key)
            .all())


def _total_guest_rows(session):
    """游客行总数（只数 is_guest，登录账号不参与清理，别把它们算进前后对比）。"""
    return (session.query(func.count(db.User.id))
            .filter(db.User.is_guest == True).scalar()) or 0  # noqa: E712


def _build_plan(session, guest_key):
    """算出一个 guest_key 的合并方案（不写库）。"""
    rows = (session.query(db.User)
            .filter(db.User.guest_key == guest_key, db.User.is_guest == True)  # noqa: E712
            .order_by(db.User.id)
            .all())
    if len(rows) < 2:
        return None
    task_counts = {}
    for u in rows:
        task_counts[u.id] = (session.query(func.count(db.Task.id))
                             .filter(db.Task.user_id == u.id).scalar() or 0)
    # canonical = 任务数最多，并列取 id 最小
    canonical = min(rows, key=lambda u: (-task_counts[u.id], u.id))
    shadow_ids = [u.id for u in rows if u.id != canonical.id]
    ref_counts = {m.__tablename__: 0 for m in (db.Task,) + REF_MODELS}
    task_ids = (session.query(db.Task.id)
                .filter(db.Task.user_id.in_(shadow_ids))
                .order_by(db.Task.id).all()) if shadow_ids else []
    for sid in shadow_ids:
        ref_counts["tasks"] += task_counts[sid]
        for m in REF_MODELS:
            ref_counts[m.__tablename__] += (session.query(func.count(m.id))
                                            .filter(m.user_id == sid).scalar() or 0)
    quota_sum = sum((u.quota_used or 0) for u in rows)
    quota_total = canonical.quota_total or DEFAULT_GUEST_QUOTA
    return {
        "guest_key": guest_key,
        "rows": [{"id": u.id, "quota_used": u.quota_used or 0,
                  "quota_total": u.quota_total or DEFAULT_GUEST_QUOTA,
                  "tasks": task_counts[u.id]} for u in rows],
        "canonical_id": canonical.id,
        "shadow_ids": shadow_ids,
        "ref_counts": ref_counts,
        # 具体任务 id：生产上只有 21 个任务挂在重复行上，列出来便于人工核对（如任务 205）
        "task_ids": [t.id for t in task_ids],
        "quota_sum": quota_sum,
        "quota_total": quota_total,
        "quota_used_after": min(quota_sum, quota_total),
    }


def _merge_tasks(session, shadow_ids, target_id, stats):
    """逐条把影子行的任务迁到 canonical；撞进行中唯一索引的跳过，不让整批回滚。"""
    for sid in shadow_ids:
        tasks = (session.query(db.Task)
                 .filter(db.Task.user_id == sid)
                 .order_by(db.Task.id)
                 .all())
        for t in tasks:
            try:
                with session.begin_nested():
                    t.user_id = target_id
                stats["tasks_moved"] += 1
            except IntegrityError:
                stats["tasks_skipped"].append(t.id)
                print(f"  [跳过] 任务 {t.id} → 用户 {target_id} 撞 uniq_task_running，保留原样",
                      flush=True)


def _merge_refs(session, shadow_ids, target_id, stats):
    """把影子行上的其它引用整批改挂到 canonical。"""
    for m in REF_MODELS:
        n = 0
        for sid in shadow_ids:
            try:
                with session.begin_nested():
                    n += (session.query(m)
                          .filter(m.user_id == sid)
                          .update({m.user_id: target_id}, synchronize_session=False))
            except IntegrityError as e:
                print(f"  [跳过] {m.__tablename__} 中 user_id={sid} 的记录搬不动：{e}",
                      flush=True)
        stats["refs_moved"][m.__tablename__] += n


def _drop_rows(session, shadow_ids, stats):
    """删除影子行；有外键引用删不掉时把 guest_key 置 NULL 保留行。"""
    for sid in shadow_ids:
        try:
            with session.begin_nested():
                session.query(db.User).filter(db.User.id == sid).delete(
                    synchronize_session=False)
            stats["rows_deleted"] += 1
            continue
        except IntegrityError as e:
            print(f"  [警告] 影子行 {sid} 删除失败（仍有外键引用），改为置空 guest_key：{e}",
                  flush=True)
        except Exception as e:  # 兜底：任何删不掉的异常都走降级，不丢数据
            print(f"  [警告] 影子行 {sid} 删除异常，改为置空 guest_key：{e}", flush=True)
        try:
            with session.begin_nested():
                session.query(db.User).filter(db.User.id == sid).update(
                    {db.User.guest_key: None}, synchronize_session=False)
            stats["rows_downgraded"] += 1
            stats["downgraded_ids"].append(sid)
        except Exception as e:
            print(f"  [警告] 影子行 {sid} 降级也失败，保留原样：{e}", flush=True)
            stats["rows_keep"] += 1


def _apply_plan(session, plan):
    """按方案写库（一个 key 一个事务）。返回本 key 的统计。"""
    stats = {
        "tasks_moved": 0, "tasks_skipped": [],
        "refs_moved": {m.__tablename__: 0 for m in REF_MODELS},
        "rows_deleted": 0, "rows_downgraded": 0, "rows_keep": 0, "downgraded_ids": [],
    }
    try:
        _merge_tasks(session, plan["shadow_ids"], plan["canonical_id"], stats)
        _merge_refs(session, plan["shadow_ids"], plan["canonical_id"], stats)
        session.query(db.User).filter(db.User.id == plan["canonical_id"]).update(
            {db.User.quota_used: plan["quota_used_after"]}, synchronize_session=False)
        _drop_rows(session, plan["shadow_ids"], stats)
        session.commit()
    except Exception:
        session.rollback()
        raise
    return stats


def _new_stats():
    return {
        "keys_seen": 0,          # 有重复的 key 数
        "keys_processed": 0,     # 实际合并的 key 数
        "keys_failed": [],       # 处理失败的 key
        "tasks_moved": 0, "tasks_skipped": [],
        "refs_moved": {m.__tablename__: 0 for m in REF_MODELS},
        "rows_deleted": 0, "rows_downgraded": 0, "rows_keep": 0,
        "downgraded_ids": [],
        "quota_before": 0, "quota_after": 0,
    }


def _fmt_plan(plan, applied=False):
    rows = " / ".join(f"#{r['id']}(任务{r['tasks']}, 配额{r['quota_used']}/{r['quota_total']})"
                      for r in plan["rows"])
    verb = "已搬" if applied else "将搬"
    task_ids = plan.get("task_ids") or []
    task_note = f"（id={task_ids}）" if task_ids else ""
    return (f"  key={plan['guest_key'][:16]}… canonical=#{plan['canonical_id']} "
            f"影子行={plan['shadow_ids']}\n"
            f"    行：{rows}\n"
            f"    {verb}：任务 {plan['ref_counts'].get('tasks', 0)}{task_note}，"
            f"事件 {plan['ref_counts'].get('events', 0)}，"
            f"账单 {plan['ref_counts'].get('billing', 0)}，"
            f"会话 {plan['ref_counts'].get('sessions', 0)}，"
            f"标签 {plan['ref_counts'].get('presets', 0)}，"
            f"订单 {plan['ref_counts'].get('orders', 0)}，"
            f"反馈 {plan['ref_counts'].get('feedback', 0)}\n"
            f"    配额：quota_used {plan['quota_sum']} → {plan['quota_used_after']}"
            f"（quota_total={plan['quota_total']}）")


def _report_text(mode, started_at, db_url, plans, stats, rows_before, rows_after,
                 index_state, extra_lines=None):
    lines = []
    lines.append("video-note 游客重复账户清理报告")
    lines.append("=" * 60)
    lines.append(f"模式：{mode}")
    lines.append(f"开始时间：{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(started_at))}")
    lines.append(f"数据库：{db_url}")
    lines.append(f"游客行数：{rows_before} → {rows_after}")
    lines.append("")
    handled = stats["keys_processed"] if mode == "apply" else len(plans)
    lines.append(f"有重复的 guest_key：{stats['keys_seen']} 个；"
                 f"{'预演' if mode == 'dry-run' else '实际合并'}：{handled} 个；"
                 f"跳过（失败/未处理）：{stats['keys_seen'] - handled} 个")
    if stats["keys_failed"]:
        lines.append(f"处理失败（跳过）：{stats['keys_failed']}")
    lines.append(f"搬任务：{stats['tasks_moved']} 条"
                 + (f"（撞 uniq_task_running 跳过 {stats['tasks_skipped']}）"
                    if stats["tasks_skipped"] else ""))
    for name, n in stats["refs_moved"].items():
        if n:
            lines.append(f"搬 {name}：{n} 条")
    lines.append(f"删除影子行：{stats['rows_deleted']} 行；"
                 f"降级（guest_key 置 NULL）：{stats['rows_downgraded']} 行"
                 + (f"，降级行 id={stats['downgraded_ids']}" if stats["downgraded_ids"] else ""))
    if stats.get("rows_keep"):
        lines.append(f"未能删除也未降级（保留原样）：{stats['rows_keep']} 行")
    if stats.get("quota_before") or stats.get("quota_after"):
        lines.append(f"quota_used 合计：所有行相加 {stats['quota_before']} → 封顶后 "
                     f"{stats['quota_after']}（每组不超过 quota_total）")
    lines.append(f"唯一索引 uq_users_guest_key：{index_state}")
    lines.append("canonical 处理：保留该行（guest_key 不变、quota_used 封顶），只删影子行；"
                 "退出登录不会重新拿到体验额度")
    if mode == "dry-run":
        lines.append("")
        lines.append("这是 dry-run，没有写入任何数据。确认无误后加 --apply 执行。")
    lines.append("")
    lines.append("明细：")
    lines.extend(_fmt_plan(p, applied=(mode == "apply")) for p in plans)
    if not plans:
        lines.append("  无重复，跳过。")
    if extra_lines:
        lines.extend(extra_lines)
    return "\n".join(lines) + "\n"


def _index_state(session, dry_run):
    """唯一索引当前状态文案（dry-run 不创建，只是如实报告）。"""
    exists = False
    if db.engine.dialect.name == "postgresql":
        exists = bool(session.execute(text(
            "SELECT count(*) FROM pg_indexes WHERE indexname = 'uq_users_guest_key'"
        )).scalar())
    if exists:
        return "已就绪"
    return "未就绪（dry-run 不创建，--apply 成功后自动建）" if dry_run else "未就绪（见 stdout 警告）"


def _write_report(text, mode, started_at):
    """写主报告；--apply 另外写一份带时间戳的副本留档。"""
    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    REPORT_PATH.write_text(text, encoding="utf-8")
    paths = [REPORT_PATH]
    if mode == "apply":
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(started_at))
        archive = REPORT_PATH.with_name(f"repair_guest_duplicates_report.apply-{stamp}.txt")
        archive.write_text(text, encoding="utf-8")
        paths.append(archive)
    return paths


def main(argv=None):
    parser = argparse.ArgumentParser(description="合并重复的游客账户（默认 dry-run）")
    parser.add_argument("--apply", action="store_true", help="真正写库（默认只预演）")
    args = parser.parse_args(argv)
    mode = "apply" if args.apply else "dry-run"
    started_at = time.time()
    db_url = str(db.engine.url)  # sqlalchemy 的 URL.__str__ 会把密码显示成 ***

    print(f"[清理] 模式={mode} 数据库={db_url}", flush=True)
    session = db.get_session()
    try:
        rows_before = _total_guest_rows(session)
        dup = _dup_keys(session)
        stats = _new_stats()
        stats["keys_seen"] = len(dup)
        plans = []
        print(f"[清理] 游客总行数={rows_before}，有重复的 guest_key={len(dup)} 个", flush=True)
        if not dup:
            print("[清理] 无重复，跳过。", flush=True)
            report = _report_text(mode, started_at, db_url, [], stats, rows_before,
                                  rows_before, _index_state(session, dry_run=not args.apply))
            for p in _write_report(report, mode, started_at):
                print(f"[清理] 报告已写入 {p}", flush=True)
            return 0

        for guest_key, n in dup:
            plan = _build_plan(session, guest_key)
            if not plan:
                continue
            plans.append(plan)
            print(f"[清理] {mode} guest_key={guest_key[:16]}… 行数={n}", flush=True)
            print(_fmt_plan(plan), flush=True)
            stats["quota_before"] += plan["quota_sum"]
            stats["quota_after"] += plan["quota_used_after"]
            if not args.apply:
                continue
            try:
                one = _apply_plan(session, plan)
            except Exception as e:
                session.rollback()
                stats["keys_failed"].append(guest_key)
                print(f"  [失败] guest_key={guest_key[:16]}… 合并失败，跳过：{e}", flush=True)
                continue
            stats["keys_processed"] += 1
            stats["tasks_moved"] += one["tasks_moved"]
            stats["tasks_skipped"].extend(one["tasks_skipped"])
            for k, v in one["refs_moved"].items():
                stats["refs_moved"][k] += v
            stats["rows_deleted"] += one["rows_deleted"]
            stats["rows_downgraded"] += one["rows_downgraded"]
            stats["rows_keep"] += one["rows_keep"]
            stats["downgraded_ids"].extend(one["downgraded_ids"])
            print(f"  [完成] 搬任务 {one['tasks_moved']}，删行 {one['rows_deleted']}，"
                  f"降级 {one['rows_downgraded']}", flush=True)

        if args.apply:
            try:
                # 合并事务已提交，这里再读一次总数
                rows_after = _total_guest_rows(session)
            except Exception:
                rows_after = rows_before
            index_ok = db.ensure_guest_unique_index()
            if not index_ok:
                print("[清理] 唯一索引仍建不起来（可能还有没清掉的重复/其它阻塞），"
                      "不影响已完成的数据合并，可再跑一次 --apply", flush=True)
        else:
            rows_after = rows_before

        report = _report_text(mode, started_at, db_url, plans, stats, rows_before,
                              rows_after, _index_state(session, dry_run=not args.apply))
        for p in _write_report(report, mode, started_at):
            print(f"[清理] 报告已写入 {p}", flush=True)
        if args.apply:
            print(f"[清理] 汇总：key {stats['keys_processed']}/{stats['keys_seen']}，"
                  f"任务 {stats['tasks_moved']}，事件 {stats['refs_moved'].get('events', 0)}，"
                  f"删行 {stats['rows_deleted']}，降级 {stats['rows_downgraded']}，"
                  f"失败 {len(stats['keys_failed'])}，"
                  f"唯一索引={_index_state(session, dry_run=False)}",
                  flush=True)
        else:
            planned_tasks = sum(p["ref_counts"].get("tasks", 0) for p in plans)
            planned_events = sum(p["ref_counts"].get("events", 0) for p in plans)
            planned_rows = sum(len(p["shadow_ids"]) for p in plans)
            print(f"[清理] 汇总（预演，未写库）：key {len(plans)}/{stats['keys_seen']}，"
                  f"将搬任务 {planned_tasks}，将搬事件 {planned_events}，"
                  f"将删行 {planned_rows}，"
                  f"唯一索引={_index_state(session, dry_run=True)}", flush=True)
        return 0 if not stats["keys_failed"] else 1
    finally:
        session.close()


if __name__ == "__main__":
    raise SystemExit(main())
