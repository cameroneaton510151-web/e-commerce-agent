---
AIGC:
    Label: "1"
    ContentProducer: 001191440300708461136T1XGW3
    ProduceID: d395bae86d72a7602bf70095c3493e3a_f7a670fef4c411f1b65e52540072b1e8
    ReservedCode1: amlGKXZkLfXC7zB9Mho/WV4BzSAwfoaGSSMMh6aPEzqt8EMvBSu7PwkNLnTgU24mclOqnuCYij4Au3v+pDwEEP36H7kaTXb5WVhILHZQmGRbvct6Dz4BZHMjryTjRaV366T3SBSWCOaoY+ILtqatBhB+WFmgItpdrLcQSJGJy43i3d7hvwHfAkjkp7s=
    ContentPropagator: 001191440300708461136T1XGW3
    PropagateID: d395bae86d72a7602bf70095c3493e3a_f7a670fef4c411f1b65e52540072b1e8
    ReservedCode2: amlGKXZkLfXC7zB9Mho/WV4BzSAwfoaGSSMMh6aPEzqt8EMvBSu7PwkNLnTgU24mclOqnuCYij4Au3v+pDwEEP36H7kaTXb5WVhILHZQmGRbvct6Dz4BZHMjryTjRaV366T3SBSWCOaoY+ILtqatBhB+WFmgItpdrLcQSJGJy43i3d7hvwHfAkjkp7s=
---

# RAG 商品检索接入说明

> 面向：需要了解「Agent 的商品搜索到底走哪条路、RAG 怎么接进去、效果如何、边界在哪」的维护者与评审者。
> 现状：`agent/tools.py` 的 `tool_search_products` 已改为**RAG 优先 + SQL LIKE 兜底**，索引文件 `03_数据\商品检索索引.pkl` 已用真实数据重建并在用。
> 日期：2026-12-11　｜　数据源：MySQL `127.0.0.1:3307/dianshang`，在售商品 56 条

---

## 1. 为什么接这一步

改造前 `rag/` 目录里有完整的索引构建与检索代码，但 **Agent 从未调用它**：`tool_search_products` 只做 SQL `LIKE` 模糊匹配，而 `03_数据\商品检索索引.pkl` 根本不存在。也就是说 RAG 处于「有代码、没数据、没入口」的状态，语义检索能力等于零。

直观后果是**口语化需求全部搜不到**：

| 用户说法 | 原有 LIKE 命中 |
|---|---|
| 打游戏不卡的耳机 | **0** |
| 戴着耳朵不疼的耳机 | **0** |

标题和卖点里不存在这些连续子串，`LIKE '%打游戏不卡的耳机%'` 必然全军覆没。RAG 要解决的正是这一段：把「低延迟 60ms」「久戴不痛」这类卖点描述与口语需求对上。

---

## 2. 改了什么

| 文件 | 改动 | 目的 |
|---|---|---|
| `agent/tools.py` | `tool_search_products` 改为「RAG 优先 + SQL LIKE 兜底」；新增 `_rag_search_candidates`、`_to_product_dict`；新增常量 `RAG_RECALL_FACTOR = 3`、`RAG_RECALL_MAX = 50` | 让 Agent 的商品搜索真正用上语义检索 |
| `rag/index_builder.py` | 自检块三处修正：`from rag.retrieve` → `from rag.retriever`；`item['相关度']` → `item['relevance']`；`index.get('词表大小')` → `index.get('vocab_size')` | 自检跑不通，索引无法验证 |
| `03_数据\商品检索索引.pkl` | 重新构建：**56 个商品 / 词表 2836 维 / 151.3 KB** | 索引文件此前不存在，RAG 实际不可用 |

检索算法与融合权重（`0.7 × 文本相似度 + 0.3 × 库存归一化`）**未做任何改动**，本次只做「接线 + 修自检 + 建索引」。

---

## 3. 调用链（改造后）

```
tool_search_products(keyword, category, min_price, max_price, count)
   │
   ├─ 有关键词 → _rag_search_candidates
   │     1. rag.retriever.search_products（结构化过滤 → TF-IDF 余弦召回 → 融合排序）
   │        召回放大 count×3（上限 50），留给校验环节淘汰
   │     2. 剔除 relevance == 0 的纯「库存热度」噪声（与查询零重叠）
   │     3. 回数据库按 product_id 校验：is_on_sale == 1、价格区间以库中最新值为准
   │     4. 按 RAG 相关度顺序截断到 count
   │     返回 search_mode = "rag"
   │
   └─ 无关键词 / 索引缺失 / 检索异常 / 校验后为空 → 原有 SQL LIKE 模糊匹配
         返回 search_mode = "keyword"
```

**降级是自动且静默的**：索引文件被移走、`rag` 模块 import 失败、检索抛异常、校验后候选为空，四条路径都回到改造前的 `LIKE` 行为，Agent 不会因此报错。

