#!/usr/bin/env python3
"""按字幕时间戳定位「讲图表」的时刻，精确截帧 —— 而不是盲截。

## 为什么这么做

盲截（每 N 秒一帧）实测浪费严重：10-26 那期 13 帧里有 1 帧是 UP 主主页截图，
另外大部分帧在讲同期声、没有图表。而**图表只在他说「这个位置」「看这个图」
「画一下」的那几秒出现**。

所以流程反过来：

```
字幕（带时间戳） → 关键词命中 → 合并相邻句 → 得到时间点 → ffmpeg 精确截帧
```

## 三个关键设计

**1. 关键词分「强信号」和「弱信号」**
   强信号（「看这个图」「画一下」「这条线」）几乎必定在图前；
   弱信号（「这个位置」「注意」「支撑」）可能只是口头强调。
   默认只用强信号，`--loose` 才带上弱信号。

**2. 合并相邻命中**
   一句话常被切成 2~3 条字幕（「跌破3741这个位置呢」/「把3600以上的仓位卖掉」）。
   只按单条匹配会截到半句话。这里把间隔 <3 秒的命中合并成一个片段。

**3. 每个片段只截 1 帧（取片段中点）**
   他讲一个图通常停 5~30 秒，画面不变。截中点最稳，不会截到转场动画。

## 用法

```bash
# 1) 先下字幕（yt-dlp 会自动带时间戳）
yt-dlp --write-subs --sub-langs "ai-zh,zh-CN" --skip-download -o "%(id)s" <url>

# 2) 定位并截帧
python extract_charts.py --srt xxx.srt --video xxx.mp4 --out /tmp/charts

# 3) 只看命中的时间点，不截帧
python extract_charts.py --srt xxx.srt --dry-run
```
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

#: 强信号 —— 几乎必定伴随着图表切换。
STRONG = (
    "看这个图", "看这个位置", "看这条线", "画一下", "画一条", "画一个",
    "这个图表", "这张图", "看图", "图上", "这条线", "这两条线",
    "标注", "标一下", "拉一下", "放大",
)

#: 弱信号 —— 可能只是口头强调，容易误命中。
WEAK = (
    "这个位置", "这个点位", "这个区间", "注意", "关注",
    "支撑", "压力", "止损", "减仓", "加仓", "清仓", "跌破", "突破",
)

#: 间隔小于这个秒数的命中合并成一段（同一句话被切成多条字幕）。
MERGE_GAP = 3.0


def parse_srt(path: str) -> list[tuple[float, float, str]]:
    """SRT → [(start_s, end_s, text)]。**容错**：时间行解析不了就跳过该条，不整体失败。"""
    raw = Path(path).read_text(encoding="utf-8", errors="ignore")
    out = []
    # 块之间用空行分隔；用正则直接抓「时间行 + 下一行文本」最稳
    for m in re.finditer(
        r"(\d{2}):(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*"
        r"(\d{2}):(\d{2}):(\d{2})[,.](\d{3})\s*\n(.*?)(?=\n\s*\n|\Z)",
        raw, re.S,
    ):
        g = m.groups()
        start = int(g[0]) * 3600 + int(g[1]) * 60 + int(g[2]) + int(g[3]) / 1000
        end = int(g[4]) * 3600 + int(g[5]) * 60 + int(g[6]) + int(g[7]) / 1000
        text = " ".join(line.strip() for line in g[8].strip().splitlines() if line.strip())
        if text:
            out.append((start, end, text))
    return out


def find_moments(entries, keywords, merge_gap: float = MERGE_GAP):
    """命中关键词的句子 → 合并相邻 → [(start, end, 合并后的文本)]。"""
    hits = [(s, e, t) for s, e, t in entries if any(k in t for k in keywords)]
    if not hits:
        return []
    merged = [list(hits[0])]
    for s, e, t in hits[1:]:
        if s - merged[-1][1] <= merge_gap:
            merged[-1][1] = e
            merged[-1][2] += " " + t
        else:
            merged.append([s, e, t])
    return [tuple(x) for x in merged]


def limit_moments(moments, max_count: int = 8, min_gap: float = 60.0):
    """弱信号兜底时限制数量与密度。

    强信号为 0 但视频里其实有图表时（展示型讲解：UP 主直接放图说
    「关注这个支撑」，不喊「看这个图」），退到弱信号。

    用**均匀采样**而不是从前往后贪心：贪心只覆盖前半段，实测会漏掉
    13:31 那张标注最完整的黄金 K 线图（排在后面）。均匀采样首尾都保留。
    数量不多时仍然按 min_gap 过滤太密的命中。
    """
    if len(moments) <= max_count:
        picked = []
        for m in moments:
            if picked and m[0] - picked[-1][0] < min_gap:
                continue
            picked.append(m)
        return picked

    step = (len(moments) - 1) / (max_count - 1)
    picked, seen = [], set()
    for i in range(max_count):
        idx = round(i * step)
        if idx in seen:
            continue
        seen.add(idx)
        picked.append(moments[idx])
    return picked


def fmt(sec: float) -> str:
    return f"{int(sec)//60:02d}:{int(sec)%60:02d}"


def grab(video: str, moments, outdir: str, pad: float = 1.0):
    """每个片段截 1 帧（取中点）。"""
    os.makedirs(outdir, exist_ok=True)
    made = []
    for i, (s, e, _t) in enumerate(moments, 1):
        t = (s + e) / 2 + pad
        out = os.path.join(outdir, f"{i:02d}_{fmt(t).replace(':','')}s.jpg")
        subprocess.run(["ffmpeg", "-ss", str(t), "-i", video, "-frames:v", "1",
                        "-q:v", "2", "-y", out], capture_output=True)
        if os.path.exists(out):
            made.append(out)
    return made


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--srt", required=True)
    ap.add_argument("--video", default="", help="不给就只列时间点（dry-run）")
    ap.add_argument("--out", default="/tmp/charts")
    ap.add_argument("--loose", action="store_true", help="额外带上弱信号关键词")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    entries = parse_srt(a.srt)
    if not entries:
        print("❌ 字幕解析为空 —— 检查 SRT 格式", file=sys.stderr)
        return 1
    kws = STRONG + (WEAK if a.loose else ())
    moments = find_moments(entries, kws)
    print(f"字幕 {len(entries)} 条，命中 {len(moments)} 个片段"
          f"（{'强+弱' if a.loose else '仅强信号'}）\n")

    for i, (s, e, t) in enumerate(moments, 1):
        print(f"[{i:02d}] {fmt(s)}–{fmt(e)}  {t[:76]}")

    if a.dry_run or not a.video:
        return 0
    made = grab(a.video, moments, a.out)
    print(f"\n✅ 截出 {len(made)} 帧 → {a.out}")
    for p in made:
        print("   ", p)
    return 0


if __name__ == "__main__":
    sys.exit(main())
