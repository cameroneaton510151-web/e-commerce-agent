# -*- coding: utf-8 -*-
"""
商品知识库 RAG —— 索引构建
============================
把数据库里的商品，转成可以检索的向量索引。

构建流程：
1. 从数据库读出所有在售商品
2. 把 标题 + 类目 + 品牌 + 卖点 拼成一段"商品文档"
3. 用 TF-IDF 把每段文档转成向量（sklearn 的 TfidfVectorizer，中文用字符级 n-gram）
4. 存成 pkl 文件到 03_数据 目录

★ 中文分词说明：没用 jieba，是因为 jieba 对商品短文本反而会切碎品牌名。
  这里用 analyzer='char_wb' + ngram_range=(2,3)，按字切 2~3 字组合，
  对"降噪""蓝牙""机械键盘"这类中文短词效果更稳，而且零额外依赖。

什么时候要重建索引：商品数据变了之后。跑一次这个文件就行。
"""

import pickle
import sys
from pathlib import Path

# 让脚本能直接运行（把 01_项目源码 加进搜索路径）
CURRENT_DIR = Path(__file__).resolve().parent
SRC_DIR = CURRENT_DIR.parent
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from config import PROJECT_ROOT  # noqa: E402

index_file = PROJECT_ROOT / "03_数据" / "商品检索索引.pkl"


def build_product_docs(item) -> str:
    """把一条商品记录拼成一段用于检索的文本"""
    snippet = [
        item.title or "",
        item.category or "",
        item.brand or "",
        item.selling_points or "",
    ]
    # 类目和品牌重复一次，提升权重
    return " ".join(x for x in snippet if x)


def build_index(verbose: bool = True) -> bool:
    """从数据库读商品，构建 TF-IDF 索引并落盘"""
    from sklearn.feature_extraction.text import TfidfVectorizer

    from db import session_factory
    from models import Product

    session = session_factory()
    try:
        record_list = session.query(Product).filter(Product.is_on_sale == 1).all()
        if not record_list:
            print("[建索引] 数据库里没有在售商品，索引未生成")
            return False

        document_list = []
        product_data = []
        for item in record_list:
            document_list.append(build_product_docs(item))
            product_data.append(
                {
                    "product_id": item.id,
                    "title": item.title,
                    "category": item.category,
                    "brand": item.brand,
                    "price": float(item.price),
                    "stock": item.stock,
                    "selling_points": item.selling_points,
                }
            )

        # 字符级 2~3 gram：适合中文短文本，不依赖分词库
        vectorizer = TfidfVectorizer(
            analyzer="char_wb",
            ngram_range=(2, 3),
            min_df=1,
            max_features=5000,
        )
        matrix = vectorizer.fit_transform(document_list)

        index_file.parent.mkdir(parents=True, exist_ok=True)
        with open(index_file, "wb") as f:
            pickle.dump(
                {
                    "vectorizer": vectorizer,
                    "matrix": matrix,
                    "Product": product_data,
                    "vocab_size": len(vectorizer.vocabulary_),
                },
                f,
            )

        if verbose:
            print(f"[建索引] 成功：{len(product_data)} 个商品，词表 {len(vectorizer.vocabulary_)} 维")
            print(f"[建索引] 索引文件：{index_file}")
        return True

    finally:
        session.close()


def show_index_summary():
    """不重建，只看看现有索引是什么状态"""
    if not index_file.exists():
        print("[索引概况] 索引文件不存在，需要先运行建索引")
        return

    with open(index_file, "rb") as f:
        index = pickle.load(f)
    print(f"[索引概况] 商品数：{len(index['Product'])}")
    print(f"[索引概况] 词表维度：{index.get('vocab_size', '未知')}")
    print(f"[索引概况] 文件大小：{index_file.stat().st_size / 1024:.1f} KB")


if __name__ == "__main__":
    print("=" * 50)
    print("开始构建商品检索索引")
    print("=" * 50)
    success = build_index()
    if success:
        print("\n验证一下：检索「打游戏不卡的耳机」")
        from rag.retriever import search_products

        result = search_products("打游戏不卡的耳机", count=3)
        if result:
            for i, item in enumerate(result, 1):
                print(f"  {i}. {item['title']}  {item['price']}元  相关度={item['relevance']}")
        else:
            print("  没检索到结果")
    else:
        print("索引构建失败")
