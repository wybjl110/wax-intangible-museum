# -*- coding: utf-8 -*-
"""
纹样向量化（CLIP 编码器）
============================================================
★ 为什么必须用 chinese-clip 而不是原版 CLIP：
    原版 CLIP（openai/clip-vit-base-patch32）的文本塔是在英文语料上训练的，
    对中文的语义理解接近于零 —— 搜「蝴蝶」匹配不到「蝶护花菱」。
    chinese-clip（OFA-Sys/Chinese-CLIP）用中文语料训练，输出 512 维，
    与本项目的 512 维设计正好对上。

★ 包名与 API（实测踩坑，别改错）：
    pip install cn_clip          ← 不是 chinese-clip，PyPI 上没有那个名字
    from cn_clip.clip import load_from_name, tokenize
    cn_clip 顶层 __init__.py 是空的，load 不在顶层
    模型名是 "ViT-B-16"（不是 "chinese-clip-vit-base-patch16"）
    load_from_name(name, device=..., download_root=..., use_modelscope=True)
      → use_modelscope=True 走 ModelScope（国内可下，HuggingFace 常被重置）
    Windows 上装 cn_clip 会卡在 lmdb 源码编译：
      pip install lmdb --only-binary=:all:                        ← 先装预编译 wheel
      pip install cn_clip --no-deps --no-build-isolation          ← 再跳过依赖
    torch 用 CPU 版即可：
      pip install torch torchvision --index-url https://download.pytorch.org/whl/cpu

★ 关键取舍：编码器是**可选依赖**，不是硬依赖
    · 模型没装 / 权重下不下来 / 显存不够 → 向量检索整个不可用
    · 此时检索必须自动降级到 db.search 的 LIKE 路径，功能不中断
    · 向量化是**离线任务**：一次性把全库纹样编码入库（初版 709 条，
      接入 Pattern Library 后 2,889 条），线上只做「查询侧编码」
      （1 张图 / 1 句文本），不是每次请求都全量重编码

编码方式
------------------------------------------------------------
    文本 → tokenize → encode_text → 512 维向量
    图像 → image_transform 预处理 → encode_image → 512 维向量
    两者统一做 L2 归一化 → 余弦相似度
"""
import os
import sys
import json
import threading

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import db.store as store  # noqa: E402

# cn_clip 里的模型名（ViT-B-16 / ViT-L-14 / RN50 …）
MODEL_NAME = os.getenv("EMBED_MODEL", "ViT-B-16")
# 权重下载目录（本地已有权重时最快；部署时建议提前下好）
DOWNLOAD_ROOT = os.getenv("CLIP_DOWNLOAD_ROOT",
                          os.path.join(BASE_DIR, "db", "models"))
# 本地已有 clip_cn_vit-b-16.pt 权重时默认直接读本地，避免启动依赖 ModelScope。
# 需要首次下载权重时显式设 CLIP_USE_MODELSCOPE=1。
USE_MODELSCOPE = (os.getenv("CLIP_USE_MODELSCOPE", "0") == "1")
BATCH_SIZE = int(os.getenv("EMBED_BATCH", "16"))
DEVICE = os.getenv("EMBED_DEVICE", "cpu")          # cpu / cuda


