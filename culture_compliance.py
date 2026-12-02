# -*- coding: utf-8 -*-
"""
文化合规检查（应用阶段最后一道闸）
============================================================
用户路线图里这一段是：

    需求 → 约束下的配色/载体生成 → **文化合规检查** → 输出方案

生成侧（`ai_studio` + `/api/generate-image`）早就跑得通，但一直没有这道闸：
生成出来的方案可以随便写「独家授权」「苗族纹样全部濒危」「参考《不存在的纹样》」，
而平台**没有依据**支撑这些说法。

★ 与治理流水线的 R1–R7 是两回事：
    R1–R7 管**采集入库**（来源可不可信、字段全不全、有没有 PII）；
    本模块管**对外表述**（说出去的话有没有据）。
  两套规则不共用，不要互相套。

★ 每条规则都必须能指到库内证据，做不到就降级为 `info` 而不是硬拦：
   «拦错了» 比 «没拦住» 更伤害传承人 —— 他们才是内容的作者。

规则
------------------------------------------------------------
    G1 纹样引用可核      引号里点名的纹样必须在库内找得到
    G2 民族归属一致      纹样归属民族与文中声称的民族一致
    G3 授权表述有据      「独家/买断/已登记」需要 copywrite_status=completed 支撑
    G4 濒危表述有据      声称的濒危率与库内该族濒危率一致；小样本不得称 100%
    G5 溯源表述有据      声称「可溯源」需要 pattern_source 有记录
    G6 术语来自词典      「XX纹」形态的词优先在 motif 词典/纹样名里找（只提示）
    G7 数字需有依据      合作品牌数/销量/收藏数等无库内依据（只提示）

响应格式与项目一致：{"code":200,"data":{"passed":bool,"findings":[...]}}

接口
------------------------------------------------------------
    POST /api/compliance/check   检查一段对外文案（可带 ethnic / patternId）
    GET  /api/compliance/rules   规则目录 + 每条规则当前用到的事实基线

★ 模块自带自检：`python culture_compliance.py`。
"""
import os
import re
import sys

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from flask import request, jsonify

import db.store as store
import security

# 小样本阈值：n < 5 的民族算「样本不足」，不许据此宣称「100% 濒危」。
# 库内 仫佬族 2/2 = 100%，但两条样本说明不了任何事。
MIN_SAMPLE = 5

# 授权表述：这些词一旦出现，就是在向客户承诺权利状态
LICENSE_STRICT = ("独家授权", "买断", "版权已登记", "已完成版权登记",
                  "正版授权", "已获授权", "排他授权", "授权期内独占")
# 「非独家授权」「不提供买断」这类否定句不该被拦 —— 中文里否定词紧贴在前面
_NEGATIONS = ("非", "不", "无", "未", "禁止", "不支持", "不可")

SOURCE_WORDS = ("可溯源", "有明确出处", "出处可查", "来源可查", "可追溯")
ENDANGER_WORDS = ("濒危", "濒临失传", "即将失传", "面临失传")
# 无依据数字的语境词（配合阿拉伯数字出现时提示要依据）
NUM_CLAIM_WORDS = ("合作品牌", "品牌合作", "合作机构", "销量", "收藏量",
                   "收藏人数", "用户数", "订单", "复购", "仅她会做", "独家技艺")

_RULES = [
    ("G1", "block", "纹样引用可核", "引号里点名的纹样必须能在库内找到"),
    ("G2", "block", "民族归属一致", "纹样的归属民族必须与文中声称的一致"),
    ("G3", "block", "授权表述有据", "「独家/买断/已登记」需 copywrite_status=completed 支撑"),
    ("G4", "block", "濒危表述有据", "濒危率必须与库内一致；样本 <5 不许称 100%"),
    ("G5", "warn", "溯源表述有据", "声称「可溯源」需有 pattern_source 记录"),
    ("G6", "info", "术语来自词典", "「XX纹」优先在 motif 词典/纹样名里找"),
    ("G7", "info", "数字需有依据", "合作数/销量等数字需给出出处"),
]
RULE_SEVERITY = {r[0]: r[1] for r in _RULES}

