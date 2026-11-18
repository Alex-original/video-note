"""数据库模型与会话管理（PostgreSQL + SQLAlchemy）。

时间字段统一存 Unix 时间戳（float），与 app.py 的 time.time() 保持一致。
"""
import os

from sqlalchemy import Boolean, Column, Float, ForeignKey, Integer, String, Text, create_engine, text
from sqlalchemy.orm import declarative_base, sessionmaker

DATABASE_URL = os.getenv(
    "DATABASE_URL",
    "postgresql+psycopg2://video_note:video_note@db:5432/video_note",
)

engine = create_engine(DATABASE_URL, pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
Base = declarative_base()


class User(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True)
    # 游客没有手机号（NULL）。Postgres 的 UNIQUE 允许多个 NULL，所以不影响登录用户唯一性。
    phone = Column(String(20), unique=True, nullable=True, index=True)
    balance = Column(Float, nullable=False, default=0.0)  # 余额（元），预留计费
    bili_cookie = Column(Text, nullable=True, default="")  # 用户自己的 B站 cookie（Netscape 文本，空=未登录）
    created_at = Column(Float, nullable=False)
    # ---- 体验账户（游客）----
    guest_key = Column(String(64), nullable=True, index=True)  # 浏览器 localStorage 的 UUID
    ip = Column(String(64), nullable=True, index=True)         # 辅助防刷：同一 IP 的游客总用量受限
    is_guest = Column(Boolean, nullable=False, default=False)
    quota_used = Column(Integer, nullable=False, default=0)    # 游客已成功的转换次数
    quota_total = Column(Integer, nullable=False, default=2)   # 游客总配额（一次性，不重置）
    free_quota = Column(Integer, nullable=False, default=0)    # 登录赠送的免费次数
    # 内部账号（老板/测试号）：对外看板统计时剔除，避免污染真实数据
    is_internal = Column(Boolean, nullable=False, default=False)


class Task(Base):
    __tablename__ = "tasks"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    title = Column(String(500), nullable=False, default="")
    status = Column(String(20), nullable=False, default="running")
    message = Column(Text, nullable=False, default="")
    result_file = Column(String(1000), nullable=False, default="")
    cost = Column(Float, nullable=False, default=0.0)
    created_at = Column(Float, nullable=False)
    updated_at = Column(Float, nullable=False)
    # 缓存去重键：同一 (平台 + 视频ID + 分P + 标签) 的已完成任务即缓存，可复用不重复计费。
    # bvid 的语义已泛化为「平台内的视频 ID」：B站存 BV 号，抖音存 aweme_id（19 位数字）。
    # 两者格式不会相撞（BV 开头 vs 纯数字），所以 uniq_task_running 索引不需要动。
    platform = Column(String(20), nullable=True, default="bilibili")
    bvid = Column(String(20), nullable=True, default="")
    page_key = Column(String(200), nullable=True, default="")
    prompt_hash = Column(String(64), nullable=True, default="")
    preset_name = Column(String(100), nullable=True, default="")  # 用户选的标签名（prompt_hash 看不出人话）
    # 成本明细 + 失败归类（监控看板用）
    input_tokens = Column(Integer, nullable=True, default=0)
    output_tokens = Column(Integer, nullable=True, default=0)
    asr_seconds = Column(Float, nullable=True, default=0.0)
    fail_reason = Column(String(50), nullable=True, default="")
    # 真实进度（0~1）：video_to_note.run 每个事件都带 pct，service._run_task 落库，
    # 前端进度条据此显示。旧库里可能是 NULL，读的时候按 0 处理。
    progress = Column(Float, nullable=False, default=0.0)


class Billing(Base):
    __tablename__ = "billing"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    amount = Column(Float, nullable=False)  # 正=充值，负=消费
    type = Column(String(20), nullable=False)  # recharge / consume
    task_id = Column(Integer, nullable=True)
    created_at = Column(Float, nullable=False)


class Order(Base):
    __tablename__ = "orders"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    amount = Column(Float, nullable=False)  # 充值金额（元）
    status = Column(String(20), nullable=False, default="pending")  # pending / paid / expired / failed
    provider = Column(String(20), nullable=False, default="")  # alipay / wechat / manual
    out_trade_no = Column(String(64), nullable=False, unique=True, index=True)  # 商户订单号
    transaction_id = Column(String(64), nullable=False, default="")  # 第三方流水号
    pay_url = Column(String(2000), nullable=False, default="")  # 收银台/二维码链接
    created_at = Column(Float, nullable=False)
    paid_at = Column(Float, nullable=True)
    expire_at = Column(Float, nullable=True)


class SmsCode(Base):
    __tablename__ = "sms_codes"

    id = Column(Integer, primary_key=True)
    phone = Column(String(20), nullable=False, index=True)
    code = Column(String(10), nullable=False)
    expires_at = Column(Float, nullable=False)
    used = Column(Boolean, nullable=False, default=False)
    # 发送/送达追踪：运营商通道偶尔延迟数分钟，靠这几个字段在后台量化「验证码多久到」
    created_at = Column(Float, nullable=True)  # 实际发出时刻（旧数据为 NULL）
    send_ok = Column(Boolean, nullable=False, default=True)  # 阿里云是否受理
    err_code = Column(String(80), nullable=True, default="")  # 阿里云返回码 / 异常摘要
    biz_id = Column(String(64), nullable=True, default="")  # 阿里云回执 ID
    delivered_at = Column(Float, nullable=True)  # 运营商回执时刻（≈ 手机收到短信）
    delivery_checked = Column(Boolean, nullable=False, default=False)  # 是否已查过回执


class Session(Base):
    __tablename__ = "sessions"

    id = Column(Integer, primary_key=True)
    token = Column(String(64), unique=True, nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    created_at = Column(Float, nullable=False)
    expires_at = Column(Float, nullable=False)


class Event(Base):
    __tablename__ = "events"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    type = Column(String(30), nullable=False, index=True)
    created_at = Column(Float, nullable=False)


class Feedback(Base):
    __tablename__ = "feedback"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    category = Column(String(20), nullable=False, default="问题反馈")
    content = Column(Text, nullable=False)
    created_at = Column(Float, nullable=False)


class Preset(Base):
    __tablename__ = "presets"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    name = Column(String(100), nullable=False)
    prompt = Column(Text, nullable=False)
    created_at = Column(Float, nullable=False)


class RechargeWhitelist(Base):
    __tablename__ = "recharge_whitelist"

    id = Column(Integer, primary_key=True)
    phone = Column(String(20), unique=True, nullable=False, index=True)
    created_at = Column(Float, nullable=False)


class RechargeBlacklist(Base):
    __tablename__ = "recharge_blacklist"

    id = Column(Integer, primary_key=True)
    phone = Column(String(20), unique=True, nullable=False, index=True)
    created_at = Column(Float, nullable=False)


def init_db():
    Base.metadata.create_all(engine)
    # 兼容旧库：create_all 不会给已存在的表加列，这里补缓存去重字段。
    # 只有 PostgreSQL 支持 ADD COLUMN IF NOT EXISTS；本地拿 SQLite 调试时
    # create_all 已经按最新模型建好表，不需要补列（原来硬跑会直接抛语法错误）。
    if engine.dialect.name != "postgresql":
        ensure_dedup_index()
        ensure_guest_unique_index()
        return
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE tasks ADD COLUMN IF NOT EXISTS platform VARCHAR(20) DEFAULT 'bilibili'"))
        conn.execute(text("ALTER TABLE tasks ADD COLUMN IF NOT EXISTS bvid VARCHAR(20) DEFAULT ''"))
        conn.execute(text("ALTER TABLE tasks ADD COLUMN IF NOT EXISTS page_key VARCHAR(200) DEFAULT ''"))
        conn.execute(text("ALTER TABLE tasks ADD COLUMN IF NOT EXISTS prompt_hash VARCHAR(64) DEFAULT ''"))
        conn.execute(text("ALTER TABLE tasks ADD COLUMN IF NOT EXISTS input_tokens INTEGER DEFAULT 0"))
        conn.execute(text("ALTER TABLE tasks ADD COLUMN IF NOT EXISTS output_tokens INTEGER DEFAULT 0"))
        conn.execute(text("ALTER TABLE tasks ADD COLUMN IF NOT EXISTS asr_seconds DOUBLE PRECISION DEFAULT 0"))
        conn.execute(text("ALTER TABLE tasks ADD COLUMN IF NOT EXISTS fail_reason VARCHAR(50) DEFAULT ''"))
        conn.execute(text("ALTER TABLE tasks ADD COLUMN IF NOT EXISTS preset_name VARCHAR(100) DEFAULT ''"))
        # 真实进度（0~1）。幂等：老库补列，已有列时是 no-op。
        conn.execute(text("ALTER TABLE tasks ADD COLUMN IF NOT EXISTS progress DOUBLE PRECISION DEFAULT 0"))
        conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS bili_cookie TEXT DEFAULT ''"))
        # 体验账户：phone 允许为空；游客标识/配额字段；索引用于按 guest_key 和 IP 查询
        conn.execute(text("ALTER TABLE users ALTER COLUMN phone DROP NOT NULL"))
        conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS guest_key VARCHAR(64)"))
        conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS ip VARCHAR(64)"))
        conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS is_guest BOOLEAN DEFAULT FALSE"))
        conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS quota_used INTEGER DEFAULT 0"))
        conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS quota_total INTEGER DEFAULT 2"))
        conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS free_quota INTEGER DEFAULT 0"))
        # 内部账号标记：旧库补列（DEFAULT FALSE，存量用户默认都算外部账号）
        conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS is_internal BOOLEAN DEFAULT FALSE"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_users_guest_key ON users (guest_key)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_users_ip ON users (ip)"))
        conn.execute(text("ALTER TABLE sms_codes ADD COLUMN IF NOT EXISTS created_at DOUBLE PRECISION"))
        conn.execute(text("ALTER TABLE sms_codes ADD COLUMN IF NOT EXISTS send_ok BOOLEAN DEFAULT TRUE"))
        conn.execute(text("ALTER TABLE sms_codes ADD COLUMN IF NOT EXISTS err_code VARCHAR(80) DEFAULT ''"))
        conn.execute(text("ALTER TABLE sms_codes ADD COLUMN IF NOT EXISTS biz_id VARCHAR(64) DEFAULT ''"))
        conn.execute(text("ALTER TABLE sms_codes ADD COLUMN IF NOT EXISTS delivered_at DOUBLE PRECISION"))
        conn.execute(text("ALTER TABLE sms_codes ADD COLUMN IF NOT EXISTS delivery_checked BOOLEAN DEFAULT FALSE"))

    ensure_dedup_index()
    ensure_guest_unique_index()


