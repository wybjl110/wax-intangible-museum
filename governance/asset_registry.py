# -*- coding: utf-8 -*-
"""
统一图片素材索引（asset registry）
============================================================
把分散在多个目录的图片统一登记到一张索引表，按民族归一分类。
★ 文件留在原地，只索引不搬动、不删除、不重复存二进制。

覆盖来源组：
  pattern-library —— assets/thumbs，已入库（关联 pattern_asset）
  batik-pattern   —— 早期蜡染素材，未入库
  cultural-product—— 文创产品图，未入库

民族归一：中文名 / 拼音目录名 / 英文名 → 统一中文民族名。
未识别的目录归入「未分类」，不丢失、不臆造。
"""
import os
from pathlib import Path

from . import repo, models

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_ROOT = os.path.join(BASE_DIR, "frontend", "public", "database")
URL_PREFIX = "/database"
IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif")

# 民族归一词典：目录键（拼音/英文）→ 中文民族名
ETHNIC_MAP = {
    # 拼音目录名
    "baizu": "白族", "dongzu": "侗族", "huizu": "回族", "miaozu": "苗族",
    "shuizu": "水族", "tujia": "土家族", "tujiazu": "土家族", "yaozu": "瑶族",
    "zhuangzu": "壮族", "buyizu": "布依族", "daizu": "傣族", "yizu": "彝族",
    "hani": "哈尼族", "hanizu": "哈尼族", "lizu": "黎族", "lizu2": "黎族",
    # 中文目录名（外部源用）
    "白族": "白族", "侗族": "侗族", "回族": "回族", "苗族": "苗族",
    "水族": "水族", "土家族": "土家族", "瑶族": "瑶族", "壮族": "壮族",
    "布依族": "布依族",
}
UNCATEGORIZED = "未分类"


def normalize_ethnic(key):
    """目录键 → 中文民族名；未识别返回「未分类」。"""
    k = (key or "").strip().lower()
    return ETHNIC_MAP.get(k, ETHNIC_MAP.get((key or "").strip(), UNCATEGORIZED))


def _source_group_and_kind(rel_parts):
    """从相对路径判断来源组与图片用途层级。"""
    top = rel_parts[0]
    if top == "pattern-library":
        if len(rel_parts) >= 3:
            layer = rel_parts[1]      # assets / thumbs
            return "pattern-library", ("thumb" if layer == "thumbs" else "photo"), layer
        return "pattern-library", "photo", ""
    if top == "batik-pattern":
        if len(rel_parts) >= 3 and rel_parts[1] == "assets":
            return "batik-pattern", "photo", "assets"
        return "batik-pattern", "research", rel_parts[1] if len(rel_parts) > 1 else ""
    if top == "cultural-product":
        return "cultural-product", "product", rel_parts[1] if len(rel_parts) > 1 else ""
    return top, "other", ""


def _ethnic_from_path(rel_parts, group):
    """从路径里找民族目录键：优先倒数第二段，其次任一段命中词典。"""
    # 常见结构：<group>/<assets|thumbs>/<ethnic>/<file>
    for part in reversed(rel_parts[:-1]):
        if part in ETHNIC_MAP or part.lower() in ETHNIC_MAP:
            return normalize_ethnic(part)
    # 文创/调研目录无民族段 → 未分类（不臆造）
    return UNCATEGORIZED


def _formal_lookup():
    """建 path/checksum → pattern_id 映射，用于标注是否已入库。"""
    by_path, by_sum = {}, {}
    for r in repo.q("SELECT pattern_id, path, checksum FROM pattern_asset"):
        p = (r.get("path") or "").replace(URL_PREFIX + "/", "").replace("\\", "/")
        if p:
            by_path[p] = r["pattern_id"]
        if r.get("checksum"):
            by_sum[r["checksum"]] = r["pattern_id"]
    return by_path, by_sum


def _sha256_file(path, chunk=1 << 20):
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as fp:
        for block in iter(lambda: fp.read(chunk), b""):
            h.update(block)
    return h.hexdigest()


