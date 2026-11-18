#!/usr/bin/env python3
"""ADHOC-20261118-02 存量迁移：游客免费额度 2 次 → 1 次。

背景：产品口径改为「体验账户每个用户只能免费一次」（Oliver 2026-11-18）。
service.GUEST_QUOTA 已经改成 1，本脚本把存量游客行的 quota_total 一起改成 1；
新游客建号时直接用 GUEST_QUOTA=1，不需要再跑本脚本。

用法（默认 dry-run，只打印不改库）：
    export DATABASE_URL='postgresql+psycopg2://...'        # 生产必须先 pg_dump 备份
    .venv/bin/python scripts/dev/migrate_guest_quota_20261118.py            # 预演
    .venv/bin/python scripts/dev/migrate_guest_quota_20261118.py --apply    # 真正写库

规则（只有一条 UPDATE，幂等）：
    UPDATE users SET quota_total = 1
    WHERE is_guest = TRUE AND quota_total <> 1

  * 只动 quota_total；quota_used 原样保留。剩余次数由
    max(quota_total - quota_used, 0) 现算，所以迁移后自然是 0 或 1。
  * 登录用户（is_guest = FALSE）一律不动；LOGIN_FREE_QUOTA / 定价 / GUEST_IP_QUOTA
    都不在本脚本范围内。
  * 重复执行 --apply 影响 0 行（第二次起是 no-op）。

输出：迁移前后的游客 quota_total 分布（附剩余次数分布），以及「将影响 / 实际更新」行数。
"""
import argparse
import os
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

# 只为让 import db 通过；脚本不会调模型/短信
os.environ.setdefault("OPENAI_API_KEY", "dummy")
os.environ.setdefault("DEEPSEEK_API_KEY", "dummy")
os.environ.setdefault("RECHARGE_WHITELIST", "")

from sqlalchemy import text  # noqa: E402

import db  # noqa: E402

TARGET_QUOTA = 1

COUNT_SQL = text(
    "SELECT count(*) FROM users WHERE is_guest = TRUE AND quota_total <> :target"
)
UPDATE_SQL = text(
    "UPDATE users SET quota_total = :target "
    "WHERE is_guest = TRUE AND quota_total <> :target"
)
GUEST_ROWS_SQL = text("SELECT quota_total, quota_used FROM users WHERE is_guest = TRUE")


def _db_url():
    """打印目标库（隐藏密码），避免 apply 打错库。"""
    try:
        return db.engine.url.render_as_string(hide_password=True)
    except Exception:
        return str(db.engine.url)


def _snapshot(session):
    """返回 (游客行数, quota_total 分布, 剩余次数分布)。"""
    rows = session.execute(GUEST_ROWS_SQL).all()
    totals = Counter(t for t, _ in rows)
    remaining = Counter(max((t or 0) - (u or 0), 0) for t, u in rows)
    return len(rows), totals, remaining


def _project_after(before_total):
    """dry-run 预测：所有 quota_total <> 1 的行都变成 1（NULL 不受 SQL 影响）。"""
    after = Counter()
    for total, n in before_total.items():
        after[TARGET_QUOTA if total is not None and total != TARGET_QUOTA else total] += n
    return after


def _project_remaining_after(session):
    """dry-run 预测剩余次数：把受影响行的 quota_total 视为 1 重算。"""
    remaining = Counter()
    for total, used in session.execute(GUEST_ROWS_SQL).all():
        new_total = TARGET_QUOTA if total is not None and total != TARGET_QUOTA else total
        remaining[max((new_total or 0) - (used or 0), 0)] += 1
    return remaining


def _fmt_total_dist(dist):
    if not dist:
        return "（无游客行）"
    items = sorted(dist.items(), key=lambda kv: (kv[0] is None, kv[0] if kv[0] is not None else 0))
    return "，".join(f"{k if k is not None else 'NULL'}: {v} 行" for k, v in items)


def _fmt_remaining_dist(dist):
    if not dist:
        return "（无游客行）"
    items = sorted(dist.items(), key=lambda kv: (kv[0] is None, kv[0] if kv[0] is not None else 0))
    return "，".join(f"剩 {k if k is not None else 'NULL'} 次: {v} 人" for k, v in items)


def main():
    parser = argparse.ArgumentParser(
        description="把存量游客的 quota_total 从 2 改成 1（默认 dry-run）")
    parser.add_argument("--apply", action="store_true", help="真正写库（默认只预演）")
    args = parser.parse_args()

    session = db.get_session()
    try:
        guest_rows, before_total, before_remaining = _snapshot(session)
        planned = session.execute(COUNT_SQL, {"target": TARGET_QUOTA}).scalar() or 0

        print(f"[迁移] 目标：游客 quota_total → {TARGET_QUOTA}"
              f"（is_guest = TRUE AND quota_total <> {TARGET_QUOTA}）", flush=True)
        print(f"[迁移] 数据库：{_db_url()}", flush=True)
        print(f"[迁移] 模式：{'apply（写库）' if args.apply else 'dry-run（只读预演，不写库）'}",
              flush=True)
        print(f"[迁移] 前  quota_total 分布：{_fmt_total_dist(before_total)}"
              f"（游客共 {guest_rows} 行）", flush=True)
        print(f"[迁移] 前  剩余次数分布：{_fmt_remaining_dist(before_remaining)}", flush=True)
        print(f"[迁移] 将影响 {planned} 行", flush=True)

        if not args.apply:
            after_total = _project_after(before_total)
            after_remaining = _project_remaining_after(session)
            print(f"[迁移] 后（预测）quota_total 分布：{_fmt_total_dist(after_total)}", flush=True)
            print(f"[迁移] 后（预测）剩余次数分布：{_fmt_remaining_dist(after_remaining)}",
                  flush=True)
            print("[迁移] dry-run 未写入任何数据；确认无误后加 --apply 执行。", flush=True)
            return 0

        result = session.execute(UPDATE_SQL, {"target": TARGET_QUOTA})
        affected = result.rowcount if result.rowcount is not None else 0
        session.commit()

        _, after_total, after_remaining = _snapshot(session)
        print(f"[迁移] 实际更新 {affected} 行", flush=True)
        print(f"[迁移] 后  quota_total 分布：{_fmt_total_dist(after_total)}", flush=True)
        print(f"[迁移] 后  剩余次数分布：{_fmt_remaining_dist(after_remaining)}", flush=True)
        if affected == 0:
            print("[迁移] 没有需要迁移的游客行（幂等：已全部是 1）。", flush=True)
        else:
            print("[迁移] 完成。可再执行一次 --apply 验证影响 0 行（幂等）。", flush=True)
        return 0
    except Exception as e:
        session.rollback()
        print(f"[迁移] 失败，已回滚，未改动数据：{e}", file=sys.stderr, flush=True)
        return 1
    finally:
        session.close()


if __name__ == "__main__":
    raise SystemExit(main())
