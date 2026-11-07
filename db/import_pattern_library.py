# -*- coding: utf-8 -*-
"""
把外部 Pattern Library 整批接入纹样数据库。

设计要点：
- 原文件只读；项目内生成拼音命名的全图 WebP 与缩略 WebP。
- 每张图一条 pattern 记录 + pattern_asset 全图/缩略图 + pattern_source 溯源记录。
- 只从文件名、目录名和来源清单推断基础检索元数据；不编造文化寓意、产地和权属。
- 重复运行按 pattern_source.original_path 幂等；已有 ID 不会被重新分配。
- 可选补齐文本向量和图像向量，两套模型标识保持项目既有协议。

★ 扩库（2026-11-07 第五轮）：
- 历史素材 URL / 目录 / 序号**锁定不变**；新记录从「该民族已用最大序号+1」追加。
  早期序号按全量字典序生成，新增一张图会让该民族后续 WebP 路径整体位移。
- 每次导入开一个批次（import_batch + pattern_source.batch_no），可按批次核查/回滚。
- 按原始文件 SHA-256 内容去重；报告不再直接覆盖，旧报告自动归档。
- 民族目录拼音可配置（db/ethnic_dict.json），未知民族由 pypinyin 自动兜底。

用法：
    # 扩库推荐流程（只碰新文件）
    python db/import_pattern_library.py --increment-only --plan      # 预演，不写库
    python db/import_pattern_library.py --increment-only --apply --vectors --batch-note "第二批"
    python db/import_pattern_library.py --quality                    # 扩库前后体检
    python db/import_pattern_library.py --batches                    # 批次台账

    python db/import_pattern_library.py                 # 只盘点，不写盘
    python db/import_pattern_library.py --apply         # 全量导入并生成 WebP
    python db/import_pattern_library.py --apply --vectors
    python db/import_pattern_library.py --vectors-only # 只补文本/图像向量
    python db/import_pattern_library.py --fix-names   # 规范化哈希/流水号展示名
    python db/import_pattern_library.py --verify
"""
import argparse
import csv
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PIL import Image, ImageFile, ImageOps  # noqa: E402
from pypinyin import lazy_pinyin  # noqa: E402

# 来源中有少量 JPEG 尾部字节缺失；允许载入完整可见像素，
# 重新编码后生成完整 WebP，不让 3 字节截断导致整张图漏档。
ImageFile.LOAD_TRUNCATED_IMAGES = True

import db.store as store  # noqa: E402

