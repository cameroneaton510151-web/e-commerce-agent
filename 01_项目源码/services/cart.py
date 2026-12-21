"""HTTP 与导购共用加购规则，加购不预留库存。"""
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from models import CartItem, Product


class CartError(ValueError):
    def __init__(self, message, status_code=400):
        super().__init__(message)
        self.status_code = status_code


def _product(db, product_id):
    product = db.query(Product).filter_by(id=product_id, is_on_sale=1).first()
    if not product:
        raise CartError("商品不存在或已下架", 404)
    return product


def add_item(db: Session, user_id: int, product_id: int, quantity: int) -> str:
    if not 1 <= quantity <= 99:
        raise CartError("加购数量应为 1 到 99")
    try:
        product = _product(db, product_id)
        if quantity > product.stock:
            raise CartError(f"库存不足，当前只剩 {product.stock} 件")
        key = (user_id, product_id)
        if db.get(CartItem, key) is None:
            db.add(CartItem(user_id=user_id, product_id=product_id, quantity=quantity))
            try:
                db.flush()
            except IntegrityError:
                db.rollback()
                if db.get(CartItem, key) is None:
                    raise
                product = _product(db, product_id)
            else:
                title = product.title
                db.commit()
                return title

        affected = db.execute(
            update(CartItem)
            .where(CartItem.user_id == user_id, CartItem.product_id == product_id,
                   CartItem.quantity + quantity <= min(99, product.stock))
            .values(quantity=CartItem.quantity + quantity)
            .execution_options(synchronize_session=False)
        ).rowcount
        if affected != 1:
            if product.stock < 99:
                raise CartError(f"购物车数量超过库存，当前只剩 {product.stock} 件")
            raise CartError("单件商品最多买 99 个")
        title = product.title
        db.commit()
        return title
    except Exception:
        db.rollback()
        raise
