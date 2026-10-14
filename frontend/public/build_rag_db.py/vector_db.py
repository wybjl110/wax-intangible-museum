# -*- coding: utf-8 -*-
import chromadb

DB_PATH = "./wax_vector_db"
COLLECTION_NAME = "miao_wax_knowledge"

# 全局单例向量库集合
def get_vector_collection():
    client = chromadb.PersistentClient(path=DB_PATH)
    coll = client.get_collection(name=COLLECTION_NAME)
    return coll

def query_wax_knowledge(query_text: str, top_n: int = 3):
    """
    RAG检索函数：根据用户问题查询相似知识库文本
    :param query_text: 用户提问
    :param top_n: 返回匹配度最高的文本数量
    :return: 匹配文本列表
    """
    coll = get_vector_collection()
    res = coll.query(
        query_texts=[query_text],
        n_results=top_n
    )
    # 提取匹配到的知识库原文
    match_docs = res["documents"][0]
    return match_docs

def get_knowledge_count():
    """获取向量库总知识库片段数量"""
    coll = get_vector_collection()
    return coll.count()

def delete_all_knowledge():
    """清空全部知识库（测试重置用）"""
    coll = get_vector_collection()
    coll.delete(where={"source": "苗族蜡染非遗资料"})
    print("知识库已清空")

# 测试检索
if __name__ == "__main__":
    print("知识库总条数：", get_knowledge_count())
    result = query_wax_knowledge("蜡染有哪些文创产品")
    print("匹配知识库内容：")
    for item in result:
        print("-", item)