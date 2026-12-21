"""从在售商品构建 JSON 快照。检索进程首次读取时生成 TF-IDF 矩阵。"""
import json
import tempfile
import sys
from pathlib import Path

# 让脚本能直接运行（把 01_项目源码 加进搜索路径）
CURRENT_DIR = Path(__file__).resolve().parent
SRC_DIR = CURRENT_DIR.parent
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from config import RAG_INDEX_PATH as index_file  # noqa: E402


def vectorize(documents):
    from sklearn.feature_extraction.text import TfidfVectorizer
    vectorizer = TfidfVectorizer(analyzer="char_wb", ngram_range=(2, 3), min_df=1, max_features=5000)
    matrix = vectorizer.fit_transform(documents)
    return vectorizer, matrix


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

        vectorizer, _ = vectorize(document_list)
        snapshot = {"format": 1, "documents": document_list, "Product": product_data,
                    "vocab_size": len(vectorizer.vocabulary_)}
        index_file.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=index_file.parent, delete=False) as handle:
            tmp = Path(handle.name)
        try:
            tmp.write_text(json.dumps(snapshot, ensure_ascii=False, allow_nan=False), encoding="utf-8")
            tmp.replace(index_file)
        finally:
            tmp.unlink(missing_ok=True)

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

    index = json.loads(index_file.read_text(encoding="utf-8"))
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
