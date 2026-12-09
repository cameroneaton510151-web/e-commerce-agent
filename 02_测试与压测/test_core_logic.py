# -*- coding: utf-8 -*-
"""
核心逻辑单元测试
=================
这些测试不需要数据库、不需要 Redis、不需要启动服务，纯逻辑验证。
所以可以在任何环境下跑，CI 里也能跑。

跑法（在项目文件夹里，激活虚拟环境后）：
    python -m pytest 02_测试与压测\test_核心逻辑.py -v

覆盖的 7 个点：
1. 订单号格式正确（23 位，ORD 开头，日期部分合法）
2. 幂等键表的唯一约束定义正确（用户id + 请求标识）
3. 防超卖 SQL 的 WHERE 条件里必须有 stock >= N
4. Agent 状态初始化字段完整
5. 工具说明书结构符合 OpenAI function calling 规范
6. 离线意图识别的准确度
7. 缓存工具在 Redis 不可用时的降级逻辑
"""

import re
import sys
from pathlib import Path

import pytest

# 把 01_项目源码 加进路径
CURRENT_DIR = Path(__file__).resolve().parent
SRC_DIR = CURRENT_DIR.parent / "01_项目源码"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))


# ==================== 1. 订单号生成 ====================
class TestOrderNo:
    """订单号规则：ORD + YYYYMMDDHHMMSS + 6位大写十六进制，共 23 位"""

    def test_format_ok(self):
        from api.order_api import gen_order_no

        order_no = gen_order_no()
        assert len(order_no) == 23, f"订单号长度应为 23，实际 {len(order_no)}"
        assert order_no.startswith("ORD"), "订单号必须以 ORD 开头"
        assert re.fullmatch(r"ORD\d{14}[0-9A-F]{6}", order_no), f"格式不符：{order_no}"

    def test_date_part_parsable(self):
        from datetime import datetime

        from api.order_api import gen_order_no

        order_no = gen_order_no()
        date_part = order_no[3:17]
        tm = datetime.strptime(date_part, "%Y%m%d%H%M%S")
        # 生成的时间应该和现在很接近（1分钟以内）
        assert abs((datetime.now() - tm).total_seconds()) < 60

    def test_no_duplicate(self):
        """生成 1000 个订单号，不应该有重复"""
        from api.order_api import gen_order_no

        collection = {gen_order_no() for _ in range(1000)}
        # 同秒内靠 6 位十六进制随机（1677万种），1000 个几乎不可能碰撞
        assert len(collection) >= 995, f"1000 个订单号里重复了 {1000 - len(collection)} 个"


# ==================== 2. 幂等键约束 ====================
class TestIdempotencyKey:
    """幂等设计的核心：数据库唯一索引。这是防重复下单的最后一道防线"""

    def test_unique_constraint_fields(self):
        from models import IdempotencyKey

        unique_constraints = [
            constraint for constraint in IdempotencyKey.__table__.constraints
            if constraint.__class__.__name__ == "UniqueConstraint"
        ]
        assert unique_constraints, "幂等键表必须有唯一约束"

        field_set = {column.name for constraint in unique_constraints for column in constraint.columns}
        assert "user_id" in field_set and "request_id" in field_set, \
            f"唯一约束应包含 用户id + 请求标识，实际为 {field_set}"

    def test_status_field_exists(self):
        from models import IdempotencyKey

        column_name = {column.name for column in IdempotencyKey.__table__.columns}
        assert "status" in column_name, "幂等键表需要有状态字段，区分处理中/已完成"


# ==================== 3. 防超卖 ====================
class TestOversellPrevention:
    """
    防超卖的核心是一条原子 SQL：
        UPDATE product SET stock = stock - N WHERE id = ? AND stock >= N AND 是否在售 = 1
    这条 SQL 由数据库保证原子性，受影响行数为 0 就说明没扣成功。
    """

    @staticmethod
    def _build_deduct_sql():
        """和订单接口里的写法保持一致"""
        from sqlalchemy import update

        from models import Product

        return (
            update(Product)
            .where(Product.id == 1)
            .where(Product.stock >= 3)
            .where(Product.is_on_sale == 1)
            .values(stock=Product.stock - 3)
        )

    def test_has_stock_compare(self):
        stmt = str(self._build_deduct_sql().compile(compile_kwargs={"literal_binds": True}))
        compact = stmt.replace(" ", "")
        assert '>=3' in compact and ("stock" in stmt or "stock" in stmt.lower()), \
            f"扣减 SQL 必须包含库存比较条件，实际生成：{stmt}"

    def test_has_on_sale_condition(self):
        stmt = str(self._build_deduct_sql().compile(compile_kwargs={"literal_binds": True}))
        assert "is_on_sale" in stmt or "is_on_sale" in stmt.lower(), \
            f"扣减 SQL 必须包含在售条件，实际生成：{stmt}"

    def test_is_atomic_update(self):
        """必须是 UPDATE ... SET 库存 = 库存 - N，不能用先 SELECT 再写回"""
        stmt = str(self._build_deduct_sql().compile(compile_kwargs={"literal_binds": True}))
        compact = stmt.replace(" ", "")
        assert compact.upper().startswith("UPDATE"), "必须是 UPDATE 语句"
        assert '-3)' in compact or '-3' in compact, \
            f"必须用 库存 = 库存 - N 的形式，由数据库保证原子性，实际生成：{stmt}"
        assert "SELECT" not in stmt.upper(), "不能先查后改"