_QUOTE_RE = re.compile(r"[《「『]([^》」』]{2,24})[》」』]")
_NUM_PCT_RE = re.compile(r"(\d{1,3}(?:\.\d+)?)\s*%")
_DIGIT_RE = re.compile(r"\d")

_CACHE = {}


def _ctx(force=False):
    """一次性把判据装进内存。纹样名/民族/濒危/授权/溯源，全是只读聚合。"""
    if _CACHE.get("ready") and not force:
        return _CACHE
    names = {}
    for r in store.q("SELECT id, name, ethnicity FROM pattern "
                     "WHERE name IS NOT NULL AND name <> ''"):
        names[str(r["name"]).strip()] = {"id": int(r["id"]),
                                         "ethnicity": str(r["ethnicity"] or "")}
    eth = {}
    for r in store.q(
            "SELECT ethnicity, COUNT(*) AS n, "
            "SUM(CASE WHEN endangered<>'' AND endangered NOT IN ('否','0') "
            "THEN 1 ELSE 0 END) AS e FROM pattern "
            "WHERE ethnicity IS NOT NULL AND ethnicity<>'' GROUP BY ethnicity"):
        eth[str(r["ethnicity"])] = {"n": int(r["n"]), "endangered": int(r["e"] or 0)}
    cw = {}
    for r in store.q("SELECT id, name, copywrite_status FROM pattern"):
        cw[int(r["id"])] = str(r["copywrite_status"] or "")
    sourced = {int(r["pattern_id"]) for r in
               store.q("SELECT DISTINCT pattern_id FROM pattern_source")}
    motifs = {str(r["name"]) for r in store.q("SELECT name FROM motif")}
    _CACHE.update({"ready": True, "names": names, "eth": eth, "cw": cw,
                   "sourced": sourced, "motifs": motifs})
    return _CACHE


def clear_cache():
    _CACHE.clear()


def _finding(rule, message, evidence="", span="", severity=None):
    return {"rule": rule, "severity": severity or RULE_SEVERITY.get(rule, "info"),
            "title": dict((r[0], r[2]) for r in _RULES).get(rule, rule),
            "message": message, "evidence": evidence, "span": span}


def _negated(text, word):
    """这个词的每次出现是否都被否定词紧邻否定掉。

    ★ 「非独家授权」如果按关键词硬匹配会被拦——那是在惩罚一个**正确**的表述。
      中文否定词贴在词前 1~3 字内，用这个窗口判断足够。
    """
    start = 0
    seen = False
    while True:
        i = text.find(word, start)
        if i < 0:
            break
        seen = True
        head = text[max(0, i - 3):i]
        if not any(n in head for n in _NEGATIONS):
            return False            # 找到一次没被否定的 → 不算否定句
        start = i + len(word)
    return seen


def _claims(text, words):
    """返回没有被否定的断言词。"""
    return [w for w in words if w in text and not _negated(text, w)]


def _terms_before_wen(text):
    """抽出「XX纹」里的术语，去掉连接词、引号与前置动词。

    ★ 不能直接用 `([\u4e00-\u9fa5]{2,6})纹`：贪婪匹配会把「自创的玄鸟纹」
      整段吃掉；也会把「参考《四福纹》」抽成「参考四福纹」——引号和动词都粘进来了。
    """
    out = set()
    for m in re.finditer("纹", text):
        head = text[max(0, m.start() - 8):m.start()]
        # 引号、标点、空白一律当断点
        head = re.sub(r"[《「『》」』的和与及是之、，。；：\s（）()]", "|", head)
        tail = head.split("|")[-1]
        tail = re.sub(r"[^\u4e00-\u9fa5]", "", tail)
        # 去掉「参考/基于/源自/取材/采用/提取自/以…为」这类前置动词
        for v in ("参考", "基于", "源自", "取材于", "取材", "采用", "提取自",
                  "提取", "来自", "以", "为"):
            if tail.startswith(v) and len(tail) > len(v) + 1:
                tail = tail[len(v):]
        if 1 <= len(tail) <= 4:
            out.add(tail + "纹")
    return out