**兼容性**：返回结构仍为

```json
{"found_count": 0, "products": [{"product_id": 0, "title": "", "category": "", "price": 0, "stock": 0, "brand": "", "selling_points": ""}]}
```

仅**追加**两个字段——单个商品的 `relevance` 与顶层的 `search_mode`。`agent/workflow.py` 的 `result.get("products")`、`agent/llm_client.py` 的离线回复、`execute_tool` 的截断逻辑均不受影响。

---

## 4. 检索效果对比（count=5）

### 4.1 「打游戏不卡的耳机」（非精确关键词）

| 方式 | 命中数 | 结果 |
|---|---|---|
| 原有 LIKE | **0** | 标题/卖点里没有这个连续子串 |
| RAG | 5 | 星辰手机 X6（0.254）、电竞游戏手机（0.203）、**gamex电竞低延迟耳机（0.186）**、游戏条形音箱（0.123）、旗舰真无线耳机（0.091） |

卖点里的「低延迟 60ms」被匹配上了，口语需求第一次有了召回——这正是「RAG 构建商品知识库」要解决的问题。

### 4.2 「戴着耳朵不疼的耳机」

| 方式 | 命中数 | 结果 |
|---|---|---|
| 原有 LIKE | **0** | 无连续子串命中 |
| RAG | 5 | 会议降噪耳麦（0.223）、声控头戴式降噪耳机（0.117）、旗舰真无线耳机（0.095）、木声HiFi有线耳机（0.087）、折叠屏手机 Fold（0.020） |

### 4.3 「降噪耳机」（精确关键词，验证不劣化）

| 方式 | 命中数 | 结果 |
|---|---|---|
| 原有 LIKE | 2 | 星海入门降噪耳机（249 元）、声控头戴式降噪耳机（1299 元） |
| RAG | 5 | 声控头戴式降噪耳机（0.300）、会议降噪耳麦（0.165）、旗舰真无线耳机（0.128）、星海入门降噪耳机（0.331）、睡眠专用耳机（0.189） |

精确关键词下 RAG 结果**完整覆盖** LIKE 的全部命中并做了扩展，没有出现召回倒退。

---

## 5. 验证结论

| 验证项 | 做法 | 结论 |
|---|---|---|
| 索引可用 | `python rag\index_builder.py` 自检 | 输出 `[建索引] 成功：56 个商品，词表 2836 维`，落盘键名 `vectorizer` / `matrix` / `Product` / `vocab_size` |
| 索引缺失降级 | 移走 `商品检索索引.pkl` 后调用工具 | `search_mode=keyword`，结果与改造前一致 |
| 下架校验 | 把 RAG 第 1 名商品临时置为下架（未提交事务） | 工具返回结果中该商品被剔除 |
| 价格校验 | 库中某商品改价 3699 → 1.0（索引仍是旧价） | 工具返回 1.0，价格以数据库为准 |
| 回归测试 | `02_测试与压测\test_core_logic.py` 等 | 27 项通过；`test_auth.py` / `test_startup_checks.py` / `test_version_trace.py` 52 项通过 |
| Agent 端到端 | 「我想要一个打游戏不卡的耳机，预算500以内」 | 意图「搜索商品」→ `search_mode=rag` → 返回 gamex电竞低延迟耳机 399 元 → 回复文案正常生成 |

---

## 6. 已知局限

1. **字符 n-gram 分不清品类**。「打游戏不卡的耳机」里「游戏」二字让手机类目商品也能拿到较高分（星辰手机 X6 0.254 排第一），因为索引文本只拼了标题+类目+品牌+卖点，TF-IDF 没有品类先验。改进方向是换句向量模型（如 `bge-small-zh`）或给类目加权重——属于算法改造，本次按要求不动。
2. **融合分里 0.3 的库存项会压过文本相关性**。「降噪耳机」查询中文本相关度最高的星海入门降噪耳机（0.331）排在第 4，因为库存多导致热度分低。若目标是纯相关性排序，权重应调成 `1.0 / 0`，属调参范畴，本次未改。
3. **索引是离线快照**。商品改价/下架后需重跑 `rag\index_builder.py`。为防脏数据，工具层已做「回数据库校验在售状态与价格库存」兜底，索引只负责相关性与排序。

---

## 7. 复现方式

```powershell
cd %USERPROFILE%\Desktop\电商项目\01_项目源码
%USERPROFILE%\Desktop\电商项目\00_运行环境\python虚拟环境\Scripts\python.exe rag\index_builder.py
%USERPROFILE%\Desktop\电商项目\00_运行环境\python虚拟环境\Scripts\python.exe 02_测试与压测\test_core_logic.py
```

前置条件：MySQL 3307、Redis 6380 均在监听；`config.py` 的 `MYSQL_URL` 指向 `127.0.0.1:3307/dianshang`。
*（内容由AI生成，仅供参考）*
