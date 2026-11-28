# 交易入口告警台（演练）

Flask + SQLite 实现的演练告警台。值班员在网页上设定错误率阈值，逐分钟录入/更正
交易入口的请求数与失败数，可快进时钟；系统按窗口错误率自动开警/恢复，并列展示
每分钟判断与接警记录。指标补录或更正后，受影响的历史判断会被刷新，值班员能在
“判断变更记录”中看到哪些故障判断变了，在“接警记录”中查到当时收到的通知。
计划检修时可预设一段静默：静默期内告警判断照常进行，但接警通知暂停，期满或
提前解除时按当前状态补一条必要的通知。

## 运行

### Docker Compose（推荐）

```bash
docker compose up --build
# 打开 http://localhost:5000
```

数据持久化在命名卷 `drill-data`（容器内 `/data/drill.db`）。

### 本地运行

```bash
pip install -r requirements.txt
python -m app.app          # 默认监听 0.0.0.0:5000，DB 在 ./data/drill.db
# 可用环境变量覆盖：PORT、DRILL_DB、SECRET_KEY
```

## 口径与规则

- **计时**：演练时钟以分钟序号计时，第 0 分钟为第一个被结算的分钟；只能通过
  “快进时钟”推进，逐分钟结算。
- **窗口**：第 T 分钟结算时，5 分钟窗口 = 第 T-4~T 分钟，30 分钟窗口 =
  第 T-29~T 分钟（均含 T）。窗口错误率 = 窗口内失败总数 ÷ 请求总数。
- **开警**：两窗错误率均 **>** 阈值（等于阈值不算超）。
- **恢复**：两窗齐全且均有请求时，任一窗未超阈值即恢复。
- **数据不足**：窗口内缺分钟（含演练开始前不存在的分钟，因此第 0~28 分钟的
  30 分钟窗口必然不齐）或任一窗请求总数为 0 时，该分钟判“数据不足”，
  **告警状态保持上一分钟不变**。
- **通知**：
  - 快进结算：每分钟告警状态发生变化即记一条通知（来源：时钟结算）。
  - 补录/更正/调阈值：刷新受影响的历史判断并写入“判断变更记录”；
    **已发通知保留、过往分钟不补发**；仅当重算后的当前告警状态与记录不一致时，
    在当前分钟追加一条通知（来源：补录/更正 或 阈值调整）。
- **静默（计划检修）**：值班员可在告警台为每场演练预设一段静默，区间
  `[start, end)`，**含起点、不含终点**；预设时起点与终点都必须尚未结算
  （严格大于当前分钟）。
  - 静默期间**只暂停新增接警记录**：逐分钟结算照常进行、告警状态照常更新；
    补录/更正/调阈值照常重算；若当前分钟仍在静默区间内，重算引起的状态变化也
    不追加通知。
  - **快进经过终点**：先结算第 `end` 分钟，再核对“当前告警状态”与
    **最后一条通知所报的状态**（从未通知按正常算），不同才记一条对应的
    开警/恢复（来源：静默到期），随后恢复接警。对照的是最后一条通知的状态，
    不是静默开始前的判断状态。
  - **提前解除**：仅在静默生效后（当前分钟 ≥ 起点）可解除；按解除时的当前
    状态与最后一条通知核对，不同才记一条（来源：解除静默）。重复解除不产生
    通知，只提示“当前没有生效中的静默”。
  - 静默状态持久化在 `state` 表，重启后延续；**重置演练清除静默设置**。
- **原子性**：每个操作（录入/更正、快进、调阈值、预设静默、解除静默、重置）
  都在一个 SQLite 事务内完成，操作数据、静默状态、当前告警状态与新增通知
  一同生效或一同回滚。

## 实现

```
app/
  logic.py   核心：窗口聚合、单分钟判断、快进结算、历史重算、静默核对（纯函数 + DB 操作）
  db.py      SQLite 连接、建表、旧库补列迁移、BEGIN IMMEDIATE 事务助手
  app.py     Flask 工厂、路由、输入校验、模板助手
  templates/index.html  单页：状态横幅 + 五个操作表单 + 判断/通知并列展示
tests/test_drill.py     27 个自测用例（pytest，HTTP 层 + 纯逻辑层 + 迁移）
Dockerfile / docker-compose.yml
```

**存储**（SQLite，5 张表）：

| 表 | 内容 |
|---|---|
| `state` | 单行：是否开始、阈值、当前分钟、当前告警状态，静默起止/生效/已解除标记 |
| `metrics` | 每分钟请求数/失败数（录入即 upsert） |
| `judgments` | 每分钟两窗聚合结果、判断、结算后告警状态、该分钟是否静默 |
| `notifications` | 接警记录：分钟、旧状态→新状态、来源（settle/correction/threshold/silence_end/silence_release）、记录时间 |
| `judgment_changes` | 判断变更记录：重算前后判断/状态不一致的分钟及原因 |

