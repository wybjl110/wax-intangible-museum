# -*- coding: utf-8 -*-
"""
纹样图片 → 图像向量（以图搜图的语料构建）
============================================================
★ 前置条件
    纹样图片文件已经就位。当前项目里的实拍图在：
        frontend/public/pages/pattern-img/<民族拼音>/<id>.jpg   （46 张，按 id 命名）
        frontend/public/database/batik-pattern/assets/<民族拼音>/*.jpg（75 个，按拼音命名）

    ★ 素材尚未采集完成时，本脚本会如实报告覆盖率，不假装成功。

用法
------------------------------------------------------------
    python db/build_image_vectors.py                 # 扫描全部可用图片
    python db/build_image_vectors.py --rebuild       # 先清空图像向量再重建
    python db/build_image_vectors.py --scan          # 只看能匹配到哪些纹样，不写库
    python db/build_image_vectors.py --dir <path>    # 指定额外的图片目录

★ 为什么图像向量与文本向量分开存
    chinese-clip 的图像塔与文本塔输出**不在同一个语义空间**：
    文本向量只能和文本向量比，图像向量只能和图像向量比。
    混在一个索引里检索会得到完全错误的结果。
    所以用不同的 model 标识（ViT-B-16 vs ViT-B-16-image）分开存、分开检。
"""
import os
import sys
import re
import json
import argparse

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import db.store as store   # noqa: E402
import db.embed as embed   # noqa: E402
import db.search as search  # noqa: E402

PATTERN_IMG = os.path.join(BASE_DIR, "frontend", "public", "pages", "pattern-img")
BATIK_ASSETS = os.path.join(BASE_DIR, "frontend", "public", "database",
                             "batik-pattern", "assets")
IMAGE_EXT = (".jpg", ".jpeg", ".png", ".webp", ".bmp")

# 民族名 → 目录拼音（与前端 ETHNIC_DIR 保持一致）
ETHNIC_DIR = {
    "布依族": "buyizu", "侗族": "dongzu", "傣族": "daizu", "土家族": "tujia",
    "仡佬族": "gelao", "汉族": "hanzu", "苗族": "miaozu", "蒙古族": "mengguzu",
    "赫哲族": "hezhezu", "壮族": "zhuangzu", "瑶族": "yaozu", "羌族": "qiangzu",
    "藏族": "zangzu", "维吾尔族": "weierzu", "哈萨克族": "hasakezu",
    "裕固族": "yuguzu", "鄂伦春族": "elunchunzu", "黎族": "lizu", "畲族": "shezu",
    "水族": "shuizu", "高山族": "gaoshanzu", "门巴族": "menbazu",
    "珞巴族": "luobazu", "独龙族": "dulongzu", "景颇族": "jingpozu",
    "普米族": "pumizu", "阿昌族": "achangzu", "怒族": "nuzu",
    "德昂族": "deangzu", "基诺族": "jinozu", "仫佬族": "mulazu", "土族": "tuzu",
}


def scan_pattern_img():
    """
    扫 pattern-img/：文件按 <id>.jpg 命名，能直接对上 pattern.id。

    ★ 这是最可靠的匹配方式 —— 文件名就是纹样 id，不需要猜。
    返回 {pattern_id: 绝对路径}
    """
    out = {}
    if not os.path.isdir(PATTERN_IMG):
        return out
    for sub in os.listdir(PATTERN_IMG):
        d = os.path.join(PATTERN_IMG, sub)
        if not os.path.isdir(d):
            continue
        for fn in os.listdir(d):
            if not fn.lower().endswith(IMAGE_EXT):
                continue
            stem = os.path.splitext(fn)[0]
            if not stem.isdigit():
                continue
            out[int(stem)] = os.path.join(d, fn)
    return out