def _pct(n, d):
    return round(100.0 * n / d, 1) if d else 0.0


def check(text, ethnic="", pattern_id=None):
    """检查一段对外文案。返回 {passed, findings, facts}。

    passed = 没有任何 block 级问题；warn/info 不影响 passed，但会一并返回。
    """
    c = _ctx()
    t = str(text or "")
    ethnic = str(ethnic or "").strip()
    out = []

    # ---------- G1 纹样引用可核 ----------
    quoted = [q.strip() for q in _QUOTE_RE.findall(t)]
    hit_patterns = []
    for q in quoted:
        if q in c["names"]:
            hit_patterns.append((q, c["names"][q]))
            continue
        # 引号里的可能是纹样名的一部分（《四福纹》 vs 「四福纹(晋商)」）
        cand = [n for n in c["names"] if q in n]
        if cand:
            hit_patterns.append((cand[0], c["names"][cand[0]]))
            continue
        out.append(_finding(
            "G1", "引号里的「%s」在库内 %d 条纹样中查不到。若是自创名称，"
                  "请标明「自拟」；若引用真实纹样，请先把该纹样入库。"
                  % (q, len(c["names"])), "库内无此名称：%s" % q, q))

    # ---------- G2 民族归属一致 ----------
    eth_in_text = [e for e in c["eth"] if e in t]
    # 显式传入的 ethnic 也算「文中声称」
    if ethnic and ethnic not in eth_in_text:
        eth_in_text.append(ethnic)
    # ★ 一句话里并列提多个民族（「融合苗族与布依族」）时，归属不一致是**正常**的，
    #   不能当硬错拦掉。这种情况降级为 warn，让人自己看。
    multi_eth = len(eth_in_text) > 1
    sev2 = "warn" if multi_eth else None
    if pattern_id is not None:
        row = store.q1("SELECT name, ethnicity FROM pattern WHERE id=?",
                       (int(pattern_id),))
        if row:
            hit_patterns.append((str(row["name"]), {"id": int(pattern_id),
                                                    "ethnicity": str(row["ethnicity"] or "")}))
    for name, info in hit_patterns:
        tgt_eth = (info or {}).get("ethnicity") or ""
        if not tgt_eth:
            out.append(_finding("G2", "纹样「%s」的归属民族在库内为空，"
                               "此时不应对外声称它属于某个民族。" % name,
                                "pattern.ethnicity 为空", name, severity=sev2))
            continue
        wrong = [e for e in eth_in_text if e and e != tgt_eth]
        if wrong:
            out.append(_finding(
                "G2", "文中出现「%s」，但纹样「%s」在库内归属「%s」，不是「%s」。%s"
                      % ("、".join(wrong), name, tgt_eth, "、".join(wrong),
                         "（文中并列多个民族，若为融合设计请注明）" if multi_eth else ""),
                "pattern.ethnicity=%s" % tgt_eth, name, severity=sev2))

    # ---------- G3 授权表述有据 ----------
    claimed = _claims(t, LICENSE_STRICT)
    if claimed:
        # ★ 分两种情况，不能混：
        #   点名了纹样 → 只有该纹样的版权状态是 completed 才算有据；
        #   没点名     → 这是**平台级**承诺（"本套餐独家授权"），库里那 3 条 completed
        #                也支撑不了它，一律拦。曾经错用「全库有 completed 就放行」，
        #                结果「独家授权」四个字随便写都过。
        if hit_patterns:
            targets = [info["id"] for _n, info in hit_patterns]
            done = [pid for pid in targets if c["cw"].get(pid) == "completed"]
            ok = bool(done) and len(done) == len(targets)
            evidence = "点名纹样 %d 条，completed %d 条" % (len(targets), len(done))
        else:
            ok = False
            evidence = "未点名纹样 = 平台级承诺；全库 completed 仅 %d 条" % sum(
                1 for v in c["cw"].values() if v == "completed")
        if not ok:
            out.append(_finding(
                "G3", "文中出现「%s」；%s，平台拿不出凭据。"
                      "卖独家授权是无法履行的合同。" % ("、".join(claimed), evidence),
                evidence, "、".join(claimed)))

    # ---------- G4 濒危表述有据 ----------
    if any(w in t for w in ENDANGER_WORDS):
        pcts = [float(x) for x in _NUM_PCT_RE.findall(t)]
        full_claim = ("全部濒危" in t or "全族濒危" in t or "都已濒危" in t
                      or any(abs(p - 100.0) < 0.01 for p in pcts))
        for e in eth_in_text or []:
            fact = c["eth"].get(e)
            if not fact or not fact["n"]:
                continue
            real = _pct(fact["endangered"], fact["n"])
            if full_claim and fact["n"] < MIN_SAMPLE:
                out.append(_finding(
                    "G4", "「%s」在库内只有 %d 条纹样、其中 %d 条标为濒危（%.0f%%）。"
                          "样本不足 %d 条，不能据此说「100%% 濒危」——这是把抽样当成普查。"
                          % (e, fact["n"], fact["endangered"], real, MIN_SAMPLE),
                    "%d/%d" % (fact["endangered"], fact["n"]), e))
            elif full_claim and real < 99.9:
                out.append(_finding(
                    "G4", "文中称「%s」濒危（或 100%%），库内实际是 %d/%d = %.1f%%。"
                          % (e, fact["endangered"], fact["n"], real),
                    "%d/%d=%.1f%%" % (fact["endangered"], fact["n"], real), e))
            elif pcts and not full_claim:
                for p in pcts:
                    if abs(p - real) > 3.0:
                        # 「濒危率上升 20%」这类表述会被数字规则误抓，
                        # 所以数字与库内不符只算 warn，不硬拦。
                        out.append(_finding(
                            "G4", "文中给出的濒危率 %.1f%% 与库内「%s」的 %.1f%% 不一致。"
                                  % (p, e, real),
                            "%d/%d=%.1f%%" % (fact["endangered"], fact["n"], real), e,
                            severity="warn"))

    # ---------- G5 溯源表述有据 ----------
    if any(w in t for w in SOURCE_WORDS):
        targets = [info["id"] for _n, info in hit_patterns]
        if targets:
            missing = [pid for pid in targets if pid not in c["sourced"]]
            if missing:
                out.append(_finding(
                    "G5", "文称「可溯源」，但引用的 %d 条纹样里有 %d 条没有 "
                          "pattern_source 记录。" % (len(targets), len(missing)),
                    "pattern_source 覆盖 %d/%d" % (
                        sum(1 for pid in targets if pid in c["sourced"]), len(targets))))

    # ---------- G6 术语来自词典 ----------
    known_names = c["names"]
    unknown = []
    for full in _terms_before_wen(t):
        if full in c["motifs"] or full in known_names:
            continue
        if any(full in n for n in known_names):
            continue
        if full[:-1] in c["motifs"]:      # 「蝴蝶纹」→ 词典里的「蝴蝶」
            continue
        # 「苗族纹」「京族纹」是「民族+纹」的泛指，不是术语
        if full[:-1] in c["eth"]:
            continue
        unknown.append(full)
    if unknown:
        out.append(_finding(
            "G6", "以下术语既不在母题词典、也不是库内纹样名：%s。"
                  "若是民间俗称，请注明「俗称」；不要当标准术语用。" % "、".join(unknown[:5]),
            "motif 词典 %d 条 / 纹样名 %d 条" % (len(c["motifs"]), len(known_names))))

    # ---------- G7 数字需有依据 ----------
    # ★ 只看**词后面** 10 字内的数字（「合作品牌 3 个」），不往前看。
    #   往前看会把上一句的「100%」算到这一句头上，误报过一次。
    for w in NUM_CLAIM_WORDS:
        i = t.find(w)
        if i < 0:
            continue
        seg = t[i: i + len(w) + 10]
        if _DIGIT_RE.search(seg[len(w):]):
            out.append(_finding(
                "G7", "「%s」后面跟着具体数字（%s），库内没有这项统计。"
                      "对外发布前请给出出处或删掉数字。" % (w, seg.strip()),
                "无对应库表", seg.strip()))

    return {
        "passed": not any(f["severity"] == "block" for f in out),
        "findings": out,
        "counts": {s: sum(1 for f in out if f["severity"] == s)
                   for s in ("block", "warn", "info")},
    }


