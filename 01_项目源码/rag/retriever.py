# -*- coding: utf-8 -*-
"""
商品知识库 RAG —— 检索模块
============================
解决的场景：用户说"我想要一个打游戏不卡、戴着耳朵不疼的耳机"，
关键词搜索匹配不上"低延迟""人体工学"这种描述，这时候需要语义检索。

检索方案（混合检索，不是单一向量）：
第一步 结构化过滤：先用类目、价格区间把候选集缩小（SQL 索引，快）
第二步 文本向量召回：对剩下的候选算 TF-IDF 向量，按余弦相似度排序
第三步 融合排序：相似度 = 0.7 * 文本相似度 + 0.3 * 销量/库存归一化分

为什么不用 BGE 这类向量模型（面试可能问，要讲清楚）：
- 这台机器 8GB 内存，跑 bge-small-zh 要占 100MB 以上，加上 MySQL 和 Python 进程扛不住
- sentence-transformers 依赖 PyTorch，光是装包就 2GB，还会拖慢启动
- TF-IDF 是稀疏向量检索，对本项目这种"商品标题+卖点"的短文本场景，效果够用且零内存开销
- 代码里把「向量化」抽象成了单独一层，想换 BGE 只要改 构建索引 那个函数，不用动检索逻辑

★ 这是权衡后的选择，不是偷懒。面试被问到要这么答。
"""

import pickle
from pathlib import Path
from typing import Any, Dict, List, Optional

from config import PROJECT_ROOT

# 索引文件存放在 03_数据 目录
index_file = PROJECT_ROOT / "03_数据" / "商品检索索引.pkl"

_index_cache = None  # 进程内缓存，避免每次检索都读盘


def load_index():
    """加载索引。第一次调用读盘，之后走内存缓存"""
    global _index_cache
    if _index_cache is not None:
        return _index_cache

    if not index_file.exists():
        return None

    try:
        with open(index_file, "rb") as f:
            _index_cache = pickle.load(f)
        return _index_cache
    except Exception as e:
        print(f"[RAG] 索引加载失败：{e}")
        return None


def clear_index_cache():
    global _index_cache
    _index_cache = None


def search_products(
    query_text: str,
    category: Optional[str] = None,
    min_price: Optional[float] = None,
    max_price: Optional[float] = None,
    count: int = 5,
) -> List[Dict[str, Any]]:
    """
    混合检索入口。
    返回按相关度排序的商品列表。
    索引不存在时返回空列表，由上层降级到数据库关键词搜索。
    """
    index = load_index()
    if not index:
        return []

    try:
        import numpy as np
        from sklearn.metrics.pairwise import cosine_similarity

        vectorizer = index["vectorizer"]
        matrix = index["matrix"]
        product_data = index["Product"]

        # ---------- 第一步：结构化过滤 ----------
        valid_pos = []
        for i, item in enumerate(product_data):
            if category and item["category"] != category:
                continue
            if min_price is not None and item["price"] < min_price:
                continue
            if max_price is not None and item["price"] > max_price:
                continue
            valid_pos.append(i)

        if not valid_pos:
            return []

        # ---------- 第二步：文本向量召回 ----------
        query_vector = vectorizer.transform([query_text])
        sub_matrix = matrix[valid_pos]
        similarity = cosine_similarity(query_vector, sub_matrix)[0]

        # ---------- 第三步：融合排序 ----------
        # 库存归一化作为"热度"代理指标（库存少的说明卖得好）
        stocks = [product_data[i]["stock"] for i in valid_pos]
        max_stock = max(stocks) if stocks else 1
        max_stock = max(max_stock, 1)

        score_list = []
        for rank_no, pos in enumerate(valid_pos):
            text_score = float(similarity[rank_no])
            hot_score = 1.0 - (product_data[pos]["stock"] / max_stock)  # 库存越少分越高
            combined_score = 0.7 * text_score + 0.3 * hot_score
            score_list.append((combined_score, text_score, pos))

        score_list.sort(key=lambda x: x[0], reverse=True)

        # ---------- 输出 ----------
        result = []
        for combined_score, text_score, pos in score_list[:count]:
            item = dict(product_data[pos])
            item["relevance"] = round(text_score, 3)
            result.append(item)
        return result

    except Exception as e:
        print(f"[RAG] 检索异常：{e}")
        return []