class _Encoder:
    """
    CLIP 编码器。惰性加载 + 线程安全。

    加载失败不抛异常，只把 self.available 置 False 并记下原因 ——
    调用方据此走 LIKE 兜底。**绝不让「模型没装」变成 500。**
    """
    def __init__(self):
        self._lock = threading.Lock()
        self._model = None
        self._preprocess = None
        self.available = False
        self.reason = ""
        self.dim = 0

    def ensure(self):
        """确保模型已加载。返回是否可用。"""
        if self.available:
            return True
        with self._lock:
            if self.available:
                return True
            try:
                self._load()
                self.available = True
                self.reason = ""
            except Exception as exc:               # noqa: BLE001
                self.available = False
                self.reason = "%s: %s" % (type(exc).__name__, exc)
                print("[embed] 编码器不可用，检索将降级为关键词匹配：%s" % self.reason)
            return self.available

    def _load(self):
        try:
            from cn_clip.clip import load_from_name
        except ImportError as exc:
            raise RuntimeError(
                "cn_clip 不可用：%s。请安装 cn_clip 及 six/timm/lmdb/torch/transformers；"
                "不装也不影响服务，只是无法做向量检索" % exc)
        model, preprocess = load_from_name(
            MODEL_NAME, device=DEVICE, download_root=DOWNLOAD_ROOT,
            use_modelscope=USE_MODELSCOPE)
        model.eval()
        self._model = model
        self._preprocess = preprocess
        try:
            self.dim = int(model.text_projection.shape[-1])
        except Exception:
            self.dim = 512

    # ---------- 编码 ----------
    def encode_text(self, text):
        """文本 → 归一化的 float32 向量。"""
        v = self.encode_texts([text])
        return None if v is None else v[0]

    def encode_texts(self, texts):
        """批量文本 → (N, dim) 归一化 float32 矩阵。"""
        if not self.ensure() or not texts:
            return None
        import torch
        import numpy as np
        from cn_clip.clip import tokenize
        out = []
        with torch.no_grad():
            for i in range(0, len(texts), BATCH_SIZE):
                chunk = [str(t) for t in texts[i:i + BATCH_SIZE]]
                tokens = tokenize(chunk).to(DEVICE)
                feats = self._model.encode_text(tokens)
                if isinstance(feats, (list, tuple)):
                    feats = feats[0]
                feats = feats / feats.norm(dim=-1, keepdim=True)
                out.append(feats.cpu().numpy().astype("float32"))
        return np.vstack(out)

    def encode_image(self, image_path):
        """图像路径 → 归一化的 float32 向量。"""
        if not self.ensure():
            return None
        import torch
        from PIL import Image
        try:
            with Image.open(image_path) as im:
                im = im.convert("RGB")
                inputs = self._preprocess(im).unsqueeze(0).to(DEVICE)
                with torch.no_grad():
                    feats = self._model.encode_image(inputs)
                    if isinstance(feats, (list, tuple)):
                        feats = feats[0]
                    feats = feats / feats.norm(dim=-1, keepdim=True)
        except Exception as exc:                   # noqa: BLE001
            print("[embed] 图像编码失败 %s：%s" % (image_path, exc))
            return None
        return feats[0].cpu().numpy().astype("float32")

    def status(self):
        self.ensure()
        return {
            "available": self.available,
            "model": MODEL_NAME,
            "dim": self.dim,
            "device": DEVICE,
            "reason": self.reason,
        }


ENCODER = _Encoder()


# ============================================================
# 离线向量化：把纹样的文本信息批量编码入库
# ============================================================
def _compose_text(row):
    """把纹样记录拼成一段用于编码的文本。

    ★ 文本内容决定语义检索的质量。这里刻意包含：
      名称 + 特征标签 + 分类 + 民族 + 工艺 + 配色 + 构图描述 + 寓意
    寓意也放进来：它含「蝴蝶妈妈」这类关键词，
    能让搜「蝴蝶」命中图腾纹而不只是动物纹。
    """
    parts = [
        row.get("name") or "",
        row.get("features") or "",
        row.get("category") or "",
        row.get("ethnicity") or "",
        row.get("craft") or "",
        row.get("color") or "",
        row.get("description") or "",
        row.get("meaning") or "",
    ]
    return "，".join(p for p in parts if p)


def build_text_vectors(limit=0, rebuild=False, display_only=False):
    """
    把纹样的文本信息编码成向量入库。

    ★ display_only=True 时只编码「深度录入」的可见纹样（display!=0，48 条）——
      这批才是用户在纹样库里能搜到的。默认 False（全量 709 条），
      因为 AI 版样库也要用向量做版样锚点匹配。

    返回 (成功数, 失败数)。
    """
    if not ENCODER.ensure():
        print("[embed] 编码器不可用，跳过文本向量化")
        return 0, 0

    if rebuild:
        store.execute("DELETE FROM pattern_embedding WHERE model=?", (MODEL_NAME,))

    sql = "SELECT * FROM pattern"
    if display_only:
        sql += " WHERE display != 0"
    sql += " ORDER BY id"
    rows = store.q(sql)
    if limit:
        rows = rows[:int(limit)]
    if not rows:
        print("[embed] 没有待编码的纹样")
        return 0, 0

    print("[embed] 开始文本向量化：%d 条（模型 %s，设备 %s）"
          % (len(rows), MODEL_NAME, DEVICE))
    ok, fail = 0, 0
    for i in range(0, len(rows), BATCH_SIZE):
        chunk = rows[i:i + BATCH_SIZE]
        texts = [_compose_text(r) for r in chunk]
        try:
            vecs = ENCODER.encode_texts(texts)
        except Exception as exc:                   # noqa: BLE001
            print("[embed] 批量编码异常 id=%s：%s" % (chunk[0]["id"], exc))
            fail += len(chunk)
            continue
        if vecs is None:
            fail += len(chunk)
            continue
        for r, v in zip(chunk, vecs):
            store.save_embedding(r["id"], MODEL_NAME, v)
            ok += 1
        done = i + len(chunk)
        if done % 50 == 0 or done == len(rows):
            print("  已处理 %d/%d" % (done, len(rows)))
    return ok, fail


