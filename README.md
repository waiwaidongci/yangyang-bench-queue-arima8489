# 社区电子练习台空位等候排班

蒲岸社区电子制作屋三人预约组的纯后端工作流。两处无铅练习台每半小时登记首次候位等待。值班员过去照刚报出的等待时间调整下个时段，新到一批练习者时突增会传播到后续预约，闲时还会浪费支援工位。向接待窗口发布两台短期等待、排班缓冲和有限替补工位的开放建议。

## 本机启动

```bash
cp .env.example .env
python3 -c 'import pathlib,secrets; p=pathlib.Path(".env"); s=p.read_text(); p.write_text(s.replace("replace-with-a-random-string-of-32-or-more-characters",secrets.token_hex(32))); p.chmod(0o600)'
docker compose up -d --build --wait
curl --fail http://127.0.0.1:18329/healthz
curl --fail http://127.0.0.1:18329/api/workflow
```

直接访问 API 使用端口 19329，通过网关使用 18329，PostgreSQL 映射至 17829。所有对外端口绑定到回环地址。`/openapi.json` 提供请求与响应结构。Redis、PostgreSQL、API、后台作业和 Nginx 网关各自带健康检查。

首次启动会按 `SEED_DEMO=true` 准备 `puan-practice-waits-B41.csv` 的合成观测及三种角色。可在容器里执行 `docker compose exec -T backend python -m scripts.seed_demo` 重跑装载。密码 `Local-bench-2026!` 仅供本地演示。非演示部署应设置独立的 `JWT_SECRET` 和 `POSTGRES_PASSWORD`，禁用 `SEED_DEMO`，并按部署环境配置 TLS。手工清理使用 `docker compose down`。只有明确要清除本地数据时才加 `-v`。

| 用户 | 角色权限 |
|---|---|
| analyst | 导入观测、提交计算、浏览并下载已发布产物 |
| reviewer | 审核门槛、记录最终结论、读取审计、下载已发布产物 |
| reader | 查看观测、运行摘要和已发布产物 |

## 按班次交接

1. 分析员在 08:30 从 `POST /api/auth/login` 获得令牌。
2. 值班员通过 `GET /api/electronics-practice-bench-waits` 定位 `puan-practice-waits-B41.csv`。自有批次通过 `POST /api/electronics-practice-bench-waits` 以名称和 JSON 行导入。
3. 通过 `POST /api/runs` 提交 `dataset_id` 及可选 `parameters`。重复请求复用 `Idempotency-Key`。
4. 运行从 `queued` 进入 `running`，最终保存 `succeeded` 或 `failed`。使用 `GET /api/runs/{id}` 获取结果。该结果的 `handoff.review_ids` 列出待复核项。
5. 审核员检查 差分 ARIMA(p,1,1) 预测 指标 `rolling_wait_mae_minutes`。门槛为 ≤ 4.5，低质量输出只能拒绝。
6. 审核员向 `PUT /api/runs/{id}/review` 写入 `approve` 或 `reject` 及说明。
7. 下游从 `GET /api/runs/{id}/release` 取带输入 SHA-256 的发布清单，并从同前缀的 `release.csv` 获取观测级或特征级交付。

登录请求样例

```bash
curl --fail http://127.0.0.1:18329/api/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"username":"analyst","password":"Local-bench-2026!"}'
```

后续请求需提供 `Authorization: Bearer <access_token>`。读接口使用 `limit`、`offset` 分页。数据名称在同一工程内唯一，重复上传相同内容返回同一批次 ID。

## 容量约束交接

审批通过后，`GET /api/runs/{id}/release/bench-release-windows?capacity=5` 生成本班次计划。
容量接受 0–500 的整数。容量为 0 时交接项为空，同时保留本批的需求摘要。下游可用返回的输入 SHA-256 定位源批次。

### 练习台等候排班

社区值班员从 `puan-practice-waits-B41.csv` 汇入每台连续的半小时窗口，同一窗口编号在不同台代表同一时段。实际等待以分钟登记，未来窗口填零并标记是否有流动助教。首个预测周期之前每台至少 44 档实绩，未来每台最多 16 档。演示每台含 78 档实绩与 12 档计划。

在 `log1p` 等候时间上做一阶差分，按用户选定的 AR 阶数和一阶 MA 用条件残差平方和拟合。条件递推给出差分预测，再积分并转回分钟。每台最后 16 档划四个滚动留出区间，比较实测 MAE 与持平预测。按每台留出低估残差的第 80 百分位估算候位缓冲。未来未登记助教或预报超过十二档的时段先确认排期。

审核后每个 `capacity` 代表一名流动助教可支援的半小时班次。按带缓冲等待排序并将同一窗口去重，以免同一人被同时分到两台。交接分台班次、总助教分钟、未排及待确认编号。零次数时下发空清单。

## 观测与算法

每行均需提供批次内唯一的 `id`。范围、参数默认值和错误由 `/api/workflow` 与 API 共同约束。

| 字段 | 输入范围 |
|---|---|
| `bench` | 类别字符串 |
| `window_index` | 0–10000 |
| `helper_available` | 0–1 |
| `wait_minutes` | 0–180 |
| `observed` | 0–1 |

调优字段为 `ar_order`。可查阅 `backend/src/domain/algorithm.py` 中的拟合、指标和导出字段。`fixture.py` 固定模拟数据随机种子，作业保存输入哈希及算法参数。演示数据用于验证代码和交接流程，门槛为该模拟团队的验收设置。

## 源码

- `backend/src/domain/` 定义观测、算法、复核门槛和样本。
- `backend/src/routes/`、`schemas/`、`services/`、`models/` 分别处理 HTTP、数据结构、业务和查询。
- `backend/src/worker.py` 执行后台任务。PostgreSQL 保存队列和领取租约，Redis 加速唤醒并执行请求配额。
- `backend/migrations/` 保存数据库约束。角色、作业状态及审核枚举同时见 `backend/src/enums.py`。

本地开发使用 Python 3.11.2，容器构建时验证补丁版本。安装 `backend/requirements.txt` 并设置 `DATABASE_URL`、`REDIS_URL`、`JWT_SECRET` 后，在 `backend/` 执行 `uvicorn src.app:app` 及 `python -m src.worker`。也可以直接通过 Compose 验证完整工作流。

License: MIT
