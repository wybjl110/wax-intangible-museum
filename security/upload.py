# -*- coding: utf-8 -*-
"""
文件上传安全
============================================================
★ 改造前的漏洞（pattern_search.py 的 /api/search/image）
    1. 只按扩展名判断类型 —— 改个后缀就能传任意文件
    2. 不校验文件真实内容 —— 传 .jpg 的 webshell 照样收
    3. 不用原始文件名（这点是对的）但没做**魔数嗅探**
    4. 解码失败不报错 —— 传非图片会静默走空向量
    5. 上传的文件落在 static/ 下，虽然没挂路由，但**没有清理机制**时
       会一直堆积（磁盘占用 + 隐私）

★ 本模块的防护（按攻击顺序逐层挡）
    1. **大小限制** —— 请求体与文件分别设限
    2. **扩展名白名单** —— 只允许明确的图片类型
    3. ★ **魔数嗅探** —— 读文件头判断真实类型，与扩展名交叉验证
       （改后缀骗不过这一关）
    4. ★ **真实解码验证** —— 用 Pillow 真的解一遍，
       解不出来就不是图片（这同时挡住了「polyglot」文件）
    5. **图片属性检查** —— 尺寸上限、像素数上限（防解压炸弹）
    6. **重编码落盘** —— 不存原文件，用 Pillow 解码后重新编码成 PNG。
       ★ 这一步最彻底：不管原文件里藏了什么，落盘的只有纯像素。
    7. **随机文件名 + 路径隔离** —— 不含原始名，不可预测
    8. **不放在静态目录** —— 上传文件在 static/ 之外，不通过 URL 可访问
    9. **过期清理** —— 定期删除

★ 为什么第 6 步（重编码）最重要
    即使前面的嗅探被绕过（攻击者构造出同时是合法 JPEG 和合法脚本的文件），
    重编码后落盘的也只有解码出来的像素 —— 脚本部分直接消失。
"""
import os
import io
import time
import uuid

# 允许的图片类型：扩展名 → (魔数前缀集合, Pillow 格式)
ALLOWED_TYPES = {
    ".jpg":  (b"\xff\xd8\xff", "JPEG"),
    ".jpeg": (b"\xff\xd8\xff", "JPEG"),
    ".png":  (b"\x89PNG\r\n\x1a\n", "PNG"),
    ".webp": (b"RIFF", "WEBP"),          # RIFF....WEBP，魔数要再确认后 8 字节
    ".bmp":  (b"BM", "BMP"),
    ".gif":  (b"GIF8", "GIF"),
}

# 安全默认值
MAX_UPLOAD_BYTES = 12 * 1024 * 1024      # 12 MB
MAX_IMAGE_PIXELS = 40_000_000            # 4000 万像素（约 8000×5000）
MAX_DIMENSION = 12000                    # 单边最大像素
MIN_DIMENSION = 8                        # 小于这个尺寸多半不是有效图片


class UploadError(Exception):
    """上传校验失败。"""

    def __init__(self, message, code=400):
        super().__init__(message)
        self.message = message
        self.code = code


def _sniff(blob):
    """
    读文件头判断真实类型。

    返回 (扩展名集合, 说明) 或 (None, 原因)
    """
    if not blob:
        return None, "文件为空"
    for ext, (magic, _fmt) in ALLOWED_TYPES.items():
        if ext == ".webp":
            # WebP: RIFF....WEBP（偏移 8）
            if blob[:4] == b"RIFF" and blob[8:12] == b"WEBP":
                return {".webp"}, "webp"
            continue
        if blob.startswith(magic):
            return {ext}, ext.lstrip(".")
    return None, "文件内容不是受支持的图片格式"


