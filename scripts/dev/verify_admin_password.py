#!/usr/bin/env python3
"""ADHOC-20261130-02-E1：验证 ADMIN_PASSWORD 下限 8 位 + 显式禁止默认密码。

用法（在仓库根目录执行，任意 python 解释器均可，建议 .venv/bin/python）：

    .venv/bin/python scripts/dev/verify_admin_password.py

每个用例都起一个**独立子进程**执行 `python -c "import main"`，环境变量里：
  - 去掉 ADMIN_PASSWORD / VIEWER_PASSWORD / DATABASE_URL，只注入用例自己的值；
  - DATABASE_URL 指向一次性 sqlite 临时库，避免连生产库；
  - key 全部用 dummy，绝不读取/打印任何真实密钥或管理员密码。

判定：
  - 拒绝用例：退出码非 0、stderr 含 RuntimeError 与对应中文提示、
    sqlite 文件**没有**被创建（证明校验发生在任何 DB/网络初始化之前）；
  - 通过用例：退出码 0、stdout 有 IMPORT_OK、sqlite 文件已创建（证明校验通过后
    DB 初始化确实继续执行了）。
"""
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

PROBE = r"""
import sys
import main  # 触发模块顶层 _load_admin_password()；通过后才会走到 DB 初始化
print(f"IMPORT_OK password_len={len(main.ADMIN_PASSWORD)}")
"""

CASES = [
    ("1. 未设置 ADMIN_PASSWORD", None, "reject", "未配置或为空"),
    ('1b. ADMIN_PASSWORD=""（空字符串）', "", "reject", "未配置或为空"),
    ('1c. ADMIN_PASSWORD="   "（纯空格）', "   ", "reject", "未配置或为空"),
    ('2a. ADMIN_PASSWORD="1234567"（7 位，低于下限）', "1234567", "reject", "至少 8 位"),
    ('3a. ADMIN_PASSWORD="admin123"（8 位，历史默认值）', "admin123", "reject", "不能使用默认密码"),
    ('3b. ADMIN_PASSWORD="Admin123"（默认值大小写变体）', "Admin123", "reject", "不能使用默认密码"),
    ('3c. ADMIN_PASSWORD="ADMIN123"（默认值全大写变体）', "ADMIN123", "reject", "不能使用默认密码"),
    ('4. ADMIN_PASSWORD="abcd1234"（8 位边界）', "abcd1234", "accept", None),
    ('5. ADMIN_PASSWORD="StrongPass-2026!"（16 位强密码）', "StrongPass-2026!", "accept", None),
]


def _child_env(tmpdir: Path, password):
    env = os.environ.copy()
    for name in ("ADMIN_PASSWORD", "VIEWER_PASSWORD", "DATABASE_URL"):
        env.pop(name, None)
    for name, value in {
        "DATABASE_URL": f"sqlite:///{tmpdir / 'verify.db'}",
        "OPENAI_API_KEY": "dummy-openai-key",
        "DEEPSEEK_API_KEY": "dummy-deepseek-key",
        "DASHSCOPE_API_KEY": "dummy-dashscope-key",
        "DATA_DIR": str(tmpdir / "data"),
        "RECHARGE_WHITELIST": "",
        "COOKIE_ALERT_PHONE": "",
    }.items():
        env[name] = value
    if password is not None:
        env["ADMIN_PASSWORD"] = password
    return env


def _stderr_tail(text: str, limit: int = 6) -> str:
    lines = [line for line in text.splitlines() if line.strip()]
    return "\n".join(lines[-limit:])


def main() -> int:
    failures = 0
    for name, password, expect, keyword in CASES:
        tmpdir = Path(tempfile.mkdtemp(prefix="vn-adminpw-"))
        db_path = tmpdir / "verify.db"
        try:
            try:
                proc = subprocess.run(
                    [sys.executable, "-c", PROBE],
                    cwd=str(ROOT),
                    env=_child_env(tmpdir, password),
                    capture_output=True,
                    text=True,
                    timeout=120,
                )
            except subprocess.TimeoutExpired:
                print(f"[FAIL] {name}\n  timeout>120s（子进程 import main 未退出）")
                failures += 1
                continue

            db_created = db_path.exists()
            if expect == "reject":
                ok = (
                    proc.returncode != 0
                    and "RuntimeError" in proc.stderr
                    and keyword in proc.stderr
                    and "IMPORT_OK" not in proc.stdout
                    and not db_created
                )
                print(f"{'[PASS]' if ok else '[FAIL]'} {name}")
                print(f"  expect=reject  exit_code={proc.returncode}  db_created={'yes' if db_created else 'no'}")
                print("  stderr（末尾）:")
                for line in _stderr_tail(proc.stderr).splitlines():
                    print(f"    {line}")
            else:
                ok = (
                    proc.returncode == 0
                    and "IMPORT_OK" in proc.stdout
                    and db_created
                )
                print(f"{'[PASS]' if ok else '[FAIL]'} {name}")
                print(f"  expect=accept  exit_code={proc.returncode}  db_created={'yes' if db_created else 'no'}")
                print(f"  stdout: {proc.stdout.strip()}")
                if proc.stderr.strip():
                    print("  stderr（末尾）:")
                    for line in _stderr_tail(proc.stderr).splitlines():
                        print(f"    {line}")
            if not ok:
                failures += 1
            print()
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    total = len(CASES)
    passed = total - failures
    print(f"结果：{passed}/{total} 通过" + ("" if failures == 0 else f"，{failures} 个失败"))
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