def facts():
    """规则用到的事实基线，随 /rules 下发给前端，避免前端写死数字。"""
    c = _ctx()
    total = len(c["cw"])
    done = sum(1 for v in c["cw"].values() if v == "completed")
    return {
        "patterns": total,
        "patternNames": len(c["names"]),
        "ethnicities": len(c["eth"]),
        "copyrightCompleted": done,
        "sourced": len(c["sourced"]),
        "endangered100": sorted(
            e for e, v in c["eth"].items()
            if v["n"] >= MIN_SAMPLE and v["endangered"] == v["n"]),
        "smallSample100": sorted(
            e for e, v in c["eth"].items()
            if 0 < v["n"] < MIN_SAMPLE and v["endangered"] == v["n"]),
        "minSample": MIN_SAMPLE,
        "motifTerms": len(c["motifs"]),
    }


def register(app):
    @app.route("/api/compliance/rules")
    def compliance_rules():
        try:
            return jsonify({"code": 200, "data": {
                "rules": [{"id": i, "severity": s, "title": t, "desc": d}
                          for i, s, t, d in _RULES],
                "facts": facts(),
                "note": "block=必须改；warn=需人工确认；info=提示。"
                        "只有 block 会让 passed=false。",
            }})
        except Exception as err:               # noqa: BLE001
            return jsonify({"code": 500, "msg": "读取合规规则失败：%s" % err}), 500

    @app.route("/api/compliance/check", methods=["POST"])
    # ★ 公开接口（不依赖 Cookie 鉴权 → 免疫 CSRF），与 /api/search/image 同口径。
    #   单独限流：这是全文扫描 + 库内名比对，比普通查询重，不能蹭 default 的额度。
    @security.rate_limit("compliance")
    @security.csrf_protect(cookie_auth=False)
    def compliance_check():
        try:
            data = request.get_json(silent=True)
            if not isinstance(data, dict):
                return jsonify({"code": 400, "msg": "请求体必须是 JSON 对象"}), 400
            text = str(data.get("text") or "").strip()
            if not text:
                return jsonify({"code": 400, "msg": "text 不能为空"}), 400
            if len(text) > 20000:
                return jsonify({"code": 400, "msg": "text 过长（上限 20000 字）"}), 400
            pid = data.get("patternId")
            if pid not in (None, ""):
                try:
                    pid = int(pid)
                except (TypeError, ValueError):
                    return jsonify({"code": 400, "msg": "patternId 必须是整数"}), 400
            else:
                pid = None
            res = check(text, ethnic=str(data.get("ethnic") or ""), pattern_id=pid)
            res["rules"] = len(_RULES)
            return jsonify({"code": 200, "data": res})
        except Exception as err:               # noqa: BLE001
            return jsonify({"code": 500, "msg": "合规检查失败：%s" % err}), 500


