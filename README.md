# 交易入口告警台（演练）

Flask + SQLite 实现的演练告警台。值班员在网页上设定错误率阈值，逐分钟录入/更正
交易入口的请求数与失败数，可快进时钟；系统按窗口错误率自动开警/恢复，并列展示
每分钟判断与接警记录。指标补录或更正后，受影响的历史判断会被刷新，值班员能在
“判断变更记录”中看到哪些故障判断变了，在“接警记录”中查到当时收到的通知。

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
- **原子性**：每个操作（录入/更正、快进、调阈值、重置）都在一个 SQLite 事务内
  完成，操作数据、当前告警状态与新增通知一同生效或一同回滚。

## 实现

```
app/
  logic.py   核心：窗口聚合、单分钟判断、快进结算、历史重算（纯函数 + DB 操作）
  db.py      SQLite 连接、建表、BEGIN IMMEDIATE 事务助手
  app.py     Flask 工厂、路由、输入校验、模板助手
  templates/index.html  单页：状态横幅 + 四个操作表单 + 判断/通知并列展示
tests/test_drill.py     13 个自测用例（pytest，HTTP 层 + 纯逻辑层）
Dockerfile / docker-compose.yml
```

**存储**（SQLite，5 张表）：

| 表 | 内容 |
|---|---|
| `state` | 单行：是否开始、阈值、当前分钟、当前告警状态 |
| `metrics` | 每分钟请求数/失败数（录入即 upsert） |
| `judgments` | 每分钟两窗聚合结果、判断（OK/ALERT/INSUFFICIENT）、结算后告警状态 |
| `notifications` | 接警记录：分钟、旧状态→新状态、来源、记录时间 |
| `judgment_changes` | 判断变更记录：重算前后判断/状态不一致的分钟及原因 |

**关键流程**：

- 快进 `advance(n)`：对 `now+1 .. now+n` 逐分钟 `judge()`，状态翻转即写通知。
- 补录/更正 `upsert_metric(m)`：upsert 后从第 m 分钟起重算到当前分钟
  （`_recompute_from`），逐分钟对比旧判断，差异写入 `judgment_changes`；
  重算只更新判断表，最后比对“当前告警状态”，不一致才追加一条通知。
- 调阈值：更新后等价于从第 0 分钟起重算。

## 实测

### 自动化：13 个用例全部通过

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
============================== 13 passed in 3.35s ==============================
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

### 手工冒烟（真实 HTTP 服务，`python -m app.app`）

1. `POST /start threshold=5%` → 演练开始（阈值支持百分数写法）。
2. 录入 0~29 分钟 `100/10`，`POST /advance steps=30` → 页面横幅“告警中”，
   第 29 分钟行显示 `50/500 = 10.00%`、`300/3000 = 10.00%`、判断“告警”，
   接警记录新增“开警（正常→告警中）· 时钟结算”。
3. `POST /advance steps=5`（无数据）→ 第 30~34 分钟显示“数据不足·缺分钟”，
   状态保持告警中，无新通知。
4. 补录 30~34 分钟 `100/0` → 横幅恢复“正常”，接警记录新增
   “恢复（告警中→正常）· 补录/更正”（记在当前第 34 分钟）；判断变更记录出现
   第 30、31 分钟“数据不足→告警”、第 32~34 分钟“数据不足→正常”等 7 行
   （含仅结算后状态变化的分钟）。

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
- **本交付环境无 Docker**，`Dockerfile`/`docker-compose.yml` 未实际构建，
  仅做静态核对；应用本体已通过等价的 `python -m app.app` 真实启动验证。