def validate_image(blob, filename="", max_bytes=MAX_UPLOAD_BYTES):
    """
    校验上传的图片。

    返回 (安全文件名后缀, Pillow 格式, 宽, 高)

    抛 UploadError 说明为什么不合格。
    """
    if not blob:
        raise UploadError("上传文件为空")
    if len(blob) > max_bytes:
        raise UploadError("文件超过 %d MB" % (max_bytes // 1024 // 1024), 413)

    # ① 扩展名白名单
    ext = os.path.splitext(filename or "")[1].lower()
    if ext and ext not in ALLOWED_TYPES:
        raise UploadError("不支持的文件类型（仅允许 %s）"
                          % "/".join(sorted(set(ALLOWED_TYPES.keys()))))
    if not ext:
        raise UploadError("缺少文件扩展名")

    # ② 魔数嗅探（★ 改后缀骗不过这一关）
    sniffed, info = _sniff(blob[:32])
    if not sniffed:
        raise UploadError("文件内容不是有效的图片（可能改了扩展名）")
    if ext not in sniffed:
        # 扩展名与真实类型不符 → 拒绝（不"以内容为准"放行，
        # 因为那等于承认文件名可以乱写）
        raise UploadError("文件扩展名与实际内容不符（声明 %s，实际 %s）"
                          % (ext, info))

    # ③ 真实解码验证 + 尺寸检查
    try:
        from PIL import Image
    except ImportError:
        # 没装 Pillow 就只做魔数校验（降级但不失效）
        return ext, "AUTO", 0, 0

    try:
        with Image.open(io.BytesIO(blob)) as im:
            im.verify()                      # verify：只读头，检测结构损坏
        with Image.open(io.BytesIO(blob)) as im:
            fmt = im.format
            width, height = im.size
    except Exception as exc:                # noqa: BLE001
        raise UploadError("图片无法解码（文件可能已损坏或不是真图片）")

    if width < MIN_DIMENSION or height < MIN_DIMENSION:
        raise UploadError("图片尺寸过小（%dx%d）" % (width, height))
    if width > MAX_DIMENSION or height > MAX_DIMENSION:
        raise UploadError("图片单边超过 %d 像素" % MAX_DIMENSION)
    if width * height > MAX_IMAGE_PIXELS:
        raise UploadError("图片总像素超过 %d 万" % (MAX_IMAGE_PIXELS // 10000))

    return ext, fmt, width, height


def reencode_as_png(blob):
    """
    把图片解码后**重新编码为 PNG**。

    ★ 这是最彻底的一步：落盘的文件只含解码后的像素，
      原始字节里的任何附加内容（脚本、隐藏数据）全部消失。
      PNG 是无损的，纹样图不损失画质。

    返回 PNG 字节流。
    """
    from PIL import Image
    with Image.open(io.BytesIO(blob)) as im:
        im.load()
        # 统一转成 RGB（去掉 alpha 通道的诡异组合），
        # 但保留原有模式信息就不强制转，避免改变观感
        if im.mode not in ("RGB", "RGBA", "L", "P"):
            im = im.convert("RGB")
        out = io.BytesIO()
        im.save(out, format="PNG", optimize=True)
        return out.getvalue()


def safe_save(blob, filename, target_dir, max_bytes=MAX_UPLOAD_BYTES,
              keep_png=True):
    """
    校验并安全落盘。

    返回 (保存路径, 元信息 dict)

    ★ 落盘的文件名 = 时间戳_随机串.png
      · 不含原始文件名（防路径穿越、防信息泄露）
      · 不可预测（防猜名下载）
      · 扩展名固定为 .png（因为存的是重编码后的 PNG）
    """
    os.makedirs(target_dir, exist_ok=True)
    ext, fmt, width, height = validate_image(blob, filename, max_bytes)
    if keep_png:
        data = reencode_as_png(blob)
        out_ext = ".png"
    else:
        data = blob
        out_ext = ext
    safe_name = "%d_%s%s" % (int(time.time()), uuid.uuid4().hex[:12], out_ext)
    path = os.path.join(target_dir, safe_name)
    # ★ 再确认一次：拼出来的路径必须在目标目录内
    real_dir = os.path.realpath(target_dir)
    real_path = os.path.realpath(path)
    if not real_path.startswith(real_dir + os.sep):
        raise UploadError("保存路径非法", 500)
    with open(path, "wb") as fp:
        fp.write(data)
    return path, {
        "originalName": os.path.basename(filename or "")[:200],
        "originalExt": ext,
        "detectedFormat": fmt,
        "width": width,
        "height": height,
        "bytes": len(data),
        "originalBytes": len(blob),
        "storedName": safe_name,
    }


def cleanup_dir(target_dir, max_age_seconds=6 * 3600, max_files=200):
    """
    清理上传临时目录。

    · 删除超过 max_age_seconds 的文件
    · 文件数超过 max_files 时，删最旧的
    ★ 这些是用户上传的内容（含用户上传的图片），
      不该长期留在服务器上 —— 既是磁盘问题也是隐私问题。

    返回删除的文件数。
    """
    if not os.path.isdir(target_dir):
        return 0
    now = time.time()
    removed = 0
    files = []
    # ★ max_age_seconds <= 0 表示"一律清除"，不能写成 `now - mtime > 0`：
    #   刚写盘的文件 mtime 可能因为文件系统时间戳精度（或时钟粒度）
    #   不早于 now，差值为 0 甚至为负，严格大于就删不掉 —— 于是
    #   「清空上传目录」偶发失效，自检时红时绿。这里把 0 的语义钉死。
    purge_all = max_age_seconds <= 0
    for name in os.listdir(target_dir):
        p = os.path.join(target_dir, name)
        if not os.path.isfile(p):
            continue
        try:
            mtime = os.path.getmtime(p)
        except OSError:
            continue
        files.append((mtime, p))
        if purge_all or (now - mtime > max_age_seconds):
            try:
                os.remove(p)
                removed += 1
            except OSError:
                pass
    # 数量超限 → 删最旧的
    files.sort()
    while len(files) > max_files:
        _mtime, p = files.pop(0)
        try:
            os.remove(p)
            removed += 1
        except OSError:
            pass
    return removed


def scan_upload_dir(target_dir):
    """扫描上传目录（体检用）：数量、总大小、最老文件年龄。"""
    if not os.path.isdir(target_dir):
        return {"exists": False, "count": 0, "totalBytes": 0, "oldestAgeHours": 0}
    now = time.time()
    count = 0
    total = 0
    oldest = 0
    for name in os.listdir(target_dir):
        p = os.path.join(target_dir, name)
        if not os.path.isfile(p):
            continue
        try:
            st = os.stat(p)
        except OSError:
            continue
        count += 1
        total += st.st_size
        oldest = max(oldest, now - st.st_mtime)
    return {
        "exists": True,
        "count": count,
        "totalBytes": total,
        "oldestAgeHours": round(oldest / 3600, 1),
    }
