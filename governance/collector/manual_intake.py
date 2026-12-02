# -*- coding: utf-8 -*-
"""
人工采集素材补充入库（manual intake）
============================================================
把「已经人工采集好、放在本地目录的素材」送进治理流水线，走
采集区 → 规则+AI核验 → 人工终裁 → 归档入库，而不是绕过审查直写正式区。

★ 历史数据零改动（本模块最重要的约束）：
  1. 幂等：原图路径(pattern_source.original_path) 或 内容SHA-256 已入库 → 跳过；
     已在采集区(crawl_item)的 → 跳过。绝不重复建、绝不覆盖历史 2,889 条。
  2. 只追加：归档仍走 archiver.archive_bundle 的 MAX(id)+1，序号只增不位移。
  3. 不编造：文化寓意/产地/权属留空待核验；只从目录名与来源清单取真实存在的字段。

素材形态（本地图片目录 + 可选来源清单 TSV）：
  <根目录>/<民族>/<图片文件>
  <根目录>/<民族>/素材来源清单.tsv   列：序号 民族 关键词 图片文件名 图片URL 来源URL
无清单的民族目录也可导入：来源URL 留空 → R5/R3 会在核验阶段如实标记，
进人工队列由人判断，不会谎报有授权。

CLI：
  python -m governance.collector.manual_intake --source "D:/新建文件夹/Pattern Library" --plan
  python -m governance.collector.manual_intake --source "D:/新建文件夹/Pattern Library" --apply \
      --ethnics 白族 瑶族 --limit 50 --operator 张三
"""
import argparse
import csv
import hashlib
import json
import os
import sys
from pathlib import Path

from .. import repo, models
from ..errors import ValidationError

IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff")
MANUAL_SOURCE_CODE = "manual_intake"   # 人工采集专用源站编码


def _sha256_file(path, chunk=1 << 20):
    h = hashlib.sha256()
    with open(path, "rb") as fp:
        for block in iter(lambda: fp.read(chunk), b""):
            h.update(block)
    return h.hexdigest()


def load_source_index(tsv_path):
    """读素材来源清单.tsv → {图片文件名: {关键词, 图片URL, 来源URL}}。"""
    idx = {}
    if not os.path.exists(tsv_path):
        return idx
    with open(tsv_path, "r", encoding="utf-8-sig", newline="") as fp:
        reader = csv.DictReader(fp, delimiter="\t")
        for row in reader:
            name = (row.get("图片文件名") or "").strip()
            if not name:
                continue
            idx[name] = {
                "keyword": (row.get("关键词") or "").strip(),
                "image_url": (row.get("图片URL") or "").strip(),
                "source_url": (row.get("来源URL") or "").strip(),
                "ethnicity": (row.get("民族") or "").strip(),
            }
    return idx


def _already_in_formal(rel_path, checksum):
    """查正式区是否已入库：按原图相对路径或内容SHA-256。"""
    row = repo.q1("SELECT pattern_id FROM pattern_source "
                  "WHERE original_path=? OR original_checksum=? LIMIT 1",
                  (rel_path, checksum))
    return int(row["pattern_id"]) if row else None


def _already_in_pipeline(abs_path):
    """查采集区是否已有（normalized_json 里的 original_path）。"""
    import hashlib
    url_hash = hashlib.sha256(abs_path.encode("utf-8")).hexdigest()
    row = repo.q1("SELECT item_id FROM crawl_item WHERE source_id=? AND url_hash=?",
                  (_manual_source_id(), url_hash))
    return int(row["item_id"]) if row else None


def _manual_source_id():
    """确保存在人工采集专用源站，返回其 id。"""
    row = repo.get_source(code=MANUAL_SOURCE_CODE)
    if row:
        return int(row["source_id"])
    return repo.upsert_source({
        "code": MANUAL_SOURCE_CODE, "name": "人工采集补充（本地素材）",
        "base_url": "local://manual-intake", "level": "L3",
        "license_type": "limited",   # 人工素材授权默认待核，清单有来源URL再由人确认
        "license_note": "",
        "robots_url": "", "robots_snapshot": "", "robots_hash": "",
        "robots_checked_at": "", "robots_allowed": 1,
        "interval_min": 0, "interval_max": 0, "daily_quota": 0,
        "field_map_json": "{}", "enabled": 1, "disabled_reason": "",
        "created_at": models.now(), "updated_at": models.now(),
    })


def scan(source_root, ethinics=None, limit=None):
    """扫描目录，返回每条素材的候选 dict（不含已入库的）。"""
    root = Path(source_root)
    if not root.exists() or not root.is_dir():
        raise ValidationError("素材目录不存在：%s" % source_root)
    candidates, skipped = [], []
    ethnic_dirs = sorted([d for d in root.iterdir() if d.is_dir()])
    if ethinics:
        ethnic_dirs = [d for d in ethnic_dirs if d.name in ethinics]
    count = 0
    for edir in ethnic_dirs:
        ethnic = edir.name
        tsv_idx = load_source_index(edir / "素材来源清单.tsv")
        for img in sorted(edir.iterdir()):
            if not img.is_file() or img.suffix.lower() not in IMAGE_EXTS:
                continue
            if limit and count >= limit:
                break
            rel = "%s/%s" % (ethnic, img.name)
            checksum = _sha256_file(img)
            # ★ 幂等保护：已入库 / 已在流水线 → 跳过，绝不覆盖历史
            pid = _already_in_formal(rel, checksum)
            if pid:
                skipped.append({"file": rel, "reason": "已入库", "pattern_id": pid})
                continue
            if _already_in_pipeline(str(img.resolve())):
                skipped.append({"file": rel, "reason": "已在采集区"})
                continue
            meta = tsv_idx.get(img.name, {})
            candidates.append({
                "abs_path": str(img.resolve()),
                "original_path": rel,
                "original_name": img.name,
                "checksum": checksum,
                "ethnicity": meta.get("ethnicity") or ethnic,
                "keyword": meta.get("keyword") or Path(img.name).stem,
                "source_url": meta.get("source_url", ""),
                "image_url": meta.get("image_url", ""),
                "has_manifest": bool(meta),
            })
            count += 1
        if limit and count >= limit:
            break
    return {"root": str(root), "candidates": candidates, "skipped": skipped}


