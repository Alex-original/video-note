#!/usr/bin/env python3
"""把视频关键帧交给视觉模型，提取**图上标注的精确点位**。

## 为什么需要它

UP 主在视频里画的线、写的字，**文字稿里读不到**：
- 他说「48—50 是强支撑」，**图上精确标的是 48.583**
- 他说「清仓」，**图上能看到他在哪个位置写的「清」**
- 他说「这个位置」，**图上标的是 3741.87**

`extract_charts.py` 负责按字幕时间戳截出这些帧，本脚本负责**把图读懂**。

## 输出形态

每帧一个 dict：
```json
{
  "file": "01_1116s.jpg",
  "title": "沪铜主连",
  "current": "2.311 附近",
  "levels": ["2.311", "2.050", ...],
  "handwritten": ["2.311"],
  "indicators": {"RSI": "51.24", "MA20": "..."},
  "note": "一句话说明这张图在讲什么"
}
```

**"levels" 只收录图上真实存在的标注数字** —— 模型被要求「不确定就留空」，
宁可少给也不编。这一点由 prompt 里明确禁止推测来保证。

## 用法

```bash
python analyze_charts.py --dir /tmp/charts --out /tmp/charts/analysis.json
```
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

#: 默认用 **DeepSeek**，不是百炼。原因见下面 _analyze_deepseek 的注释。
#: 两个都能跑，``--provider qwen`` 可切回百炼做交叉验证。
# video-note 用的是 OPENAI_API_KEY + DeepSeek 兼容端点（见 video_to_note.py），
# 这里不重复定义一套配置：优先读专用的 CHART_* 变量，没有就回落到项目的 key。
DEEPSEEK_URL = os.getenv("CHART_DEEPSEEK_URL", "https://api.deepseek.com/chat/completions")
DEEPSEEK_MODEL = os.getenv("CHART_DEEPSEEK_MODEL", os.getenv("DEEPSEEK_MODEL", "deepseek-v4-flash"))


def _deepseek_key() -> str:
    """取 DeepSeek key：专用变量优先，否则回落到项目的 OPENAI_API_KEY。"""
    return os.getenv("DEEPSEEK_API_KEY") or os.getenv("OPENAI_API_KEY", "")

#: ★ **必须 ≥16000**。deepseek-flash 是 thinking 模型，看图时 reasoning_content
#: 会先吃掉一大截额度；给 2000 时实测 `finish_reason=length`、`content` 为空字符串，
#: 看起来像"模型不支持图片"，其实是预算不够写完答案。
#: 8000 仍然不够 —— 黄金周线那种标注密集的图，实测 reasoning 能吃到 8000 整。
DEEPSEEK_MAX_TOKENS = 16000

VL_URL = "https://dashscope.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation"
MODEL = os.getenv("DASHSCOPE_VL_MODEL", "qwen3-vl-plus")

PROMPT = """这是一张金融行情的 K 线截图（来自 B 站 UP 主的视频）。请**只看图**，提取：

1. **title**：图表标的是什么（如"上证指数""沪铜主连""白银"）。看左上角或标题栏。
2. **current**：图上显示的当前价格/点位（通常在最上方或右侧高亮）。
3. **levels**：**UP 主人工画出来的**关键价位。判断标准：
   - ✅ 要：有**横线/虚线**标注的数字、**箭头指向**的数字、**不同颜色**的数字、
     旁边**带文字说明**的数字（如"支撑""压力""止损"）、**历史高低点**的极值。
   - ❌ 不要：**坐标轴刻度**（右侧/左侧均匀排列的一串数字，如 1550/1600/1650…）、
     百分比涨跌轴、日期轴、成交量轴。
   - ❌ 不要：技术指标栏里的数值。
   **只收录真实印在图上的数字，不要推算、不要补全、不要四舍五入。**
4. **handwritten**：手写/手绘的标注（文字、圈、箭头、趋势线）。
   只记录**你能清楚认出的文字**；认不清就留空，**不要编**。