# ================================================================ 自检
def selftest():
    ok = fail = 0

    def ck(name, cond, extra=""):
        nonlocal ok, fail
        if cond:
            ok += 1
            print("  [PASS] " + name + (("  " + str(extra)) if extra else ""))
        else:
            fail += 1
            print("  [FAIL] " + name + (("  " + str(extra)) if extra else ""))

    c = _ctx(force=True)
    print("[1] 事实基线")
    ck("纹样名装进缓存", len(c["names"]) > 2000, len(c["names"]))
    ck("民族数合理", 20 < len(c["eth"]) <= 60, len(c["eth"]))
    ck("授权 completed 极少（这是 G3 的事实基础）",
       sum(1 for v in c["cw"].values() if v == "completed") < 10,
       sum(1 for v in c["cw"].values() if v == "completed"))
    f = facts()
    ck("100% 濒危名单只含样本足够的民族",
       all(c["eth"][e]["n"] >= MIN_SAMPLE for e in f["endangered100"]),
       f["endangered100"])
    ck("小样本 100% 单独列出（不混进 100% 名单）",
       not (set(f["endangered100"]) & set(f["smallSample100"])),
       f["smallSample100"])

    print("[2] G1 纹样引用")
    real = next(iter(c["names"]))
    r = check("本方案参考《%s》的构图。" % real)
    ck("引用真实纹样通过", r["passed"] and not [x for x in r["findings"] if x["rule"] == "G1"],
       real)
    r = check("本方案参考《九尾玄凤不存在的纹》的构图。")
    g1 = [x for x in r["findings"] if x["rule"] == "G1"]
    ck("引用不存在的纹样被拦", g1 and not r["passed"], g1[0]["message"][:30] if g1 else "")

    print("[3] G2 民族归属")
    named = next((n, v) for n, v in c["names"].items() if v["ethnicity"])
    other = next(e for e in c["eth"] if e != named[1]["ethnicity"])
    r = check("这是《%s》，属于%s纹样。" % (named[0], other))
    g2 = [x for x in r["findings"] if x["rule"] == "G2"]
    ck("张冠李戴被拦", g2 and not r["passed"], g2[0]["message"][:40] if g2 else "")
    r = check("这是《%s》，属于%s纹样。" % (named[0], named[1]["ethnicity"]))
    ck("民族说对了不拦", not [x for x in r["findings"] if x["rule"] == "G2"])

    print("[4] G3 授权表述")
    r = check("本套餐为独家授权，可用于商业量产。")
    g3 = [x for x in r["findings"] if x["rule"] == "G3"]
    ck("「独家授权」被拦（库内无 completed 凭据）", g3 and not r["passed"],
       g3[0]["evidence"] if g3 else "")
    r = check("本套餐为单纹样普通许可，非独家授权，不可转授。")
    ck("否定式表述不误伤（「非独家授权」不该被拦）",
       not [x for x in r["findings"] if x["rule"] == "G3"],
       [x["message"][:30] for x in r["findings"]])

    print("[5] G4 濒危表述")
    full = facts()["endangered100"]
    if full:
        e = full[0]
        r = check("%s纹样已全部濒危，濒危率 100%%。" % e)
        ck("样本足够且确为 100%% 时不拦（%s）" % e,
           not [x for x in r["findings"] if x["rule"] == "G4"])
    small = facts()["smallSample100"]
    if small:
        e = small[0]
        r = check("%s纹样濒危率 100%%。" % e)
        g4 = [x for x in r["findings"] if x["rule"] == "G4"]
        ck("小样本称 100%% 被拦（%s 只有 %d 条）" % (e, c["eth"][e]["n"]),
           g4 and not r["passed"], g4[0]["message"][:40] if g4 else "")
    # 找一个大民族但濒危率远低于 100 的
    big = max(c["eth"].items(), key=lambda kv: kv[1]["n"])
    if _pct(big[1]["endangered"], big[1]["n"]) < 90:
        r = check("%s纹样 100%% 濒危。" % big[0])
        ck("把大民族说成 100%% 濒危被拦（%s 实际 %.1f%%）"
           % (big[0], _pct(big[1]["endangered"], big[1]["n"])),
           [x for x in r["findings"] if x["rule"] == "G4"])

    print("[6] G5/G6/G7")
    r = check("本方案可溯源，出处可查。")
    ck("泛指「可溯源」不误伤（没点名纹样）",
       not [x for x in r["findings"] if x["rule"] == "G5"])
    r = check("我们已与 12 个品牌合作，销量突破 30000 件。")
    ck("无依据数字给提示", [x for x in r["findings"] if x["rule"] == "G7"])
    r = check("这是自创的玄鸟纹。")
    ck("生僻术语只给 info 不拦",
       r["passed"] and [x for x in r["findings"] if x["rule"] == "G6"])

    print("[7] 严重级语义")
    r = check("干净的一段话，没有任何声称。")
    ck("干净文案通过", r["passed"] and not r["findings"], len(r["findings"]))
    r = check("本套餐为独家授权。")
    ck("只有 block 会让 passed=false", not r["passed"])
    r = check("这是自创的玄鸟纹。")
    ck("info 不影响 passed", r["passed"])
    ck("severity 词表固定",
       all(f["severity"] in ("block", "warn", "info") for f in check("独家授权").get("findings")))

    print("[8] 接口")
    from server import app as flask_app
    client = flask_app.test_client()
    r = client.get("/api/compliance/rules")
    ck("GET rules 200", r.status_code == 200)
    d = (r.get_json() or {}).get("data") or {}
    ck("rules 七条且带事实基线",
       len(d.get("rules", [])) == 7 and "facts" in d)
    ck("事实基线里的 100% 濒危名单与库一致",
       d["facts"]["endangered100"] == facts()["endangered100"])
    r = client.post("/api/compliance/check", json={"text": "独家授权"})
    ck("POST check 200 且未通过", r.status_code == 200
       and r.get_json()["data"]["passed"] is False)
    r = client.post("/api/compliance/check", json={"text": ""})
    ck("空文本 400", r.status_code == 400)
    r = client.post("/api/compliance/check", json={"text": "x", "patternId": "abc"})
    ck("patternId 非整数 400", r.status_code == 400)
    r = client.post("/api/compliance/check", data="not json",
                    content_type="application/json")
    ck("非 JSON 请求体 400", r.status_code == 400)

    print("[9] 只读性")
    before = store.q1("SELECT COUNT(*) AS n FROM pattern")["n"]
    check("随便检查几段话", pattern_id=1)
    after = store.q1("SELECT COUNT(*) AS n FROM pattern")["n"]
    ck("合规检查不写库", before == after, (before, after))

    print("[10] 与生成链路的接线（静态守卫，防被静默删掉）")
    with open(os.path.join(BASE_DIR, "server.py"), encoding="utf-8") as fp:
        _src = fp.read()
    ck("生成链路挂了合规提示（advisory，不拦出图）",
       'engine_meta["compliance"]' in _src)
    ck("生成链路里合规失败不影响出图",
       'engine_meta["compliance"] = {"error"' in _src)

    print("[11] 限流（公开接口，不能敞开跑全文扫描）")
    from security.ratelimit import POLICIES
    ck("合规自检有独立限流档", "compliance" in POLICIES, POLICIES.get("compliance"))
    ck("独立档不比 default 松",
       POLICIES["compliance"][0] < POLICIES["default"][0],
       (POLICIES["compliance"], POLICIES["default"]))
    # 用一个独立 IP 打满，避免污染本文件前面那些断言（限流按 IP 分桶）
    _h = {"X-Forwarded-For": "203.0.113.9"}
    _limit = POLICIES["compliance"][0]
    _codes = [client.post("/api/compliance/check", json={"text": "京族纹样"},
                          headers=_h).status_code for _ in range(_limit)]
    _last = client.post("/api/compliance/check", json={"text": "京族纹样"},
                        headers=_h)
    ck("打满额度后返回 429（不是无限扫）",
       all(c == 200 for c in _codes) and _last.status_code == 429,
       (sorted(set(_codes)), _last.status_code))
    ck("429 带 Retry-After", _last.headers.get("Retry-After") is not None,
       _last.headers.get("Retry-After"))

    print("\n合规自检：%d 通过 / %d 失败" % (ok, fail))
    return ok, fail


if __name__ == "__main__":
    _o, _f = selftest()
    raise SystemExit(1 if _f else 0)