**关键流程**：

- 快进 `advance(n)`：对 `now+1 .. now+n` 逐分钟 `judge()`；静默区间内的分钟
  照常写入判断与告警状态但不写通知；结算到终点 `end` 时按“当前状态 vs
  最后通知状态”核对，不同则补一条（`silence_end`）并关闭静默。
- 补录/更正 `upsert_metric(m)`：upsert 后从第 m 分钟起重算到当前分钟
  （`_recompute_from`），逐分钟对比旧判断，差异写入 `judgment_changes`；
  重算只更新判断表，最后比对“当前告警状态”，不一致且当前分钟不在静默区间内
  才追加一条通知。历史分钟的静默标记沿用当初结算时的记录，不追溯改写。
- 调阈值：更新后等价于从第 0 分钟起重算。
- 预设静默 `set_silence(start, end)` / 解除 `release_silence()`：校验后写
  `state`；解除时若状态与最后通知不同，补一条 `silence_release`。

## 实测

### 自动化：27 个用例全部通过

```
$ python -m pytest tests/ -v
tests/test_drill.py::test_window_stats_and_judge_units PASSED
tests/test_drill.py::test_open_alert_after_windows_fill PASSED
tests/test_drill.py::test_recover_when_short_window_drops PASSED
tests/test_drill.py::test_missing_minutes_keep_state_and_no_notification PASSED
tests/test_drill.py::test_zero_request_window_is_insufficient PASSED
tests/test_drill.py::test_backfill_missing_minutes_triggers_single_notification PASSED
tests/test_drill.py::test_correction_changes_current_state_single_notification PASSED
tests/test_drill.py::test_correction_of_history_no_current_change_no_notification PASSED
tests/test_drill.py::test_fast_forward_settles_each_minute PASSED
tests/test_drill.py::test_interleaved_correction_and_advance PASSED
tests/test_drill.py::test_threshold_update_recomputes_all PASSED
tests/test_drill.py::test_validation_and_atomicity PASSED
tests/test_drill.py::test_reset_clears_everything PASSED
tests/test_drill.py::test_silence_end_during_fast_forward PASSED
tests/test_drill.py::test_silence_end_no_notification_when_state_matches_last_notification PASSED
tests/test_drill.py::test_silence_end_without_prior_notification_counts_as_ok PASSED
tests/test_drill.py::test_silence_pauses_only_notifications PASSED
tests/test_drill.py::test_early_release_active_silence PASSED
tests/test_drill.py::test_release_when_state_matches_last_notification PASSED
tests/test_drill.py::test_correction_and_release_interleaved PASSED
tests/test_drill.py::test_silence_validation PASSED
tests/test_drill.py::test_silence_survives_restart PASSED
tests/test_drill.py::test_silence_pending_does_not_affect_minutes_before_start PASSED
tests/test_drill.py::test_release_is_atomic PASSED
tests/test_drill.py::test_advance_is_atomic_across_silence PASSED
tests/test_drill.py::test_schema_migrates_old_database PASSED
tests/test_drill.py::test_reset_clears_silence PASSED
============================== 27 passed in 8.11s ==============================
```

覆盖点：

- **开警/恢复**：0~29 分钟错误率 0.6（阈值 0.5），第 29 分钟两窗齐全开警；
  后续失败归零，第 30 分钟 5 分钟窗降至 0.48 即恢复。
- **数据不足**：缺分钟、窗口零请求均判数据不足且状态保持、无通知；
  错误率恰等于阈值不算超。
- **补录**：先空跑 30 分钟再补录 0~29 分钟数据，只在当前状态翻转时产生
  1 条通知（来源：补录/更正），过往分钟不补发。
- **更正**：更正第 29 分钟使当前状态开警（1 条通知）；更正第 27 分钟只翻转
  第 31 分钟的历史判断、当前状态不变（0 条新通知，已发 2 条保留，
  变更记录可查）。
- **快进**：一次快进 40 分钟，通知逐分钟结算在第 29、30 分钟。
- **交错**：更正→快进→补录交错，最终通知为
  `29 开警(结算) / 30 恢复(结算) / 39 开警(补录更正)`，与逐分钟推演一致。
- **校验与原子性**：未开始先录入/快进、失败数>请求数、阈值越界等均拒绝且
  不落任何数据；重置清空全部表。
- **静默·快进跨越**：第 29 分钟开警后预设 `[30,35)`，30~34 分钟静默结算
  （`judgments.silenced=1`）不发通知；第 35 分钟先结算再与最后通知（告警）
  核对，状态已恢复为正常 → 补 1 条 `35 恢复(静默到期)`；之后恢复接警，
  第 65 分钟重新开警正常通知。
- **静默·无需补发**：静默期恢复又开警，终点时当前状态仍等于最后通知所报
  状态时**不重复通知**；从未通知时按正常算，终点对告警状态补一条开警。
