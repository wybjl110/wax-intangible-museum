# -*- coding: utf-8 -*-
import chromadb

# 向量库持久化存储路径
DB_PATH = "./wax_vector_db"
# 知识库集合名称
COLLECTION_NAME = "miao_wax_knowledge"

def init_chroma_client():
    """初始化持久化向量库客户端"""
    client = chromadb.PersistentClient(path=DB_PATH)
    return client

def create_wax_collection():
    """创建蜡染知识库集合，不存在则新建，存在直接读取"""
    client = init_chroma_client()
    # get_or_create：有集合直接获取，无则自动创建
    collection = client.get_or_create_collection(
        name=COLLECTION_NAME,
        metadata={"description": "贵州苗族蜡染非遗知识库"}
    )
    print(f"向量库集合 {COLLECTION_NAME} 初始化完成")
    return collection

# 运行初始化
if __name__ == "__main__":
    create_wax_collection()