def _build_normalized(c):
    """候选 → normalized_json（只放真实字段，不编造文化寓意/产地/权属）。"""
    name = c["keyword"] or Path(c["original_name"]).stem
    norm = {
        "name": name,
        "ethnicity": c["ethnicity"],
        "category": "",          # 人工素材不确定分类，留空待核验
        "craft": "",
        "region": "",
        "description": "人工采集素材。原始文件：%s。文化释义、产地及权利人待人工核验。"
                       % c["original_name"],
        "image": c["abs_path"],  # 本地原图绝对路径，归档时才转公开路径
        "source_url": c["source_url"],
        "source_image_url": c["image_url"],
        "license_type": "limited" if not c["has_manifest"] else "public",
        # limited 无授权凭据 → R5 会如实降级，进人工
        "license_note": "",
        "intake": "manual",
        "original_path": c["original_path"],
        "original_checksum": c["checksum"],
        "snapshot_hash": c["checksum"],
    }
    # 人工素材清单里也可能带联系人/电话/带 token 的来源 URL：入库前统一脱敏。
    from . import desensitize
    return desensitize.sanitize_mapping(norm)


def intake(source_root, ethinics=None, limit=None, operator="manual", apply=False):
    """把本地已采集素材送入采集区（status=parsed，等核验）。"""
    result = scan(source_root, ethinics, limit)
    if not apply:
        result["mode"] = "plan"
        result["would_intake"] = len(result["candidates"])
        return result
    sid = _manual_source_id()
    added, failed = 0, []
    for c in result["candidates"]:
        try:
            import hashlib
            url_hash = hashlib.sha256(c["abs_path"].encode("utf-8")).hexdigest()
            existing = repo.get_item(sid, url_hash, 1)
            if existing:
                continue
            content_hash = c["checksum"]
            prev = repo.q1("SELECT MAX(version) v FROM crawl_item WHERE source_id=? AND url_hash=?",
                           (sid, url_hash))
            version = int((prev or {}).get("v") or 0) + 1
            item_id = repo.insert_item({
                "source_id": sid, "task_id": 0, "url": c["abs_path"],
                "url_hash": url_hash, "version": version, "content_hash": content_hash,
                "status": models.STATUS["PARSED"], "fail_reason": "",
                "normalized_json": json.dumps(_build_normalized(c), ensure_ascii=False),
                "raw_snapshot_id": 0, "collected_at": models.now(),
                "created_at": models.now(),
            })
            repo.add_record({
                "item_id": item_id, "stage": "rule",
                "decision": "manual_intake", "score": 0,
                "detail_json": json.dumps({"operator": operator, "original_path": c["original_path"]},
                                          ensure_ascii=False),
                "operator": operator, "created_at": models.now(),
            })
            added += 1
        except Exception as exc:  # noqa: BLE001
            failed.append({"file": c["original_path"], "error": str(exc)})
    result.update({"mode": "apply", "intaked": added, "failed": failed,
                   "skipped_count": len(result["skipped"])})
    return result


def summary():
    """人工采集补充通道当前状态。"""
    sid = _manual_source_id()
    by_status = {r["status"]: r["n"] for r in repo.q(
        "SELECT status, COUNT(*) n FROM crawl_item WHERE source_id=? GROUP BY status", (sid,))}
    return {"source_id": sid, "source_code": MANUAL_SOURCE_CODE,
            "items_by_status": by_status,
            "formal_records": repo.q1(
                "SELECT COUNT(*) n FROM pattern_source ps JOIN pattern p ON p.id=ps.pattern_id "
                "WHERE ps.source_url LIKE 'http%' AND p.data_collection_code LIKE 'SQN-%'")["n"]}


def main(argv=None):
    ap = argparse.ArgumentParser(description="人工采集素材补充入库（走治理流水线）")
    ap.add_argument("--source", help="本地素材根目录（下含民族子目录）；--summary 时可省略")
    ap.add_argument("--ethnics", nargs="*", help="只导入指定民族目录")
    ap.add_argument("--limit", type=int, help="最多导入条数")
    ap.add_argument("--operator", default="manual", help="操作人")
    ap.add_argument("--apply", action="store_true", help="实际写入（默认只预演）")
    ap.add_argument("--summary", action="store_true", help="查看通道状态")
    args = ap.parse_args(argv)
    if args.summary:
        print(json.dumps(summary(), ensure_ascii=False, indent=2))
        return
    if not args.source:
        ap.error("缺少 --source（或加 --summary 查看通道状态）")
    r = intake(args.source, args.ethnics, args.limit, args.operator, args.apply)
    if r["mode"] == "plan":
        print("[preflight] 可导入 %d 条，跳过 %d 条（已入库/重复）"
              % (r["would_intake"], len(r["skipped"])))
        for c in r["candidates"][:10]:
            print("  + %-24s %-8s %s" % (c["original_path"], c["ethnicity"],
                                        c["source_url"] or "(无来源URL)"))
    else:
        print("[apply] 送入采集区 %d 条，跳过 %d 条，失败 %d 条"
              % (r["intaked"], r["skipped_count"], len(r["failed"])))


if __name__ == "__main__":
    main()