def scan_batik_assets():
    """
    扫 batik-pattern/assets/：文件按拼音命名（如 diehu-hualing.jpg），
    需要靠「纹样名 → 拼音」反查。

    ★ 用 pypinyin 做转换；没装就跳过这一批（pattern-img 那批不受影响）。
      pypinyin 没装：pip install pypinyin
    返回 {pattern_id: 绝对路径}
    """
    out = {}
    if not os.path.isdir(BATIK_ASSETS):
        return out
    try:
        from pypinyin import lazy_pinyin
    except ImportError:
        print("  [跳过] 未装 pypinyin，batik 素材无法按名匹配"
              "（pip install pypinyin 可启用；pattern-img 那批不受影响）")
        return out

    # 建「纹样名 → 拼音」索引。
    # ★ batik 素材的文件名带连字符（diehu-hualing.jpg），
    #   而纹样名的拼音是连写的（diehuhualing）——
    #   所以索引里**同时存带连字符与不带连字符两种形式**，
    #   否则这批素材一条都匹配不上（实测：带连字符时 0 命中，去掉后才有）。
    def _variants(name):
        syl = lazy_pinyin(name or "")
        joined = "".join(syl).lower()
        dashed = "-".join(syl).lower()
        return {joined, dashed}

    name_index = {}
    for row in store.q("SELECT id, name FROM pattern"):
        for v in _variants(row["name"]):
            if v:
                name_index.setdefault(v, row["id"])

    for sub in os.listdir(BATIK_ASSETS):
        d = os.path.join(BATIK_ASSETS, sub)
        if not os.path.isdir(d):
            continue
        for fn in os.listdir(d):
            if not fn.lower().endswith(IMAGE_EXT):
                continue
            stem = os.path.splitext(fn)[0].lower()
            pid = name_index.get(stem)
            if pid is None:
                # 文件名本身带连字符/下划线 → 归一化后再试
                norm = re.sub(r"[-_\s]+", "", stem)
                pid = name_index.get(norm)
            if pid and pid not in out:
                out[pid] = os.path.join(d, fn)
    return out


def collect(extra_dir=None):
    """汇总所有可用的图片 → {pattern_id: 路径}"""
    mapping = {}
    mapping.update(scan_pattern_img())
    batik = scan_batik_assets()
    for pid, p in batik.items():
        mapping.setdefault(pid, p)
    if extra_dir and os.path.isdir(extra_dir):
        # 额外目录：也按 <id>.<ext> 命名规则匹配
        for fn in os.listdir(extra_dir):
            if not fn.lower().endswith(IMAGE_EXT):
                continue
            stem = os.path.splitext(fn)[0]
            if stem.isdigit():
                mapping.setdefault(int(stem), os.path.join(extra_dir, fn))
    return mapping


def main():
    ap = argparse.ArgumentParser(description="纹样图片向量化")
    ap.add_argument("--rebuild", action="store_true", help="先清空图像向量再重建")
    ap.add_argument("--scan", action="store_true", help="只扫描不写库")
    ap.add_argument("--dir", default="", help="额外的图片目录")
    args = ap.parse_args()

    store.init_db()
    mapping = collect(args.dir or None)
    total_visible = store.count_patterns(display_only=True)
    total_all = store.count_patterns()

    print("=== 图像素材扫描 ===")
    print("  pattern-img/  （按 <id>.jpg 命名，可直接对上纹样 id）")
    print("  batik assets/  （按拼音命名，靠 pypinyin 反查纹样名）")
    print("  匹配到图片的纹样：%d 条" % len(mapping))
    print("  其中可见纹样（display!=0）：%d / %d"
          % (sum(1 for pid in mapping
                 if (store.get_pattern(pid) or {}).get("display", 0)), total_visible))
    print("  全库覆盖：%d / %d（%.1f%%）"
          % (len(mapping), total_all, 100.0 * len(mapping) / max(total_all, 1)))

    if not mapping:
        print("\n⚠️ 没有可用图片。图像检索需要素材到位后才能启用。")
        print("   当前状态：文字检索可用（文本向量已入库），图像检索会如实返回"
              "「图像向量库为空」。")
        return 1

    if args.scan:
        print("\n--scan 模式，不写库。前 20 条：")
        for pid, path in list(mapping.items())[:20]:
            row = store.get_pattern(pid) or {}
            print("  %-4s %-16s %s" % (pid, row.get("name", "?"),
                                        os.path.basename(path)))
        return 0

    if not embed.ENCODER.ensure():
        print("\n[embed] 编码器不可用：%s" % embed.ENCODER.reason)
        return 1

    print("\n开始图像向量化：%d 条（模型 %s，设备 %s）"
          % (len(mapping), embed.MODEL_NAME, embed.DEVICE))
    ok, fail = embed.build_image_vectors(mapping, rebuild=args.rebuild)
    print("完成：成功 %d / 失败 %d" % (ok, fail))
    print("覆盖率：%s" % json.dumps(embed.coverage_report(), ensure_ascii=False))

    # 重建图像索引
    search.INDEX.rebuild(search.IMAGE_MODEL)
    print("图像索引状态：%s" % json.dumps(
        search.INDEX.status(search.IMAGE_MODEL), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