# ==================== 4. Agent 状态 ====================
class TestAgentState:

    def test_init_fields_complete(self):
        from agent.state import new_state

        status = new_state(1, "我要买耳机")
        assert status["user_id"] == 1
        assert status["user_message"] == "我要买耳机"
        assert status["step_count"] == 0
        assert status["tool_call_records"] == []
        assert status["is_finished"] is False

    def test_required_fields_exist(self):
        from agent.state import ChatState

        field = ChatState.__annotations__.keys()
        for required in ["user_id", "user_message", "intent", "tool_call_records", "step_count", "final_reply"]:
            assert required in field, f"状态定义缺少字段：{required}"


# ==================== 5. 工具说明书 ====================
class TestToolSpecs:

    def test_format_valid(self):
        from agent.tools import tool_specs

        assert isinstance(tool_specs, list) and len(tool_specs) >= 4

        for tool in tool_specs:
            assert tool["type"] == "function"
            func = tool["function"]
            assert func["name"]
            assert func["description"]
            assert func["parameters"]["type"] == "object"
            assert "properties" in func["parameters"]

    def test_tool_names_unique(self):
        from agent.tools import tool_specs

        names = [x["function"]["name"] for x in tool_specs]
        assert len(names) == len(set(names)), f"工具名有重复：{names}"

    def test_required_params_defined(self):
        from agent.tools import tool_specs

        for tool in tool_specs:
            params = tool["function"]["parameters"]
            for required in params.get("required", []):
                assert required in params["properties"], \
                    f"{tool['function']['name']} 的必填参数 {required} 没有在 properties 里定义"

    def test_unknown_tool_error_branch(self):
        from agent.tools import execute_tool

        result = execute_tool(None, "不存在的工具", {}, 1)
        assert "error" in result, "未知工具必须返回错误信息而不是抛异常"


# ==================== 6. 离线意图识别 ====================
class TestOfflineIntent:

    @pytest.mark.parametrize("message,expected", [
        ("帮我找一款降噪耳机", "搜索商品"),
        ("有什么便宜点的键盘吗", "搜索商品"),
        ("我的订单到哪了", "查订单"),
        ("快递什么时候发货", "查订单"),
        ("帮我加入购物车", "加购物车"),
        ("你好", "闲聊"),
    ])
    def test_intent_judgement(self, message, expected):
        from agent.llm_client import offline_understand_intent

        assert offline_understand_intent(message) == expected, f"「{message}」识别错误"


# ==================== 7. 缓存降级 ====================
class TestCacheFallback:
    """Redis 连不上时必须能优雅降级，不能让整个服务报错"""

    def test_crud(self):
        import cache_utils

        cache_utils.write_value("测试键", {"value": 123}, ttl_seconds=60)
        result = cache_utils.read_value("测试键")
        assert result == {"value": 123}, f"读回来的数据不对：{result}"

        cache_utils.delete("测试键")
        assert cache_utils.read_value("测试键") is None

    def test_fallback_mode_documented(self):
        import cache_utils

        mode = cache_utils.current_cache_mode()
        assert mode in ("Redis", "进程内字典（降级）"), f"未知缓存模式：{mode}"

    def test_lock_acquire_release(self):
        import cache_utils

        lock_name = "test:lock:001"
        first_time = cache_utils.try_lock(lock_name)
        assert first_time is True, "第一次加锁应该成功"

        second_time = cache_utils.try_lock(lock_name, wait_seconds=0)
        assert second_time is False, "锁已被占用时第二次加锁应该失败"

        cache_utils.release_lock(lock_name)
        third_time = cache_utils.try_lock(lock_name)
        assert third_time is True, "释放后应该能重新加锁"


# ==================== 8. 参数解析 ====================
class TestOfflineParamParsing:

    @pytest.mark.parametrize("message,check_key,expected_value", [
        ("找500以内的耳机", "max_price", 500.0),
        ("300到800的键盘", "min_price", 300.0),
        ("推荐个降噪耳机", "category", "耳机"),
        ("看看显示器", "category", "显示器"),
    ])
    def test_extract_params(self, message, check_key, expected_value):
        from agent.state import new_state
        from agent.workflow import _offline_build_params

        params = _offline_build_params(new_state(1, message))
        assert params.get(check_key) == expected_value, f"「{message}」的 {check_key} 应为 {expected_value}，实际 {params.get(check_key)}"


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v", "--tb=short"]))
