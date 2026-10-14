# -*- coding: utf-8 -*-
from text_split import split_text
from init_chroma import create_wax_collection

def load_wax_knowledge_to_chroma(document_text: str, doc_id_prefix: str = "wax_doc"):
    """
    单篇文档导入向量库
    :param document_text: 完整文档文本
    :param doc_id_prefix: 文档id前缀
    """
    # 1. 文本分块
    chunk_list = split_text(document_text)
    # 2. 获取向量集合
    coll = create_wax_collection()

    # 3. 批量生成id、文本
    ids = [f"{doc_id_prefix}_{i}" for i in range(len(chunk_list))]
    documents = chunk_list
    # 简单元数据：标记来源
    metadatas = [{"source": "苗族蜡染非遗资料"} for _ in chunk_list]

    # 4. 插入向量库（chroma自动内置嵌入模型，无需额外配置）
    coll.add(
        ids=ids,
        documents=documents,
        metadatas=metadatas
    )
    print(f"成功导入 {len(chunk_list)} 段蜡染知识库文本")

# 批量导入多篇文档示例
if __name__ == "__main__":
    # 文档1：蜡染工艺介绍
    doc1 = """苗族蜡染制作流程分为五步：采蓝靛、熬制染料、熔蜂蜡、手绘纹样、浸染脱蜡。
    蓝靛染料取自马蓝草本植物，发酵7天得到天然蓝色原液，无化学污染。
    蜂蜡混合白蜡调配硬度，温度控制60度方便手绘，蜡刀分为大中小三种型号绘制粗细线条。"""
    # 文档2：蜡染文创产业
    doc2 = """蜡染文创产品包含笔记本、帆布包、丝巾、装饰挂画、灯具五大类。
    传统纹样有蝴蝶妈妈、鱼纹、枫叶纹，分别象征繁衍、富足、吉祥。
    高校联合手艺人开发年轻化蜡染周边，用于校园文创、文旅伴手礼。"""

    load_wax_knowledge_to_chroma(doc1, doc_id_prefix="wax_craft")
    load_wax_knowledge_to_chroma(doc2, doc_id_prefix="wax_culture")