5. **indicators**：图上可见的技术指标（RSI、MA均线），原样照抄。
6. **note**：一句话说明这张图在讲什么（10~30 字）。

**硬规则（优先级最高）**：
- **坐标轴刻度和人工标注必须分开** —— 均匀排列的是刻度，单独画线的是标注。
- 看不到、看不清的字段一律留空，**绝不猜测**。
- 数字原样照抄（包括小数点位数）。
- 只输出 JSON，不要任何解释文字。

输出格式：
{"title":"","current":"","levels":[],"handwritten":[],"indicators":{},"note":""}
"""


def _mime(raw: bytes) -> str:
    if raw[:2] == b"\xff\xd8":
        return "image/jpeg"
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    return "image/jpeg"


def _analyze_deepseek(path: str, retries: int = 2) -> dict:
    """DeepSeek 视觉识别（OpenAI 兼容格式）。

    **为什么默认走 DeepSeek**：本项目的文本链路已经在用它，多接一个视觉能力
    不需要额外的 key / 依赖 / 计费主体。实测识别质量与 qwen3-vl 相当，
    且在「数字符号」上更准（qwen 把 2.311 读成 -2.311，DeepSeek 读对）。

    ★ **max_tokens 必须 ≥8000**：这是 thinking 模型，看图时 reasoning 先消耗额度。
    给 2000 时 finish_reason=length、content 为空 —— 看起来像"不支持图片"，其实是预算不够。
    """
    key = _deepseek_key()
    if not key:
        return {"file": Path(path).name, "error": "未配置 DEEPSEEK_API_KEY / OPENAI_API_KEY"}
    raw = Path(path).read_bytes()
    b64 = base64.b64encode(raw).decode()
    body = {
        "model": DEEPSEEK_MODEL,
        "max_tokens": DEEPSEEK_MAX_TOKENS,
        "messages": [{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": f"data:{_mime(raw)};base64,{b64}"}},
            {"type": "text", "text": PROMPT},
        ]}],
    }
    last_err = ""
    payload = None
    for attempt in range(retries + 1):
        req = urllib.request.Request(
            DEEPSEEK_URL, data=json.dumps(body).encode("utf-8"),
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=300) as r:
                payload = json.loads(r.read().decode("utf-8"))
            break
        except urllib.error.HTTPError as e:
            last_err = f"HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:160]}"
            if e.code < 500:
                return {"file": Path(path).name, "error": last_err}
        except Exception as e:  # noqa: BLE001
            last_err = f"{type(e).__name__}: {e}"
        if attempt < retries:
            import time as _t
            _t.sleep(1.5 * (attempt + 1))
    if payload is None:
        return {"file": Path(path).name, "error": last_err}

    ch = (payload.get("choices") or [{}])[0]
    content = ((ch.get("message") or {}).get("content") or "").strip()
    if not content:
        # **这条错误信息是故意写详细的**：空 content 最容易被误判成"模型不支持图片"，
        # 实际多半是 max_tokens 不够、答案被 reasoning 挤掉了。
        usage = payload.get("usage") or {}
        rt = (usage.get("completion_tokens_details") or {}).get("reasoning_tokens")
        return {"file": Path(path).name,
                "error": f"content 为空（finish={ch.get('finish_reason')}，reasoning={rt} tokens）"
                         f" —— 多半是 max_tokens 不够"}
    a, b = content.find("{"), content.rfind("}")
    if a < 0 or b <= a:
        return {"file": Path(path).name, "error": f"未返回 JSON：{content[:150]}"}
    try:
        d = json.loads(content[a:b + 1])
    except json.JSONDecodeError as ex:
        return {"file": Path(path).name, "error": f"JSON 解析失败：{ex}"}
    d["file"] = Path(path).name
    return d


def _analyze_qwen(path: str, retries: int = 2) -> dict:
    """百炼 qwen3-vl（保留作交叉验证；原生 multimodal 协议，不是 OpenAI 兼容）。"""
    key = os.getenv("DASHSCOPE_API_KEY", "")
    if not key:
        return {"file": Path(path).name, "error": "未配置 DASHSCOPE_API_KEY"}
    raw = Path(path).read_bytes()
    b64 = base64.b64encode(raw).decode()
    body = {
        "model": MODEL,
        "input": {"messages": [{"role": "user", "content": [
            {"image": f"data:{_mime(raw)};base64,{b64}"},
            {"text": PROMPT},
        ]}]},
        "parameters": {"result_format": "message"},
    }
    last_err = ""
    for attempt in range(retries + 1):
        req = urllib.request.Request(
            VL_URL, data=json.dumps(body).encode("utf-8"),
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=180) as r:
                payload = json.loads(r.read().decode("utf-8"))
            break
        except urllib.error.HTTPError as e:
            last_err = f"HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:160]}"
            if e.code < 500:
                return {"file": Path(path).name, "error": last_err}
        except Exception as e:  # noqa: BLE001
            last_err = f"{type(e).__name__}: {e}"
        if attempt < retries:
            import time as _t
            _t.sleep(1.5 * (attempt + 1))
    else:
        return {"file": Path(path).name, "error": last_err}
    if payload.get("success") is False:
        return {"file": Path(path).name,
                "error": f"百炼返回失败：{payload.get('message') or payload.get('code')}"}
    choices = (payload.get("output") or {}).get("choices") or []
    content = ((choices[0] or {}).get("message") or {}).get("content") or ""
    if isinstance(content, list):
        content = "".join(c.get("text", "") for c in content if isinstance(c, dict))
    a, b = content.find("{"), content.rfind("}")
    if a < 0 or b <= a:
        return {"file": Path(path).name, "error": f"未返回 JSON：{content[:150]}"}
    try:
        d = json.loads(content[a:b + 1])
    except json.JSONDecodeError as ex:
        return {"file": Path(path).name, "error": f"JSON 解析失败：{ex}"}
    d["file"] = Path(path).name
    return d


#: 交叉验证时，两个模型报出的数值差多少算「不一致」。
#: 用**相对误差**而不是绝对值 —— 6.5 的 0.5% 是 0.03，4000 的 0.5% 是 20，
#: 用绝对容差会把小数值全判成一致。
CROSS_TOL = 0.01


def _clean_levels(levels):
    """丢掉明显不是「价位」的条目。

    **为什么要清洗**：实测 qwen 会把右侧的**百分比刻度**（316.75%、311.14%…）
    当成标注点位报上来 —— 那是收益率轴，不是价格。DeepSeek 偶尔也会混入
    日期、成交量。这些污染会让交叉验证的召回虚高，还会把真正的支撑位淹掉。
    """
    out = []
    for x in levels or []:
        t = str(x).strip()
        if not t:
            continue
        if "%" in t:                 # 百分比轴
            continue
        if _num(t) is None:          # 不是数字（"2026/01" 这类日期）
            continue
        out.append(t)
    return out


def _num(x):
    """从 '6.5355' / '约1.900' / '93.109%' 里抠出数字。抠不出返回 None。"""
    import re as _re
    m = _re.search(r"-?\d+(?:\.\d+)?", str(x).replace(",", ""))
    return float(m.group()) if m else None


def _same(a, b, tol: float = CROSS_TOL) -> bool:
    x, y = _num(a), _num(b)
    if x is None or y is None:
        return False
    base = max(abs(x), abs(y), 1e-9)
    return abs(x - y) / base <= tol


def _crosscheck(levels_a, levels_b):
    """取两边**都能对上**的点位；单边独有的一律进 diff，不进 verified。

    **为什么只保留交集**：两个模型读同一张图，各自的错法不同（qwen 会多符号、
    DeepSeek 会漏横线）。只有两路**独立**读出同一个数，才说明那不是幻觉。
    代价是召回下降 —— 所以我们同时保留 diff 供人工复核，不是直接丢掉。
    """
    levels_a, levels_b = _clean_levels(levels_a), _clean_levels(levels_b)
    verified, used_b = [], set()
    for a in levels_a:
        for j, b in enumerate(levels_b):
            if j in used_b:
                continue
            if _same(a, b):
                verified.append(str(a))
                used_b.add(j)
                break
    only_a = [str(x) for x in levels_a if not any(_same(x, y) for y in levels_b)]
    only_b = [str(y) for y in levels_b if not any(_same(y, x) for x in levels_a)]
    return verified, only_a, only_b


def analyze_crosscheck(path: str, retries: int = 2) -> dict:
    """两个模型各读一遍 → 只保留一致的点位。

    返回的 dict 里：
      - ``levels``          两边都认的（**可以直接引用**）
      - ``levels_only_ds``  只有 DeepSeek 读到的（待人工复核）
      - ``levels_only_qwen``只有 qwen 读到的（待人工复核）
      - ``providers``       两边各自的原始结果，便于对照
    """
    ds = _analyze_deepseek(path, retries)
    qw = _analyze_qwen(path, retries)

    if ds.get("error") and qw.get("error"):
        return {"file": Path(path).name, "error": f"两个模型都失败：{ds['error']} | {qw['error']}"}

    # 一方失败时**不要**把它当成"一致" —— 那等于用单模型冒充交叉验证。
    if ds.get("error") or qw.get("error"):
        ok, bad = (qw, ds) if ds.get("error") else (ds, qw)
        return {**ok, "file": Path(path).name,
                "crosscheck": "failed",
                "error_note": f"另一模型失败，本结果**未经交叉验证**：{bad['error'][:80]}",
                "levels_only_ds": [], "levels_only_qwen": []}

    lv, only_ds, only_qw = _crosscheck(ds.get("levels"), qw.get("levels"))
    base = ds if len(ds.get("levels") or []) >= len(qw.get("levels") or []) else qw
    return {
        "file": Path(path).name,
        "title": base.get("title") or "",
        "current": base.get("current") or "",
        "levels": lv,                      # ★ 两模型一致
        "levels_only_ds": only_ds,
        "levels_only_qwen": only_qw,
        "handwritten": base.get("handwritten") or [],
        "indicators": base.get("indicators") or {},
        "note": base.get("note") or "",
        "crosscheck": "ok",
        "providers": {"deepseek": ds, "qwen": qw},
    }


PROVIDER = os.getenv("CHART_VL_PROVIDER", "deepseek").lower()


#: 识别模式：single（单模型，快）/ crosscheck（双模型取交集，慢一倍但更可信）
MODE = os.getenv("CHART_VL_MODE", "crosscheck").lower()


def analyze(path: str, retries: int = 2) -> dict:
    """单帧 → 结构化结果。失败返回带 error 的 dict，**不抛**（一张失败不该中断整批）。"""
    if MODE == "crosscheck":
        return analyze_crosscheck(path, retries)
    if PROVIDER == "qwen":
        return _analyze_qwen(path, retries)
    return _analyze_deepseek(path, retries)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True, help="截帧目录")
    ap.add_argument("--out", default="", help="结果 JSON 路径（默认 <dir>/analysis.json）")
    ap.add_argument("--mode", choices=("single", "crosscheck"), default="",
                    help="single=单模型；crosscheck=双模型取交集（默认）")
    ap.add_argument("--provider", choices=("deepseek", "qwen"), default="",
                    help="single 模式下用哪个模型")
    a = ap.parse_args()

    global MODE, PROVIDER
    if a.mode:
        MODE = a.mode
    if a.provider:
        PROVIDER = a.provider

    files = sorted(Path(a.dir).glob("*.jpg"))
    if not files:
        print(f"❌ {a.dir} 下没有 jpg", file=sys.stderr)
        return 1

    results = []
    for i, f in enumerate(files, 1):
        print(f"[{i}/{len(files)}] {f.name} …", end=" ", flush=True)
        r = analyze(str(f))
        results.append(r)
        print("❌ " + r["error"] if r.get("error") else f"✅ {r.get('title','')}")

    out = a.out or str(Path(a.dir) / "analysis.json")
    Path(out).write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n✅ {len(results)} 帧 → {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
