#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
把 frontend/public/pages/index.html 同步成根目录的 index.html（部署版）。

为什么需要它：
    根目录 index.html 是阿里云部署的入口（web root = 项目根）。
    但页面里的静态资源（js/ jpg/ pattern-img/ ai-img/ resource/）实际位于
    frontend/public/pages/ 下，直接复制过去会导致浏览器按 ./js/xxx.js 去根目录找，
    全部 404。所以同步时要把这些相对路径改写成带 frontend/public/pages/ 前缀。

    ★ 原始的 frontend/public/pages/index.html 一字不改 —— 本地开发仍用它。

改完前端后跑一次：python3 deploy/sync_index.py
"""
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "frontend", "public", "pages", "index.html")
DST = os.path.join(ROOT, "index.html")

PREFIX = "frontend/public/pages/"
RES_DIRS = ("jpg", "js", "css", "resource", "pattern-img", "ai-img")

# 同级 HTML 页面（部署版需要加 PREFIX 前缀才能访问到）
HTML_PAGES = ("user-agreement.html",)


def transform(html):
    # 1) 去掉可能存在的 base（避免与前缀方案叠加）
    html = re.sub(r"\s*<base[^>]*>", "", html, flags=re.I)

    # 2) HTML 属性里的静态资源：加前缀
    def fix_attr(m):
        attr, q, path = m.group(1), m.group(2), m.group(3)
        if path.startswith(("http", "//", "data:", "#")) or "${" in path:
            return m.group(0)
        if path.startswith("/"):
            return m.group(0)
        p = path[2:] if path.startswith("./") else path
        for d in RES_DIRS:
            if p.startswith(d + "/"):
                return "%s=%s%s%s%s" % (attr, q, PREFIX, p, q)
        return m.group(0)

    html = re.sub(r'(src|href)=(["\'])([^"\']{2,200})\2', fix_attr, html)

    # 3) importmap 的 "three"：必须以 ./ 开头，否则浏览器判为 Bare specifier 直接忽略
    #    （实测报错：Ignored an import map value of "three": Bare specifier）
    html = re.sub(
        r'("three"\s*:\s*)(["\'])([^"\']+)\2',
        lambda m: m.group(1) + m.group(2) + "./" + PREFIX + "js/three.module.js" + m.group(2),
        html,
    )

    # 4) JS 数组/对象里的裸路径字符串（如 "jpg/1111.jpg"）
    for d in RES_DIRS:
        html = re.sub(
            r'(["\'])(%s/[^"\']{1,120}\.(?:jpg|png|mp4|js|mjs|webp|gif|svg))\1' % re.escape(d),
            lambda m, d=d: m.group(1) + PREFIX + m.group(2) + m.group(1),
            html,
        )

    # 5) 模板字符串 / 单引号里的 ./ 前缀
    html = html.replace("`./pattern-img/", "`" + PREFIX + "pattern-img/")
    html = html.replace("'./pattern-img/", "'" + PREFIX + "pattern-img/")
    html = html.replace("'./ai-img/", "'" + PREFIX + "ai-img/")

    # 6) 同级 HTML 页面（如《用户协议》user-agreement.html）
    #    ★ 部署版的 index.html 在项目根，页面本体在 frontend/public/pages/，
    #      所以相对链接必须加 PREFIX 前缀，否则浏览器会去根目录找
    #      /user-agreement.html → 404。
    #    这些 HTML 页面本身不会被复制到根目录（只有 index.html 会），
    #    所以链接指向 PREFIX 下的位置。
    for _page in HTML_PAGES:
        html = html.replace('href="./%s"' % _page,
                            'href="%s%s"' % (PREFIX, _page))

    return html


def main():
    if not os.path.isfile(SRC):
        print("[错误] 找不到源文件:", SRC)
        return 1
    with open(SRC, encoding="utf-8") as f:
        html = f.read()
    out = transform(html)
    with open(DST, "w", encoding="utf-8", newline="\n") as f:
        f.write(out)

    # 自检：不允许有漏改写的相对引用
    leftover = 0
    for i, line in enumerate(out.split("\n"), 1):
        for d in RES_DIRS:
            if re.search(r'(src|href)=["\'](\./)?%s/' % d, line):
                print("  [警告] L%d 未加前缀: %s" % (i, line.strip()[:100]))
                leftover += 1
    if leftover:
        print("[失败] 有 %d 处相对引用未改写，请检查上面的提示" % leftover)
        return 1

    print("[OK] 已生成 %s（%d 字节），静态资源路径全部带前缀" % (DST, os.path.getsize(DST)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
