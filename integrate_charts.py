#!/usr/bin/env python3
"""把关键帧图片 + 图上点位并入笔记。

## 做什么

```
笔记.md           ← 已经有 ASR 摘要
charts/*.jpg      ← extract_charts 截的帧
analysis          ← analyze_charts 识别出的点位
      ↓
笔记.md（追加「附：视频关键图表」）
图表/<笔记名>/*.jpg  ← 图片拷到笔记旁边
```

## 三个设计决定

**1. 图片拷到笔记旁边，不用绝对路径。**
   笔记目录要能整体搬走（发给别人、同步到云盘），绝对路径一搬就全裂。

**2. 路径里的空格转成 `%20`。**
   笔记文件名常带空格和中文，不转义的话部分 Markdown 渲染器会在空格处截断图片 URL。

**3. 重复运行是幂等的。**
   先按 `## 附：视频关键图表` 截断再追加 —— 否则每跑一次就多一份附录。

## 用法（CLI 保留给手动排查）

```bash
python integrate_charts.py --note "xxx.md" --charts /tmp/charts
```
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

APPENDIX = "## 附：视频关键图表"


def append_charts(note_path, charts, analysis) -> Path:
    """把图表并入笔记，返回图片目标目录。

    Args:
        note_path: 笔记 .md 路径
        charts: jpg 路径列表，或包含 jpg 的目录
        analysis: analyze() 结果列表（每项是 dict，可为空）

    Raises:
        FileNotFoundError: 笔记不存在，或没有任何 jpg
    """
    note = Path(note_path).expanduser().resolve()
    if not note.exists():
        raise FileNotFoundError(f"笔记不存在：{note}")

    if isinstance(charts, (str, Path)):
        chart_dir = Path(charts).expanduser().resolve()
        jpgs = sorted(chart_dir.glob("*.jpg"))
    else:
        jpgs = [Path(p) for p in charts]
    if not jpgs:
        raise FileNotFoundError("没有可并入的 jpg")

    # ① 图片拷到笔记旁边的 图表/<笔记名>/
    dest = note.parent / "图表" / note.stem
    dest.mkdir(parents=True, exist_ok=True)
    for f in jpgs:
        shutil.copy2(f, dest / f.name)

    # ② 索引识别结果
    ana = {}
    for r in analysis or []:
        if isinstance(r, dict) and r.get("file"):
            ana[r["file"]] = r

    # ③ 生成附录
    lines = ["", "---", "", APPENDIX, "",
             "> 图片由「字幕时间戳定位 → 精确截帧」得到；点位由视觉模型从图上提取，",
             "> **未经人工复核**，引用前请对照原图。", ""]
    for f in sorted(dest.glob("*.jpg")):
        # 相对路径 + 空格转义（见文件头设计决定 2）
        rel = f.relative_to(note.parent).as_posix().replace(" ", "%20")
        r = ana.get(f.name, {})
        title = (r.get("title") or "").strip() or f.stem
        cur = (r.get("current") or "").strip()
        levels = r.get("levels") or []
        hand = r.get("handwritten") or []
        desc = (r.get("note") or "").strip()

        lines.append(f"### {title}" + (f"　现价 {cur}" if cur else ""))
        if desc:
            lines.append(desc)
        if levels:
            lines.append(f"- **图上标注**：{'、'.join(str(x) for x in levels[:15])}")
        if hand:
            lines.append(f"- **手写/手绘**：{'；'.join(str(x) for x in hand[:5])}")
        lines += ["", f"![{title}]({rel})", ""]

    # ④ 幂等：先截掉旧附录
    text = note.read_text(encoding="utf-8")
    if APPENDIX in text:
        text = text.split(APPENDIX)[0].rstrip() + "\n"
    note.write_text(text.rstrip() + "\n" + "\n".join(lines), encoding="utf-8")
    return dest


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--note", required=True, help="笔记 md 路径")
    ap.add_argument("--charts", required=True, help="截帧目录（含 jpg）")
    ap.add_argument("--analysis", default="", help="analyze_charts 产出的 json（默认取 <charts>/analysis.json）")
    a = ap.parse_args()

    charts = Path(a.charts).expanduser().resolve()
    ana_path = Path(a.analysis) if a.analysis else charts / "analysis.json"
    analysis = []
    if ana_path.exists():
        try:
            analysis = json.loads(ana_path.read_text(encoding="utf-8"))
        except Exception as e:  # noqa: BLE001
            print(f"⚠️  analysis 读取失败（{e}），附录将不含点位", file=sys.stderr)

    try:
        dest = append_charts(a.note, charts, analysis)
    except FileNotFoundError as e:
        print(f"❌ {e}", file=sys.stderr)
        return 1
    print(f"✅ 已并入 → {dest}")
    print(f"   笔记：{Path(a.note).resolve()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