def scan_and_index(hash_files=False):
    """扫描 database/ 下所有图片，统一登记。幂等：同一 rel_path 更新而非重复建。"""
    if not os.path.isdir(DB_ROOT):
        raise RuntimeError("素材目录不存在：%s" % DB_ROOT)
    by_path, by_sum = _formal_lookup()
    scanned, added, updated = 0, 0, 0
    for root, dirs, files in os.walk(DB_ROOT):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for fn in files:
            if not fn.lower().endswith(IMAGE_EXTS):
                continue
            abs_path = os.path.join(root, fn)
            rel = os.path.relpath(abs_path, DB_ROOT).replace("\\", "/")
            parts = rel.split("/")
            group, kind, hint = _source_group_and_kind(parts)
            ethnic = _ethnic_from_path(parts, group)
            ethnic_key = ""
            for p in reversed(parts[:-1]):
                if p in ETHNIC_MAP or p.lower() in ETHNIC_MAP:
                    ethnic_key = p
                    break
            pid = by_path.get(rel, 0)
            checksum = ""
            if hash_files:
                checksum = _sha256_file(abs_path)
                if not pid and checksum in by_sum:
                    pid = by_sum[checksum]
            try:
                size = os.path.getsize(abs_path)
            except OSError:
                size = 0
            row = {
                "rel_path": rel, "url": URL_PREFIX + "/" + rel,
                "ethnicity": ethnic, "ethnic_key": ethnic_key,
                "source_group": group, "category_hint": hint,
                "in_formal": 1 if pid else 0, "pattern_id": pid or 0,
                "checksum": checksum, "bytes": size, "kind": kind,
                "scanned_at": models.now(),
            }
            exists = repo.q1("SELECT id FROM asset_registry WHERE rel_path=?", (rel,))
            if exists:
                # 只更新可变元信息，不动 id
                repo._update("asset_registry", row, "id=?", (exists["id"],))
                updated += 1
            else:
                repo._insert("asset_registry", row)
                added += 1
            scanned += 1
    return {"scanned": scanned, "added": added, "updated": updated,
            "hash_files": bool(hash_files)}


def stats():
    """按民族 / 来源组 / 入库状态的汇总统计。"""
    total = repo.q1("SELECT COUNT(*) n FROM asset_registry")["n"]
    by_eth = {r["ethnicity"] or UNCATEGORIZED: r["n"] for r in repo.q(
        "SELECT ethnicity, COUNT(*) n FROM asset_registry GROUP BY ethnicity ORDER BY n DESC")}
    by_group = {r["source_group"]: r["n"] for r in repo.q(
        "SELECT source_group, COUNT(*) n FROM asset_registry GROUP BY source_group ORDER BY n DESC")}
    by_status = {("已入库" if r["in_formal"] else "未入库"): r["n"] for r in repo.q(
        "SELECT in_formal, COUNT(*) n FROM asset_registry GROUP BY in_formal")}
    by_kind = {r["kind"]: r["n"] for r in repo.q(
        "SELECT kind, COUNT(*) n FROM asset_registry GROUP BY kind")}
    return {"total": total, "by_ethnicity": by_eth, "by_source_group": by_group,
            "by_status": by_status, "by_kind": by_kind}


def list_assets(ethnicity=None, source_group=None, in_formal=None,
                kind=None, limit=60, offset=0):
    """多条件筛选，供网页浏览。"""
    sql, params = "SELECT * FROM asset_registry WHERE 1=1", []
    if ethnicity:
        sql += " AND ethnicity=?"; params.append(ethnicity)
    if source_group:
        sql += " AND source_group=?"; params.append(source_group)
    if in_formal is not None:
        sql += " AND in_formal=?"; params.append(1 if in_formal else 0)
    if kind:
        sql += " AND kind=?"; params.append(kind)
    sql += " ORDER BY ethnicity, source_group, rel_path LIMIT ? OFFSET ?"
    params += [limit, offset]
    return repo.q(sql, params)


def ethnic_options():
    return [r["ethnicity"] for r in repo.q(
        "SELECT DISTINCT ethnicity FROM asset_registry ORDER BY ethnicity")]