- **静默·只停接警**：静默中判断照常写入、补录/更正/调阈值照常重算；
  当前分钟在区间内时状态变化不追加通知（更正与调阈值两个方向均验证）。
- **静默·提前解除**：生效中解除按解放时状态核对，补 `34 恢复(解除静默)`；
  重复解除不产生通知；解除后接警恢复，后续更正正常追加通知。
- **静默·交错**：静默中更正使状态翻为告警（不通知），解除时与最后通知一致
  → 不补；解除后再更正使状态恢复 → 正常追加。
- **静默·校验/持久化**：起点须尚未结算、终点须大于起点、负数/未开始被拒、
  不允许叠设两段静默、生效前不可解除；重启（同一 DB 重建应用）后静默延续；
  预设尚未生效时起点之前的分钟仍正常通知；重置清除静默设置。
- **原子性**：注入写通知失败，验证解除静默与快进跨终点两种操作的状态、
  判断、通知全部回滚，重试成功。
- **旧库迁移**：旧版无静默列的库启动自动补列，原数据保留。

### 手工冒烟（真实 HTTP 服务，`python -m app.app`）

1. `POST /start threshold=0.5` → 演练开始（阈值支持百分数写法）。
2. 录入 0~29 分钟 `10/6`，`POST /advance steps=30` → 横幅“告警中”，
   第 29 分钟行显示 `30/50 = 60.00%`、`180/300 = 60.00%`、判断“告警”，
   接警记录新增“开警（正常→告警中）· 时钟结算”。
3. `POST /silence start=30 end=35` → 横幅“静默 第 30~34 分钟 · 待生效”。
4. 录入 30~39 分钟 `10/0`，`POST /advance steps=10` → 第 30~34 分钟行标
   “静默中”，状态已恢复但不发通知；第 35 分钟结算后补
   “恢复（告警中→正常）· 静默到期”，横幅“已到期”。
5. 另起一轮：`POST /silence start=30 end=40`，快进到第 34 分钟后
   `POST /silence/release` → 横幅“已提前解除”，接警记录补
   “恢复（告警中→正常）· 解除静默”；再点一次提示“当前没有生效中的静默”，
   通知条数不变。
6. 更早一轮冒烟（无静默）：空跑 5 分钟后补录 30~34 分钟 `100/0` → 横幅恢复，
   接警记录记“恢复 · 补录/更正”（当前第 34 分钟），判断变更记录出现
   第 30、31 分钟“数据不足→告警”、第 32~34 分钟“数据不足→正常”。


## 余项与限制

- **窗口口径**：要求窗口完全齐全才可判。演练开始后的前 29 分钟 30 分钟窗口
  必然不齐，因此最早第 29 分钟才可能开警；如需“窗口不足时按已有分钟估算”，
  需改 `logic.window_stats` 并另行确认口径。
- **单演练、无鉴权**：同一时刻只支持一场演练（重来需重置）；页面无登录认证，
  仅限内网演练使用。`SECRET_KEY` 请通过环境变量替换。
- **通知仅站内记录**：通知只落库并在页面展示，未对接短信/IM/电话外呼；
  表结构已含分钟、状态迁移、来源，可据此扩展外发。
- **性能**：重算与快进为逐分钟串行计算，单次快进上限 10000 分钟；
  判断/通知/变更列表页面各展示最近 300/200/200 条（数据库全量保留）。
- **时钟**：演练时钟完全由“快进”驱动，不与真实时间挂钩；通知上的
  `created_at` 是记录写入的墙钟时间，分钟序号才是演练时间。
- **静默口径**：
  - 一次只保留一段静默（待生效/生效中不可再预设）；设定后修改需先解除或等
    其到期，尚未提供“编辑静默”入口。
  - 静默生效前不可提前解除（会提示“尚未生效”）；到期与解除均只补一条通知，
    不补发静默期间的逐分钟状态迁移。
  - “最后一条通知所报的状态”按通知表最大 id 取，从未通知按正常。
    若在**已通知为告警**、随后静默期内恢复的情况下，解除/到期会补一条恢复；
    若静默期内状态来回多次，最终只按终态补一条。
  - 静默只影响通知，不影响判断与“判断变更记录”；历史分钟的
    `judgments.silenced` 保留结算当时的标记，不随后续解除/到期改写。
- **本交付环境无 Docker 守护进程**（`docker`/`podman` 命令与 socket 均不存在，
  用户命名空间也被禁用），因此 `docker compose up --build` 未能在此环境实际执行；
  `docker-compose.yml` 已用 YAML 解析器校验、`Dockerfile` 与 `requirements.txt`
  已逐项静态核对。等价验证方式是按镜像内的同一命令在本地启动：
  `DRILL_DB=/tmp/drill-demo/drill.db python3 -m app.app`（Flask + SQLite，
  仅依赖 `flask`），并已按下面的 HTTP 流程在真实服务上逐项演示。
