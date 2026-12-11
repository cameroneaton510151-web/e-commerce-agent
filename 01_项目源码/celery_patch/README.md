---
AIGC:
    Label: "1"
    ContentProducer: 001191440300708461136T1XGW3
    ProduceID: d395bae86d72a7602bf70095c3493e3a_1e8049f4f4d711f1b65e52540072b1e8
    ReservedCode1: 8q04RB+MGw/N1RBepC/DdCEh0FuOec3zyuwUPDnnborsm0YjMFwUFa2Yp1lsn53SXLWZRZZ8yUjtgpLTc6RQTgZUjbo4cdnf6HBTA9DhjZ+IJJi2mehWXNj4P/32VsQ4P9IM2eienpOLoPx5zFpZoqoI08/uX6CBx+ohhCgAtB9wbv9WTXu/v2lJVRk=
    ContentPropagator: 001191440300708461136T1XGW3
    PropagateID: d395bae86d72a7602bf70095c3493e3a_1e8049f4f4d711f1b65e52540072b1e8
    ReservedCode2: 8q04RB+MGw/N1RBepC/DdCEh0FuOec3zyuwUPDnnborsm0YjMFwUFa2Yp1lsn53SXLWZRZZ8yUjtgpLTc6RQTgZUjbo4cdnf6HBTA9DhjZ+IJJi2mehWXNj4P/32VsQ4P9IM2eienpOLoPx5zFpZoqoI08/uX6CBx+ohhCgAtB9wbv9WTXu/v2lJVRk=
---

# Celery 源码级二开补丁（留档）

本目录是**本项目对 Celery 5.7.0 的定制文件镜像**，不是可独立运行的模块。

## 为什么单独放这里

`00_运行环境/celery-5.7.0-src/` 里是 Celery 官方源码的解压副本（861 个文件），
属于运行环境依赖而非项目代码，已通过 `.gitignore` 排除，不再纳入版本库。
但其中有两个文件是本项目亲手写的定制扩展，必须留档，否则一旦源码副本被删除或
重新解压，这部分代码就彻底丢失。因此把它们单独放进来跟踪。

## 两个文件是什么

| 文件 | 作用 |
| --- | --- |
| `redis_beat.py` | `RedisScheduler`：把 Beat 调度表持久化到 Redis，带 `version` 单调计数，外部增删改任务后下一个 tick 内生效，无需重启 beat |
| `redis_lua_compat.py` | Redis 5.0 兼容层：修掉 kombu 5.7 用到的 `ZADD ... GT` / `ZRANGE ... BYSCORE REV`（Redis 6.2+ 语法），并把 redis-py 8.x 强制回 RESP2，消除 `HELLO` 命令告警 |

详细设计见 `04_文档/Celery二开说明.md`。

## 运行时加载的是哪一份

Celery 以 **editable（可编辑）方式**安装，指向 `00_运行环境/celery-5.7.0-src`：

```
虚拟环境/Lib/site-packages/__editable__.celery-5.7.0.pth
```

因此运行时实际加载的是：

```
00_运行环境/celery-5.7.0-src/celery/contrib/redis_beat.py
00_运行环境/celery-5.7.0-src/celery/contrib/redis_lua_compat.py
```

**本目录只是版本留档，不参与 import。** 请勿把本目录加入 `PYTHONPATH`。

## 修改补丁时怎么做

1. 先改 `00_运行环境/celery-5.7.0-src/celery/contrib/` 下的实际文件并跑回归测试；
2. 验证通过后，把文件复制回本目录，保持两边一致；
3. 提交时只需提交本目录的变更（`00_运行环境` 已被忽略）。

## 重建运行环境时怎么做

```powershell
# 1. 重新解压 celery 5.7.0 官方源码到 00_运行环境/celery-5.7.0-src
# 2. 可编辑安装
pip install -e 00_运行环境/celery-5.7.0-src
# 3. 把本目录的两个文件覆盖回去
Copy-Item 01_项目源码/celery_patch/*.py 00_运行环境/celery-5.7.0-src/celery/contrib/ -Force
```
*（内容由AI生成，仅供参考）*
