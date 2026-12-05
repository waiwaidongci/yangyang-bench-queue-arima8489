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

### 两台试换等候预测（封存盲测与换版配对）

两台练习台（`copper`、`tin`）并行做候位等待预测时，模型换版走独立的封存盲测台账，规则在 `backend/src/domain/trial.py`（纯标准库，无数据库依赖），表结构在 `backend/migrations/002_trial_swap_ledger.sql`。

- **开档前封存**：每个档（`round_id`，或用 `window_index` 定位）开档前，各模型只用当时已到实绩给出两台预测，`POST /api/trial-swaps/{id}/seals` 写入后按 `(board, round, model)` 不可变封存，内容哈希 `seal_digest` 一并落库。重试同一载荷返回原封存（`idempotent_replay=true`）；同键不同内容返回 `409 seal_conflict`，任何重试都不覆盖原预报。首个台实绩到达后封存窗口关闭，新模型补封返回 `409 seal_closed_after_actuals`（原封存的幂等重试除外）。
- **两台齐了才计分**：`POST /api/trial-swaps/{id}/actuals` 逐台补实绩；同一档两台实绩齐全后才为该档全部封存生成逐台绝对误差（`trial_scores`）。只到一台时 `scored=false` 并回 `missing_benches`，可显式 `POST .../rounds/{round_id}/score`。
- **换版门槛**：`POST /api/trial-swaps/{id}/swaps` 以**当前在用模型**为配对基准，取两模型都有封存且两台都已计分的共同档；至少 **4 个共同档**，且候选在**两台的平均绝对误差都严格下降**（持平不算下降）才换。不满足返回 `409 swap_gate_not_met`，响应体带完整 `evaluation`（共同档号、各台 MAE、blockers），状态不变。
- **换版后的配对延续**：一个候选先接替在用模型后，其余候选自动改与接替者比较（`GET .../pairings?candidate=C2` 即对当前 incumbent）。换版前封存的共同盲测档只要双方都有封存就仍计入新配对——共同档按封存交集计算，与换版时间线无关。每次换版在 `trial_swaps` 快照当时配对依据：`pairing_key`、共同档号、各台候选/在用 MAE、逐档逐台误差与双方 `seal_digest`；`GET .../swaps/{swap_id}`（别名 `.../swaps/{id}/basis`、`.../swap-decisions/{id}`）与 `GET .../ledger` 可回读。
- **并发换版**：换版事务对 `trial_boards` 行 `FOR UPDATE` 串行化，门槛在提交时按**实际替下的模型**重算；两个并发候选无论谁先提交，后一个的配对依据都指向当时真正的在用模型，换版链逐环可查。`Idempotency-Key` 与请求体 `request_key` 均可重放同一换版决定。

主要路由（经网关前缀同为 `/api/...`）：

| 动作 | 路由 | 角色 |
|---|---|---|
| 建板 / 列表 | `POST/GET /api/trial-swaps` | analyst 建，登录可读 |
| 总览与各候选当前配对 | `GET /api/trial-swaps/{id}`、`GET .../pairings` | 登录可读 |
| 封存预报 | `POST .../seals`（别名 `/seal`、`/forecasts`、`/predictions`；根别名 `/api/trial-swap`、`/api/trials`） | analyst |
| 补台实绩 | `POST .../actuals`（别名 `/actual`、`/observations`、`/wait-actuals`） | analyst |
| 档详情 / 计分 | `GET .../rounds/{round}`、`POST .../rounds/{round}/score` | 读 / analyst |
| 执行换版 | `POST .../swaps`（别名 `/swap`、`/replace`、`/promote`） | analyst 或 reviewer |
| 换版列表 / 配对依据回读 | `GET .../swaps`、`GET .../swaps/{swap_id}` | 登录可读 |
| 全量台账回读 | `GET .../ledger`（别名 `/readback`） | 登录可读 |
| 行数据重放 | `POST .../replay`（`rows` + `predictors`，预测器名 `last_value`、`trailing_mean_3`、`arima_order_1..3`） | analyst |

`GET /api/workflow` 的 `trial_swap` 段列出全部路由、别名与规则常量。`SEED_DEMO=true` 启动时会幂等准备演示板 `puan-two-bench-trial-B41`（5 个共同盲测档、15 条封存、30 条计分、两次换版：`candidate-ar2` 替下 `incumbent-persistence`，`candidate-ma3` 再与接替者 `candidate-ar2` 比较并换版），也可在容器内 `python -m scripts.seed_trial` 单独重跑。规则规格测试在 `backend/tests/test_trial_swap.py`（18 个用例，含封存不可覆盖、两台齐计分、4 档双台 MAE、换版配对延续、并发换版链与重放），在 `backend/` 下执行 `pytest tests/test_trial_swap.py -v`。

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

- `backend/src/domain/` 定义观测、算法、复核门槛和样本；`domain/trial.py`（及兼容别名 `trial_swap.py`、`swap.py`）实现两台封存盲测、双台 MAE 换版门槛、配对延续与并发换版依据。
- `backend/src/routes/`、`schemas/`、`services/`、`models/` 分别处理 HTTP、数据结构、业务和查询；`routes/trials.py`、`services/trials.py`、`models/trials.py` 与迁移 `002_trial_swap_ledger.sql` 是试换台账子系统，`backend/tests/test_trial_swap.py` 是其无数据库依赖的规格测试。
- `backend/src/worker.py` 执行后台任务。PostgreSQL 保存队列和领取租约，Redis 加速唤醒并执行请求配额。
- `backend/migrations/` 保存数据库约束。角色、作业状态及审核枚举同时见 `backend/src/enums.py`。

本地开发使用 Python 3.11.2，容器构建时验证补丁版本。安装 `backend/requirements.txt` 并设置 `DATABASE_URL`、`REDIS_URL`、`JWT_SECRET` 后，在 `backend/` 执行 `uvicorn src.app:app` 及 `python -m src.worker`。也可以直接通过 Compose 验证完整工作流。

License: MIT