SOURCE_ROOT = Path(r"D:/新建文件夹/Pattern Library")
ASSET_ROOT = ROOT / "frontend" / "public" / "database" / "pattern-library"
FULL_DIR = ASSET_ROOT / "assets"
THUMB_DIR = ASSET_ROOT / "thumbs"
URL_PREFIX = "/database/pattern-library"
REPORT_PATH = ROOT / "db" / "pattern_library_import_report.json"
BACKUP_DIR = ROOT / "db" / "backups"
# ★ 扩库可配置词典：新增民族目录不必改代码；需要自定义拼音目录名时，
#   在这个 JSON 里写 {"新民族": "xin-min-zu"} 即可覆盖内置映射。
ETHNIC_DICT_PATH = ROOT / "db" / "ethnic_dict.json"

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"}
ETHNIC_DIR = {
    "侗族": "dongzu",
    "回族": "huizu",
    "土家族": "tujia",
    "壮族": "zhuangzu",
    "水族": "shuizu",
    "瑶族": "yaozu",
    "白族": "baizu",
    "苗族": "miaozu",
}
SPECIAL_CHARS = {
    "卍": "wan",
    "卐": "wan",
    "〇": "ling",
    "·": "-",
    "／": "-",
}
CATEGORY_RULES = (
    ("人物纹", ("人纹", "人形", "人物", "娃娃", "师公", "道公", "人像")),
    ("动物纹", ("蝴蝶", "蝶", "鸟", "凤", "龙", "鱼", "虎", "牛", "羊", "马", "鹿", "蛙",
                "蛇", "鸡", "犬", "兽", "雀", "鹰", "鹤", "蝙蝠", "蚕", "虾", "蟹",
                "蜘蛛", "蜈蚣", "麒麟", "貔貅", "饕餮", "狮", "象", "猫", "鼠", "蜂")),
    ("植物纹", ("花", "莲", "牡丹", "菊", "梅", "兰", "竹", "叶", "草", "藤", "树",
                "果", "石榴", "葫芦", "稻", "谷", "瓜", "桃", "木棉", "蕨")),
    ("自然纹", ("太阳", "日纹", "月亮", "月纹", "星", "云", "水波", "山", "火",
                "雷", "雨", "江河", "波纹")),
    ("图腾纹", ("图腾", "盘王", "始祖", "祖先", "神", "巫", "傩")),
    ("吉祥纹", ("福", "禄", "寿", "喜", "吉", "祥", "如意", "万字", "卍", "卐",
                "铜钱", "元宝")),
    ("生活纹", ("服饰", "衣", "帽", "头饰", "围腰", "鞋", "裤", "裙", "背带",
                "银饰", "建筑", "鼓楼", "风雨桥", "多耶", "芦笙", "舞蹈", "农耕")),
    ("几何纹", ("几何", "菱", "方", "圆", "三角", "八角", "回纹", "直线", "折线",
                "锯齿", "格子", "井字", "棋盘", "线条", "方格")),
)
CRAFT_RULES = (
    ("扎染", ("扎染",)),
    ("蜡染", ("蜡染", "豆染")),
    ("刺绣", ("刺绣", "马尾绣", "绣片", "绣花", "平绣", "辫绣", "破线绣")),
    ("织锦", ("织锦", "壮锦", "织带", "锦纹")),
    ("挑花", ("挑花", "十字挑")),
    ("剪纸", ("剪纸",)),
    ("银饰", ("银饰", "银冠", "银角")),
    ("蜡染", ("枫香染", "粘膏染")),
)


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fp:
        for block in iter(lambda: fp.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def slugify(text, fallback="wen-yang"):
    """中文/混合文件名 → 小写拼音或 ASCII 短横线名。

    ASCII 单词与数字作为整体保留；中文逐字转拼音。
    避免把 Screenshot_2026 变成 s-c-r-e-e-n-s-h-o-t-2-0-2-6。
    """
    text = str(text or "")
    for ch, value in SPECIAL_CHARS.items():
        text = text.replace(ch, value)
    chunks = []
    for token in re.findall(r"[A-Za-z0-9]+|[^A-Za-z0-9]+", text):
        if re.fullmatch(r"[A-Za-z0-9]+", token):
            chunks.append(token.lower())
        else:
            syllables = lazy_pinyin(token, errors=lambda value: list(value))
            chunks.extend(s for s in syllables if s and re.search(r"[A-Za-z0-9\u4e00-\u9fff]", s))
    slug = re.sub(r"[^a-z0-9]+", "-", "-".join(chunks).lower()).strip("-")
    slug = re.sub(r"-{2,}", "-", slug)
    return (slug[:56].strip("-") or fallback)


def load_source_index():
    """读取白族/瑶族素材来源清单，按（民族，原文件名）建索引。"""
    out = {}
    for tsv in SOURCE_ROOT.rglob("素材来源清单.tsv"):
        with open(tsv, "r", encoding="utf-8-sig", newline="") as fp:
            reader = csv.DictReader(fp, delimiter="\t")
            for row in reader:
                ethnic = (row.get("民族") or "").strip()
                name = (row.get("图片文件名") or "").strip()
                if not ethnic or not name:
                    continue
                out[(ethnic, name)] = {
                    "source_url": (row.get("来源URL") or "").strip(),
                    "source_image_url": (row.get("图片URL") or "").strip(),
                    "source_keyword": (row.get("关键词") or "").strip(),
                }
    return out


def classify(stem, keyword=""):
    text = (stem + " " + keyword).lower()
    category = "图案纹"
    for label, words in CATEGORY_RULES:
        if any(word in text for word in words):
            category = label
            break
    craft = "未标注"
    for label, words in CRAFT_RULES:
        if any(word in text for word in words):
            craft = label
            break
    return category, craft


def is_machine_name(base):
    """判断是否是「哈希 / 时间戳 / 下载器流水号」这类不适合作展示名的原始文件名。

    例如 42eb48d2...-TuE3wy_fw658.webp、2230669_20190729215956475070_1.jpg。
    这些名字直接显示在商业目录里既不可读也不可检索，统一回退成
    「<民族>纹样 NNNN」；原始文件名仍完整保留在 pattern_source 供溯源。
    """
    base = str(base or "")
    if re.search(r"[0-9a-fA-F]{16,}|\d{14,}", base):
        return True
    if re.fullmatch(r"[0-9a-fA-F\-_.]{12,}", base):
        return True
    # 纯 ASCII 且超长：基本都是机器生成名
    return len(base) > 28 and not re.search(r"[\u4e00-\u9fff]", base)


def display_name(stem, ethnic, ordinal, keyword):
    base = keyword or stem
    if re.match(r"^Screenshot[_ -]", base, re.I):
        return "%s馆藏截图 %04d" % (ethnic, ordinal)
    base = re.sub(r"^\d{2,}[-_ ]*", "", base).strip(" _-")
    base = re.sub(r"[_\s]+", " ", base).strip()
    if not base or is_machine_name(base):
        return "%s纹样 %04d" % (ethnic, ordinal)
    m = re.match(r"^(.*?)\s*(\d{1,3})$", base)
    if m and m.group(1):
        return "%s %s" % (m.group(1).strip(), m.group(2))
    return "%s %04d" % (base, ordinal)


def ethnic_of(path):
    """取来源根下的**一级目录名**作民族。

    ★ 扩库关键（2026-11-07 第五轮）：来源根下有 24 个民族目录，其中 16 个
      是空的待扩库位。旧实现用 `path.parent.name` + 8 个硬编码目录过滤，
      新民族/多级子目录里的图会被静默丢弃 —— 用户放了图却没导入，还查不出原因。
      现在按一级目录识别，未知民族交给 pypinyin 自动生成目录名并告警。
    """
    rel = path.relative_to(SOURCE_ROOT)
    return rel.parts[0] if len(rel.parts) > 1 else ""


def image_files():
    files = []
    unknown = Counter()
    loose = 0
    for path in SOURCE_ROOT.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in IMAGE_EXTS:
            continue
        ethnic = ethnic_of(path)
        if not ethnic:
            loose += 1          # 直接丢在来源根下的图，没有民族归属
            continue
        if ethnic not in ETHNIC_DIR:
            unknown[ethnic] += 1
        files.append(path)
    if unknown:
        print("[warn] 未登记民族（将按拼音自动建目录）：%s"
              % json.dumps(dict(unknown), ensure_ascii=False))
    if loose:
        print("[warn] 来源根目录下有 %d 张图不属于任何民族目录，已跳过" % loose)
    return sorted(files, key=lambda p: str(p.relative_to(SOURCE_ROOT)).lower())


def source_map_for(path, source_index):
    return source_index.get((ethnic_of(path), path.name), {})


def make_webp(path, full_path, thumb_path):
    """生成全图和缩略图，返回原图尺寸/字节/校验值和产物信息。"""
    original_bytes = path.stat().st_size
    original_checksum = sha256_file(path)
    with Image.open(path) as raw:
        im = ImageOps.exif_transpose(raw)
        width, height = im.size
        im = im.convert("RGB")
        full = im.copy()
        full.thumbnail((1600, 1600), Image.Resampling.LANCZOS)
        thumb = im.copy()
        thumb.thumbnail((640, 640), Image.Resampling.LANCZOS)
    full_path.parent.mkdir(parents=True, exist_ok=True)
    thumb_path.parent.mkdir(parents=True, exist_ok=True)
    full_tmp = full_path.with_suffix(".tmp.webp")
    thumb_tmp = thumb_path.with_suffix(".tmp.webp")
    full.save(full_tmp, "WEBP", quality=86, method=4)
    thumb.save(thumb_tmp, "WEBP", quality=80, method=4)
    os.replace(full_tmp, full_path)
    os.replace(thumb_tmp, thumb_path)
    return {
        "original_bytes": original_bytes,
        "original_checksum": original_checksum,
        "width": width,
        "height": height,
        "full": {
            "path": full_path,
            "bytes": full_path.stat().st_size,
            "checksum": sha256_file(full_path),
        },
        "thumb": {
            "path": thumb_path,
            "bytes": thumb_path.stat().st_size,
            "checksum": sha256_file(thumb_path),
        },
    }


def backup_database():
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    target = BACKUP_DIR / ("srxz_search_before_pattern_library_%s.db"
                           % datetime.now().strftime("%Y%m%d_%H%M%S"))
    src = sqlite3.connect(store.DB_FILE)
    dst = sqlite3.connect(target)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    return str(target)


def existing_source_ids():
    rows = store.q("SELECT pattern_id, original_path FROM pattern_source")
    return {r["original_path"]: int(r["pattern_id"]) for r in rows}


# ------------------------------------------------------------
# 扩库基础设施（2026-11-07 第五轮）
# ------------------------------------------------------------
def load_ethnic_dict():
    """民族 → 拼音目录。内置映射 + 可配置覆盖；未知民族由 pypinyin 自动兜底。"""
    override = {}
    if ETHNIC_DICT_PATH.exists():
        try:
            data = json.loads(ETHNIC_DICT_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                override = {str(k): str(v) for k, v in data.items()}
        except Exception as exc:  # noqa: BLE001
            print("[warn] 民族词典读取失败，改用内置映射：%s" % exc)
    return dict(ETHNIC_DIR, **override)


def ethnic_slug(ethnic, mapping=None):
    """返回稳定的拼音目录名；新增民族不会因为没有硬编码而报错。"""
    mapping = mapping if mapping is not None else load_ethnic_dict()
    slug = mapping.get(ethnic) or "-".join(x for x in lazy_pinyin(ethnic) if x)
    slug = re.sub(r"[^a-z0-9-]", "-", str(slug).lower()).strip("-")
    return slug or "other"


def used_ordinals():
    """从已入库的缩略图路径反查每个民族目录**已用到的最大序号**。

    ★ 扩库关键：早期序号是「该民族在全量字典序里的第几位」，新增一张图
      插在中间会让后续所有 WebP 路径整体位移，旧文件残留、旧 asset 行悬空。
      现在新记录一律从 max+1 追加，历史路径永不变。
    """
    rows = store.q("SELECT path FROM pattern_asset WHERE kind='preview_webp' "
                   "AND path LIKE ?", (URL_PREFIX + "/thumbs/%",))
    out = {}
    for r in rows:
        parts = str(r["path"]).split("/")
        if len(parts) < 2:
            continue
        m = re.match(r"^(\d{4})-", parts[-1])
        if m:
            out[parts[-2]] = max(out.get(parts[-2], 0), int(m.group(1)))
    return out


def existing_assets():
    """每条纹样已入库的素材路径（photo / preview_webp）。

    ★ 直接查 pattern_asset 即可；早先误写成 JOIN pattern_source，两边都有
      pattern_id 导致 `ambiguous column name`，预演阶段直接崩。
    """
    rows = store.q("SELECT pattern_id, kind, path FROM pattern_asset "
                   "WHERE kind IN ('photo','preview_webp')")
    out = {}
    for r in rows:
        out.setdefault(int(r["pattern_id"]), {})[r["kind"]] = r["path"]
    return out


def checksum_index():
    rows = store.q("SELECT pattern_id, original_path, original_checksum "
                   "FROM pattern_source WHERE original_checksum != ''")
    return {r["original_checksum"]: (int(r["pattern_id"]), r["original_path"])
            for r in rows}


def quality_report():
    """扩库前后的数据质量体检：只读，不写库。"""
    total = store.count_patterns()
    visible = store.count_patterns(display_only=True)
    sources = store.q("SELECT pattern_id, original_name, original_path, "
                      "original_checksum, source_url, batch_no FROM pattern_source")
    assets = store.q("SELECT path FROM pattern_asset WHERE kind='preview_webp'")
    missing_files = []
    for r in assets:
        rel = str(r["path"]).replace(URL_PREFIX + "/thumbs/", "")
        if not (THUMB_DIR / rel).exists():
            missing_files.append(rel)
    dup = Counter(r["original_checksum"] for r in sources if r["original_checksum"])
    duplicates = {k: v for k, v in dup.items() if v > 1}
    machine = [r["pattern_id"] for r in store.q("SELECT id AS pattern_id, name FROM pattern")
               if is_machine_name(r["name"])]
    no_source = [r["pattern_id"] for r in sources if not str(r["source_url"]).strip()]
    batches = store.batch_list(20)
    data = {
        "generatedAt": datetime.now().isoformat(timespec="seconds"),
        "patternsTotal": total,
        "patternsVisible": visible,
        "sourceRecords": len(sources),
        "missingThumbFiles": len(missing_files),
        "missingThumbSamples": missing_files[:10],
        "duplicateChecksums": len(duplicates),
        "duplicateSamples": list(duplicates.items())[:10],
        "machineNames": len(machine),
        "missingSourceUrl": len(no_source),
        "batches": batches,
        "textVectors": store.embedding_count("ViT-B-16"),
        "imageVectors": store.embedding_count("ViT-B-16-image"),
    }
    print(json.dumps(data, ensure_ascii=False, indent=2, default=str))
    return data


def apply_import(files, source_index, limit, all_files=None,
                 batch_no="", note="", plan_only=False):
    """导入 files。

    ★ 扩库安全（2026-11-07 第五轮）：
      · 已入库记录**复用旧的素材 URL、目录与序号**，绝不因为新文件插进
        字典序中间而改写历史路径（旧版会让该民族后续 WebP 整体位移，
        旧文件残留、旧 pattern_asset 行悬空）。
      · 新记录按「该民族已用最大序号 + 1」追加，路径永不与历史冲突。
      · 按原始文件 SHA-256 内容去重；批次号写入 pattern_source 与台账。
      · plan_only=True 只出计划，不写盘、不写库、不备份。
    """
    all_files = all_files or files
    if limit:
        files = files[:limit]
    targets = {str(p.resolve()) for p in files}
    store.init_db()
    batch_no = batch_no or datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = ""
    if not plan_only:
        store.start_batch(batch_no, SOURCE_ROOT, note)
        backup = backup_database()
        print("[backup] %s" % backup)
        print("[batch] %s" % batch_no)

    existing = existing_source_ids()
    assets_by_pid = existing_assets()
    by_checksum = checksum_index()
    max_ordinals = used_ordinals()
    mapping = load_ethnic_dict()
    # 不再写死 709 作为 ID 下界：库里真实的 MAX(id) 就是唯一下界。
    next_id = int(store.q1("SELECT COALESCE(MAX(id),0) AS n FROM pattern")["n"]) + 1
    used_ids = set(existing.values())
    report = {
        "startedAt": datetime.now().isoformat(timespec="seconds"),
        "batchNo": batch_no,
        "sourceRoot": str(SOURCE_ROOT),
        "backup": backup,
        "scanned": len(all_files),
        "targets": len(files),
        "imported": 0,
        "newRecords": 0,
        "updated": 0,
        "failed": [],
        "duplicates": [],
        "samples": [],
        "planOnly": bool(plan_only),
    }
    plan_rows = []
    for path in all_files:
        if str(path.resolve()) not in targets:
            continue
        rel = path.relative_to(SOURCE_ROOT).as_posix()
        ethnic = ethnic_of(path)
        stem = path.stem
        source_meta = source_map_for(path, source_index)
        keyword = source_meta.get("source_keyword", "")
        category, craft = classify(stem, keyword)
        pid = existing.get(rel)

        try:
            checksum = sha256_file(path)
        except OSError as exc:
            report["failed"].append({"path": rel, "error": str(exc)[:300]})
            print("  SKIP %s：%s" % (rel, exc))
            continue
        # 内容去重只判「新路径」：旧文件重跑仍要能刷新元数据。
        if pid is None and checksum in by_checksum:
            hit_id, hit_path = by_checksum[checksum]
            report["duplicates"].append({"path": rel, "sameAs": hit_path,
                                         "patternId": hit_id})
            print("  DUP  %s（内容同 %s，跳过）" % (rel, hit_path))
            continue

        old = assets_by_pid.get(pid, {}) if pid else {}
        old_thumb = str(old.get("preview_webp") or "")
        if old_thumb.startswith(URL_PREFIX + "/thumbs/"):
            # 历史记录：锁定旧目录 / 旧文件名 / 旧序号，路径永不漂移。
            parts = old_thumb.split("/")
            slug_dir, filename = parts[-2], parts[-1]
            m = re.match(r"^(\d{4})-", filename)
            ordinal = int(m.group(1)) if m else max_ordinals.get(slug_dir, 0) + 1
            thumb_url = old_thumb
            full_url = str(old.get("photo") or
                           "%s/assets/%s/%s" % (URL_PREFIX, slug_dir, filename))
        else:
            slug_dir = ethnic_slug(ethnic, mapping)
            ordinal = max_ordinals.get(slug_dir, 0) + 1
            max_ordinals[slug_dir] = ordinal
            filename = "%04d-%s.webp" % (ordinal, slugify(keyword or stem))
            full_url = "%s/assets/%s/%s" % (URL_PREFIX, slug_dir, filename)
            thumb_url = "%s/thumbs/%s/%s" % (URL_PREFIX, slug_dir, filename)
        full_path = FULL_DIR / slug_dir / filename
        thumb_path = THUMB_DIR / slug_dir / filename
        name = display_name(stem, ethnic, ordinal, keyword)

        if plan_only:
            plan_rows.append({"path": rel, "action": "update" if pid else "new",
                              "patternId": pid, "name": name, "asset": thumb_url})
            if pid:
                report["updated"] += 1
            else:
                report["newRecords"] += 1
            continue

        try:
            image = make_webp(path, full_path, thumb_path)
        except Exception as exc:  # noqa: BLE001
            report["failed"].append({"path": rel, "error": str(exc)[:300]})
            print("  SKIP %s：%s" % (rel, exc))
            continue

        if pid is None:
            while next_id in used_ids:
                next_id += 1
            pid = next_id
            next_id += 1
            used_ids.add(pid)
            report["newRecords"] += 1
        else:
            report["updated"] += 1
        code = "SQN-%04d" % pid
        features = [ethnic, category, craft, "馆藏图像", "名称推断", "权利待核"]
        if not source_meta.get("source_url"):
            features.append("来源待补")
        rec = {
            "id": pid,
            "name": name,
            "category": category,
            "ethnicity": ethnic,
            "village": "",
            "craft": craft,
            "color": "",
            "difficulty": "",
            "price": 0,
            "description": "馆藏纹样图像。原始文件名：%s。分类与工艺由文件名关键词推断，仅用于检索；文化释义、采集地及权利人待核验。" % path.name,
            "meaning": "",
            "features": ",".join(dict.fromkeys(features)),
            "blockchain": "",
            "copyright": "待确权",
            "endangered": False,
            "collectDate": "",
            "image": thumb_url,
            "imageStatus": "web",
            "region": "",
            "completeness": 20,
            "display": True,
            "copywrite_status": "pending",
            "cultural_origin": "待核验原始来源、作者及权利人；暂不提供文化溯源结论。",
            "modern_application": "可作为纹样研究与设计比对的图像参考；商业使用须先完成权利核验与授权。",
            "consumer_vision": "",
            "data_collection_code": code,
        }
        store.upsert_pattern(rec)
        store.upsert_asset(pid, "photo", full_url, image["full"]["bytes"], image["full"]["checksum"])
        store.upsert_asset(pid, "preview_webp", thumb_url, image["thumb"]["bytes"], image["thumb"]["checksum"])
        store.upsert_source(pid, {
            "original_name": path.name,
            "original_path": rel,
            "original_bytes": image["original_bytes"],
            "original_checksum": image["original_checksum"],
            "source_url": source_meta.get("source_url", "")[:1000],
            "source_image_url": source_meta.get("source_image_url", "")[:1000],
            "source_keyword": keyword,
            "width": image["width"],
            "height": image["height"],
            "batch_no": batch_no,
        })
        report["imported"] += 1
        if len(report["samples"]) < 12:
            report["samples"].append({"id": pid, "name": name, "file": filename,
                                      "ethnicity": ethnic, "category": category,
                                      "craft": craft, "sourceUrl": source_meta.get("source_url", "")})
        if report["imported"] % 100 == 0:
            print("  已导入 %d/%d" % (report["imported"], len(files)))

    report["finishedAt"] = datetime.now().isoformat(timespec="seconds")
    if plan_only:
        report["plan"] = plan_rows[:30]
        print("[plan] 批次 %s：新增 %d / 更新 %d / 内容重复 %d / 失败 %d（未写库）"
              % (batch_no, report["newRecords"], report["updated"],
                 len(report["duplicates"]), len(report["failed"])))
        for row in plan_rows[:10]:
            print("  %-6s pid=%-6s %-28s -> %s"
                  % (row["action"], row["patternId"] or "-", row["name"][:26], row["asset"]))
        return report

    report["visibleCount"] = store.count_patterns(display_only=True)
    report["totalCount"] = store.count_patterns()
    # 归档上一份报告：早期直接覆盖写，--retry-failed 依赖的失败清单会丢。
    if REPORT_PATH.exists():
        try:
            BACKUP_DIR.mkdir(parents=True, exist_ok=True)
            prev = json.loads(REPORT_PATH.read_text(encoding="utf-8"))
            tag = re.sub(r"[^0-9A-Za-z]", "", str(prev.get("batchNo")
                         or prev.get("startedAt") or "prev"))[:20]
            shutil.copy2(REPORT_PATH, BACKUP_DIR / ("import_report_%s.json" % tag))
        except Exception:  # noqa: BLE001
            pass
    with open(REPORT_PATH, "w", encoding="utf-8") as fp:
        json.dump(report, fp, ensure_ascii=False, indent=2)
    store.finish_batch(batch_no, scanned=report["scanned"],
                       new_records=report["newRecords"], updated=report["updated"],
                       duplicates=len(report["duplicates"]),
                       failed=len(report["failed"]), report_path=str(REPORT_PATH))
    print("[done] 批次 %s：导入 %d / %d（新增 %d），失败 %d，重复 %d，报告 %s"
          % (batch_no, report["imported"], len(files), report["newRecords"],
             len(report["failed"]), len(report["duplicates"]), REPORT_PATH))
    return report


def fix_machine_names():
    """把早期导入漏网的哈希/流水号展示名改成「<民族>纹样 NNNN」（幂等）。

    只改展示名；原始文件名、来源 URL、校验值仍在 pattern_source 里，
    溯源链不受影响。改完删掉这些记录的文本向量，
    由 build_missing_text_vectors() 用新名字重新编码。
    """
    rows = store.q(
        "SELECT p.*, s.original_name, s.source_keyword "
        "FROM pattern p JOIN pattern_source s ON s.pattern_id=p.id ORDER BY p.id")
    fixed = []
    for row in rows:
        name = str(row.get("name") or "")
        if not is_machine_name(name):
            continue
        m = re.search(r"/(\d{4})-[^/]*\.webp$", str(row.get("image") or ""))
        ordinal = int(m.group(1)) if m else 0
        new_name = "%s纹样 %04d" % (row.get("ethnicity") or "", ordinal)
        # 用完整库行回写，保证 source_hash / updated_at / pattern_tag 同步刷新，
        # 而不是只 UPDATE name 留下审计字段漂移。
        rec = {front: row.get(col, "") for front, col in store._COLS}
        rec["name"] = new_name
        store.upsert_pattern(rec)
        store.execute("DELETE FROM pattern_embedding WHERE pattern_id=? AND model=?",
                      (int(row["id"]), "ViT-B-16"))
        fixed.append((int(row["id"]), name, new_name))
    for pid, old, new in fixed:
        print("  #%-5s %s  →  %s" % (pid, old[:52], new))
    print("[fix-names] 规范化展示名 %d 条" % len(fixed))
    if fixed:
        print("[fix-names] 文本向量成功/失败：%s" % (build_missing_text_vectors(),))
    return fixed


def build_missing_text_vectors():
    import db.embed as embed
    if not embed.ENCODER.ensure():
        print("[vectors] 编码器不可用，跳过文本向量：%s" % embed.ENCODER.reason)
        return 0, 0
    rows = store.q(
        "SELECT p.* FROM pattern p "
        "LEFT JOIN pattern_embedding e ON e.pattern_id=p.id AND e.model=? "
        "WHERE e.id IS NULL ORDER BY p.id", (embed.MODEL_NAME,))
    ok = fail = 0
    for i in range(0, len(rows), embed.BATCH_SIZE):
        chunk = rows[i:i + embed.BATCH_SIZE]
        texts = [embed._compose_text(r) for r in chunk]
        try:
            vecs = embed.ENCODER.encode_texts(texts)
        except Exception as exc:  # noqa: BLE001
            print("[vectors] 文本编码失败：%s" % exc)
            fail += len(chunk)
            continue
        if vecs is None:
            fail += len(chunk)
            continue
        for row, vec in zip(chunk, vecs):
            store.save_embedding(row["id"], embed.MODEL_NAME, vec)
            ok += 1
        print("  文本向量 %d/%d" % (min(i + len(chunk), len(rows)), len(rows)))
    return ok, fail


def build_new_image_vectors():
    import db.embed as embed
    if not embed.ENCODER.ensure():
        print("[vectors] 编码器不可用，跳过图像向量：%s" % embed.ENCODER.reason)
        return 0, 0
    model = embed.MODEL_NAME + "-image"
    rows = store.q(
        "SELECT p.id, p.image, s.original_path FROM pattern p "
        "JOIN pattern_source s ON s.pattern_id=p.id "
        "LEFT JOIN pattern_embedding e ON e.pattern_id=p.id AND e.model=? "
        "WHERE e.id IS NULL AND p.image LIKE ? ORDER BY p.id",
        (model, URL_PREFIX + "/thumbs/%"))
    image_map = {}
    for row in rows:
        rel = unquote(row["image"]).replace(URL_PREFIX + "/", "")
        path = ROOT / "frontend" / "public" / "database" / "pattern-library" / rel
        if path.is_file():
            image_map[int(row["id"])] = str(path)
    print("[vectors] 待编码图像 %d 张" % len(image_map))
    return embed.build_image_vectors(image_map, rebuild=False)


def verify():
    store.init_db()
    source_n = store.q1("SELECT COUNT(*) AS n FROM pattern_source")["n"]
    visible = store.count_patterns(display_only=True)
    total = store.count_patterns()
    missing_thumb = 0
    missing_full = 0
    rows = store.q(
        "SELECT p.id, p.image FROM pattern p JOIN pattern_source s ON s.pattern_id=p.id")
    for row in rows:
        rel = unquote(row["image"] or "").replace(URL_PREFIX + "/", "")
        thumb = ROOT / "frontend" / "public" / "database" / "pattern-library" / rel
        if not thumb.is_file():
            missing_thumb += 1
        full_rel = rel.replace("thumbs/", "assets/", 1)
        full = ROOT / "frontend" / "public" / "database" / "pattern-library" / full_rel
        if not full.is_file():
            missing_full += 1
    assets = store.q1("SELECT COUNT(*) AS n FROM pattern_asset WHERE kind IN ('photo','preview_webp')")["n"]
    result = {
        "sourceRecords": source_n,
        "patternsTotal": total,
        "patternsVisible": visible,
        "assets": assets,
        "missingThumbs": missing_thumb,
        "missingFull": missing_full,
        "textVectors": store.embedding_count("ViT-B-16"),
        "imageVectors": store.embedding_count("ViT-B-16-image"),
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return result


def main():
    global SOURCE_ROOT
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", default=str(SOURCE_ROOT))
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--vectors", action="store_true")
    parser.add_argument("--vectors-only", action="store_true")
    parser.add_argument("--retry-failed", action="store_true")
    parser.add_argument("--fix-names", action="store_true")
    parser.add_argument("--verify", action="store_true")
    parser.add_argument("--limit", type=int, default=0)
    # ---- 扩库准备（第五轮）----
    parser.add_argument("--plan", action="store_true",
                        help="导入预演：输出新增/更新/重复清单，不写库不写盘")
    parser.add_argument("--quality", action="store_true",
                        help="数据质量体检：缺图、重复内容、机器名、批次、向量覆盖")
    parser.add_argument("--batches", action="store_true",
                        help="打印导入批次台账")
    parser.add_argument("--increment-only", action="store_true",
                        help="只处理尚未入库的新文件，完全不碰历史记录")
    parser.add_argument("--batch-note", default="", help="本次导入备注")
    args = parser.parse_args()

    SOURCE_ROOT = Path(args.source)
    store.init_db()

    # 纯库内操作：不依赖外部素材盘是否存在（扩库前也能体检）。
    if args.quality:
        quality_report()
        return 0
    if args.batches:
        print(json.dumps(store.batch_list(50), ensure_ascii=False, indent=2, default=str))
        return 0
    if args.verify:
        result = verify()
        return 0 if result["missingThumbs"] == 0 and result["missingFull"] == 0 else 1
    if args.fix_names:
        fix_machine_names()
        verify()
        return 0
    if args.vectors_only:
        print("[vectors] 文本向量成功/失败：%s" % (build_missing_text_vectors(),))
        print("[vectors] 图像向量成功/失败：%s" % (build_new_image_vectors(),))
        result = verify()
        return 0 if result["missingThumbs"] == 0 and result["missingFull"] == 0 else 1

    if not SOURCE_ROOT.is_dir():
        print("[错误] 来源目录不存在：%s" % SOURCE_ROOT)
        return 1
    all_files = image_files()
    files = all_files
    if args.retry_failed and REPORT_PATH.is_file():
        with open(REPORT_PATH, "r", encoding="utf-8") as fp:
            previous = json.load(fp)
        failed = {item["path"] for item in previous.get("failed", [])}
        files = [p for p in all_files
                 if p.relative_to(SOURCE_ROOT).as_posix() in failed]
        print("[retry] 上次失败 %d 张" % len(files))
    if args.increment_only:
        existing = {r["original_path"] for r in
                    store.q("SELECT original_path FROM pattern_source")}
        files = [p for p in all_files
                 if p.relative_to(SOURCE_ROOT).as_posix() not in existing]
        print("[increment] 全量 %d 张，本次只处理新增 %d 张" % (len(all_files), len(files)))
    source_index = load_source_index()
    print("[scan] 图片 %d 张，待处理 %d 张，来源清单映射 %d 条"
          % (len(all_files), len(files), len(source_index)))
    print("[scan] 民族：%s" % json.dumps(Counter(ethnic_of(p) for p in files),
                                        ensure_ascii=False))

    if args.plan:
        apply_import(files, source_index, args.limit, all_files=all_files,
                     note=args.batch_note, plan_only=True)
        return 0
    if not args.apply:
        for path in files[:8]:
            ethnic = ethnic_of(path)
            keyword = source_map_for(path, source_index).get("source_keyword", "")
            print("  %s → %s/0001-%s.webp"
                  % (path.name, ethnic_slug(ethnic), slugify(keyword or path.stem)))
        print("[dry-run] 加 --plan 看完整计划，加 --apply 才写数据库与素材目录。")
        return 0

    apply_import(files, source_index, args.limit, all_files=all_files,
                 note=args.batch_note)
    if args.vectors:
        print("[vectors] 补齐文本向量")
        print("  文本向量成功/失败：%s" % (build_missing_text_vectors(),))
        print("[vectors] 补齐图像向量")
        print("  图像向量成功/失败：%s" % (build_new_image_vectors(),))
    verify()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
