"""按类目及价格过滤，按 TF-IDF 相似度和库存启发分排序。"""
import json
import logging
import threading
from typing import Any, Dict, List, Optional

from config import RAG_INDEX_PATH as index_file
from rag.index_builder import vectorize

logger = logging.getLogger(__name__)
_index_cache = None
_index_lock = threading.Lock()


def load_index():
    global _index_cache
    with _index_lock:
        if _index_cache is not None:
            return _index_cache
        try:
            if not index_file.is_file():
                return None
            snapshot = json.loads(index_file.read_text(encoding="utf-8"))
            docs, items = snapshot["documents"], snapshot["Product"]
            if (snapshot.get("format") != 1 or not isinstance(docs, list)
                    or not isinstance(items, list) or not docs or len(docs) != len(items)
                    or not all(isinstance(doc, str) for doc in docs)
                    or not all(isinstance(item, dict) and type(item.get("product_id")) is int
                               and 0 < item["product_id"] <= 2**63 - 1
                               and isinstance(item.get("price"), (int, float))
                               and isinstance(item.get("stock"), int)
                               and "category" in item for item in items)):
                raise ValueError("商品索引格式不匹配")
            vectorizer, matrix = vectorize(docs)
            _index_cache = {"vectorizer": vectorizer, "matrix": matrix, "Product": items}
            return _index_cache
        except Exception as exc:
            logger.warning("索引不可用，回退关键词搜索 error=%s", type(exc).__name__)
            return None


def clear_index_cache():
    global _index_cache
    with _index_lock:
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
        logger.warning("检索异常 error=%s", type(e).__name__)
        return []
