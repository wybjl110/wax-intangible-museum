# -*- coding: utf-8 -*-
import re

def clean_text(raw_text: str) -> str:
    """清洗文本：去除换行、空格、特殊符号"""
    # 去除多余换行、空格
    text = re.sub(r"\n+", "\n", raw_text)
    text = re.sub(r"\s+", " ", text)
    # 过滤无意义符号
    text = re.sub(r"[#@￥%&*]+", "", text)
    return text.strip()

def split_text(text: str, chunk_size: int = 300, chunk_overlap: int = 50) -> list:
    """
    文本滑动窗口切片
    :param text: 原始完整文本
    :param chunk_size: 单块文字上限
    :param chunk_overlap: 块重叠长度（保证上下文连贯）
    :return: 分块文本列表
    """
    clean_content = clean_text(text)
    chunks = []
    start = 0
    text_len = len(clean_content)

    while start < text_len:
        end = start + chunk_size
        chunk = clean_content[start:end]
        chunks.append(chunk)
        # 滑动窗口，保留重叠
        start = end - chunk_overlap
    return chunks

# 测试示例
if __name__ == "__main__":
    wax_text = """蜡染，古称蜡缬，是贵州苗族传统非遗手工艺。
    以蜂蜡为防染剂，在土布上手绘花卉、蝴蝶、龙纹纹样，浸泡蓝靛植物染料后煮去蜂蜡，形成蓝白相间的天然图案。
    蜡染纹样承载苗族神话、迁徙历史、婚恋习俗，分为服饰蜡染、装饰挂画、文创摆件三大品类。
    现代蜡染文创结合现代审美，开发笔记本、帆布袋、装饰画等产品，带动乡村文旅产业。"""
    res = split_text(wax_text)
    for idx, chunk in enumerate(res):
        print(f"分块{idx+1}：{chunk}\n")