def build_image_vectors(image_map, rebuild=False):
    """
    把纹样图编码入库。

    image_map: {pattern_id: 图片绝对路径}
    只有能拿到图的纹样才有图像向量。

    ⚠️ 重要：图像向量与文本向量**不在同一个语义空间**，
       不能混在一起做一次 FAISS 检索 —— 图像向量只能用于「以图搜图」，
       文本向量用于「以文搜纹」。
       所以这里用不同的 model 标识分开存，检索时按用途选集合。
    """
    if not ENCODER.ensure():
        print("[embed] 编码器不可用，跳过图像向量化")
        return 0, 0
    img_model = MODEL_NAME + "-image"
    if rebuild:
        store.execute("DELETE FROM pattern_embedding WHERE model=?", (img_model,))
    ok, fail = 0, 0
    for pid, path in image_map.items():
        if not os.path.exists(path):
            fail += 1
            continue
        vec = ENCODER.encode_image(path)
        if vec is None:
            fail += 1
            continue
        store.save_embedding(pid, img_model, vec)
        ok += 1
    return ok, fail


def coverage_report():
    """
    向量覆盖率报告：文本向量 / 图像向量各覆盖多少条。

    ★ 口径说明（分母一律实时取库，不写死；初版 709/48，接入后 2,889/2,228）：
      textCoverage  —— 文本向量 / 全库条数。
        文本向量按全量编码（AI 版样库也要用向量做锚点匹配），
        新导入记录用 import_pattern_library.py --vectors-only 补齐后才回到 100%。
      imageCoverage —— 图像向量 / 全库条数。
      imageCoverageVisible —— 图像向量中**可见纹样**的条数 / 可见纹样总数。
        这才是「用户在纹样库里用图片能搜到多少条」的真实答案。
        ⚠️ 别拿图像向量总数除以可见数：图像向量里可能有 display=0 的纹样，
           那个比值会超过 100%（初版实测 65/48 = 135%，荒谬）。

    两个语义空间各有各的覆盖率，别混算。
    """
    total = store.count_patterns()
    visible = store.count_patterns(display_only=True)
    text_n = store.embedding_count(MODEL_NAME)
    img_n = store.embedding_count(MODEL_NAME + "-image")
    img_visible_n = store.q1(
        "SELECT COUNT(*) AS n FROM pattern_embedding e "
        "JOIN pattern p ON p.id = e.pattern_id "
        "WHERE e.model=? AND p.display != 0", (MODEL_NAME + "-image",))["n"]
    return {
        "patterns": total,
        "patternsVisible": visible,
        "textVectors": text_n,
        "imageVectors": img_n,
        "imageVectorsVisible": img_visible_n,
        "textCoverage": "%.1f%%" % (100.0 * text_n / max(total, 1)),
        "imageCoverage": "%.1f%%" % (100.0 * img_n / max(total, 1)),
        "imageCoverageVisible": "%.1f%%" % (100.0 * img_visible_n / max(visible, 1)),
    }


def selftest():
    ok, fail = 0, 0

    def ck(label, cond):
        nonlocal ok, fail
        if cond:
            ok += 1
        else:
            fail += 1
            print("  FAIL: %s" % label)

    store.init_db()
    st = ENCODER.status()
    ck("状态可读（available 字段存在）", "available" in st)
    ck("模型标识正确", st["model"] == MODEL_NAME)
    if st["available"]:
        ck("编码器可用时 dim=512", st["dim"] == 512)
        v = ENCODER.encode_text("蝴蝶纹样")
        ck("文本编码返回向量", v is not None and len(v) == 512)
        ck("向量已归一化", v is not None and abs(float((v * v).sum()) - 1.0) < 1e-3)
    else:
        # 编码器不可用是允许的状态（没装 cn_clip），
        # 关键是要有明确原因，且检索能降级
        ck("不可用时给出原因", bool(st["reason"]))
        print("  （编码器不可用，跳过编码断言：%s）" % st["reason"])

    rep = coverage_report()
    ck("覆盖率报告字段齐全",
       all(k in rep for k in ("patterns", "patternsVisible", "textVectors", "imageVectors")))
    print("  覆盖率：%s" % json.dumps(rep, ensure_ascii=False))

    print("向量化自检：%d 通过 / %d 失败" % (ok, fail))
    return ok, fail


if __name__ == "__main__":
    ok, fail = selftest()
    raise SystemExit(1 if fail else 0)