def ensure_dedup_index():
    """同一 (用户, bvid, 分P, 标签) 同时只允许一个进行中的任务。

    service.start_conversion 里已用 pg_advisory_xact_lock 串行化「查重 + 建任务」，
    这里是第二道保险：万一以后有代码绕过那把锁直接建任务，数据库这一层也会拦住，
    不至于重复扣费。库里已有重复数据时建索引会失败——不能让它拖垮启动。
    """
    try:
        with engine.begin() as conn:
            conn.execute(text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uniq_task_running "
                "ON tasks (user_id, bvid, page_key, prompt_hash) "
                "WHERE status = 'running'"))
        return True
    except Exception as e:
        print(f"[db] 建唯一索引 uniq_task_running 失败（不影响启动）：{e}", flush=True)
        return False


def ensure_guest_unique_index():
    """同一个 guest_key 只允许一行游客账户（部分唯一索引）。

    service.get_or_create_guest 已用 advisory lock 串行化「查 + 建」，这里是第二道保险：
    万一有代码绕过那把锁直接插游客行，数据库这一层也会拦住，不至于再出现免费额度翻倍。
    存量库里已经有重复（生产 46 个 key 重复、共 96 行）时建索引会失败——绝不能因此让
    应用启动失败，只打警告；跑完 scripts/dev/repair_guest_duplicates.py --apply 后
    重启（或脚本里再建一次）就会成功。
    """
    try:
        with engine.begin() as conn:
            conn.execute(text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_users_guest_key "
                "ON users (guest_key) "
                "WHERE is_guest AND guest_key IS NOT NULL"))
        return True
    except Exception as e:
        print(f"[db] 建唯一索引 uq_users_guest_key 失败（不影响启动，先跑清理脚本）：{e}", flush=True)
        return False


def get_session():
    return SessionLocal()
