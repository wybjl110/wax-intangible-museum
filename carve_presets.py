# -*- coding: utf-8 -*-
"""
carve_presets.py —— 刻刀预设体系

用户对生成结果不满意时，可选用另一种刻刀重新开刻，而不是从零调参数。
每个预设是一组工艺参数的组合，对应真实雕刻中的一种刀法。

预设设计依据（真实蜡染刻板工艺）
  平口刀   最常用，槽壁略斜、槽底平缓，适合粗犷纹样
  圆口刀   槽底圆弧过渡，线条圆润，适合花卉类
  三角刀   V 形尖槽，线条锐利，适合几何/锯齿纹
  錾刀     刀尖小、槽窄而深，适合细密纹样
  大扁刀   槽宽而浅，适合大面积色块
  錾空刀   极小刀尖，用于修补与细节勾线
"""

from __future__ import annotations


class ToolPreset:
    """一把刻刀 = 一组工艺参数 + 说明。"""

    __slots__ = ("key", "name", "desc", "tool_radius", "max_slope_deg",
                 "depth_scale", "detail_hint")

    def __init__(self, key: str, name: str, desc: str,
                 tool_radius: float, max_slope_deg: float,
                 depth_scale: float, detail_hint: str = ""):
        self.key = key
        self.name = name
        self.desc = desc
        self.tool_radius = tool_radius          # cm
        self.max_slope_deg = max_slope_deg      # 槽壁倾角上限
        self.depth_scale = depth_scale          # 相对用户设定深度的缩放
        self.detail_hint = detail_hint          # 推荐搭配的纹样类型

    def apply(self, params) -> object:
        """把预设应用到参数对象（返回新参数，不改原对象）。"""
        return params.__class__(
            board_w=params.board_w, board_d=params.board_d,
            thickness=params.thickness,
            # 刀法影响可刻深度：大扁刀刻得浅，錾刀刻得深
            depth=min(params.depth * self.depth_scale, params.max_depth),
            layers=params.layers,
            segments=params.segments,
            margin=params.margin,
            tool_radius=self.tool_radius,
            bevel=params.bevel,
            max_slope_deg=self.max_slope_deg,
        )

    def to_dict(self) -> dict:
        return {
            "key": self.key, "name": self.name, "desc": self.desc,
            "toolRadius": self.tool_radius,
            "maxSlopeDeg": self.max_slope_deg,
            "depthScale": self.depth_scale,
            "detailHint": self.detail_hint,
        }


#预设表（按推荐度排序，第一个为默认）
PRESETS: list[ToolPreset] = [
    ToolPreset("flat", "平口刀", "最通用的刀法，槽壁略斜、线条质朴",
               tool_radius=0.60, max_slope_deg=55.0, depth_scale=1.0,
               detail_hint="通用 / 粗犷纹样"),
    ToolPreset("round", "圆口刀", "槽底圆弧过渡，线条圆润饱满",
               tool_radius=1.00, max_slope_deg=50.0, depth_scale=0.95,
               detail_hint="花卉 / 团花类"),
    ToolPreset("vee", "三角刀", "V 形尖槽，线条锐利有张力",
               tool_radius=0.35, max_slope_deg=45.0, depth_scale=1.15,
               detail_hint="几何 / 锯齿纹"),
    ToolPreset("chisel", "錾刀", "小刀尖可刻窄而深的纹样",
               tool_radius=0.25, max_slope_deg=60.0, depth_scale=1.25,
               detail_hint="细密 / 冰裂纹"),
    ToolPreset("gouge", "大扁刀", "槽宽而浅，适合大色块",
               tool_radius=1.80, max_slope_deg=45.0, depth_scale=0.70,
               detail_hint="大面积色块"),
    ToolPreset("needle", "錾空刀", "极小刀尖，用于细节勾线与修补",
               tool_radius=0.12, max_slope_deg=65.0, depth_scale=1.35,
               detail_hint="细节勾线"),
]

BY_KEY = {p.key: p for p in PRESETS}
DEFAULT_PRESET = PRESETS[0].key


def get_preset(key: str) -> ToolPreset:
    """取预设；未知 key 回退到默认，绝不抛异常。"""
    return BY_KEY.get(key) or PRESETS[0]


def list_presets() -> list[dict]:
    return [p.to_dict() for p in PRESETS]