# -*- coding: utf-8 -*-
"""运行事件日志（一行一条，可选 JSON Lines）。

为什么不直接用 logging：
  · 采集器跑在 Flask 请求线程和后台线程里，logging 一旦配置 handler/filter，
    会和 Flask 的 app.logger 抢 root handler，容易把 Werkzeug 的访问日志一起改掉；
  · 这里需要的只是「一行一条、能 grep 也能直接管道给 jq」的事件流，
    不需要 handler 体系、不需要多目标分流。

开关：
  · `GOV_LOG_JSON=1` → 输出 JSON Lines（每行一个对象，含 ts/level/event + 业务字段）
  · 未设置 → 输出人类可读行 `[gov][warn][collect_pause] reason=... retry_after=120`
  ★ 默认不变：不配环境变量时行为与原来的 print 一致，不影响现网日志采集。

★ 本模块**不做脱敏**，只做格式：
  调用方必须传入已脱敏文本（采集链路的失败 URL / 错误串在入口已过
  `desensitize.redact_text`）。在这里再扫一遍反而有害——URL 里的 16~19 位
  时间戳会被当成银行卡号打成 `[卡号已脱敏]`，图片地址就废了（历史踩过）。
"""
import json
import os
import sys
from datetime import datetime

_TRUE = ("1", "true", "yes", "on")


def json_mode():
    """当前是否输出 JSON Lines（每次读环境变量，便于自检/单测切换）。"""
    return str(os.environ.get("GOV_LOG_JSON") or "").strip().lower() in _TRUE


def _text(value):
    """文本模式下的值渲染：空格/换行会破坏「一行一条」，折成下划线。"""
    out = str(value)
    return out.replace("\r", " ").replace("\n", " ").replace("\t", " ")


def event(kind, level="info", **fields):
    """记一条运行事件。

    kind  事件名（英文小写下划线，如 `collect_pause`），便于 grep/聚合
    level info / warn / error
    其余关键字即业务字段，值为 None 或空串时省略（避免日志里全是 `x=`）
    """
    kind = str(kind or "event").strip() or "event"
    level = str(level or "info").strip().lower() or "info"
    ts = datetime.now().isoformat(timespec="seconds")
    if json_mode():
        rec = {"ts": ts, "level": level, "event": kind}
        for key, val in fields.items():
            if val is None or val == "":
                continue
            if isinstance(val, (str, int, float, bool)):
                rec[str(key)] = val
            else:
                rec[str(key)] = str(val)
        try:
            line = json.dumps(rec, ensure_ascii=False, separators=(",", ":"))
        except (TypeError, ValueError):
            line = json.dumps({"ts": ts, "level": level, "event": kind,
                               "_error": "unserializable"}, ensure_ascii=False)
    else:
        parts = []
        for key, val in fields.items():
            if val is None or val == "":
                continue
            parts.append("%s=%s" % (key, _text(val)))
        head = "[gov][%s]%s" % (kind, ("" if level == "info" else "[%s]" % level))
        line = head + ((" " + " ".join(parts)) if parts else "")
    try:
        print(line, file=sys.stdout, flush=True)
    except Exception:      # noqa: BLE001  日志失败绝不能拖垮采集
        pass
