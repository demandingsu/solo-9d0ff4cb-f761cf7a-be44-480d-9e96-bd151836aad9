# 步行赛计时 API（FastAPI + SQLite）

各计时站按 **选手号 + 本机毫秒时刻** 报打卡，服务端用本站时差把本机时刻
校正为主钟时刻，按必经站序自动重判最早完赛成绩。支持乱序补传、同站多刷、
裁判对单站时差定时更正（生效前后分别按旧时差/新时差判罚）。

## 判罚规则

- 校正时刻 `corrected_ms = local_ms + 本站生效时差 offset_ms`，全部为 Unix 毫秒整数。
- 从发令时刻起按站序（1 → N，末站即终点）各取一笔：
  - 第 1 站取校正时刻 **≥ 发令** 的最早一笔（发令前打卡弃用）；
  - 其后每站取校正时刻 **严格大于** 上一站所选时刻的最早一笔（相等不算）。
- 贪心取法使末站时刻最小，即返回 **最早完赛用时** = 末站校正时刻 − 发令时刻。
- 任一站凑不齐 → `dnf`，并列出缺失站；同时返回该选手全部原始打卡数。
- 原始打卡只追加、永不修改，同站多刷全部保留，重判时随时可重新选用。

## 整份榜单的快照语义（`GET /results`）

- 开始取数时一次性固定：发令时刻、站序、各站时差版本、全部已提交打卡。
- 整份榜单的判罚时刻只有一个：传了 `?at_ms=` 就用传入值，否则用本次取数时的
  主钟时刻；返回的每一行 `as_of_ms` 都相同。
- 取数开始后才提交的补传打卡或时差更正 **不进入本次榜单**，留到下一次查询；
  不会出现"前几名按旧时差、后几名按新时差"或"同一选手途中补一笔就变成绩"。
- 取数在单个只读事务内完成（显式 `BEGIN`，WAL 下读不阻塞写），保证多次
  `SELECT` 看到同一份已提交数据；写请求无需等待榜单算完。
- 榜单取数走独立的只读连接（`PRAGMA query_only`），不与写请求争锁；
  写路径仍是普通延迟事务，避免 WAL 下"读事务升级为写"导致的 `database is locked`。

## 时差更正语义

- 每站时差保留完整版本历史：`POST /admin/stations/{name}/offset` 追加新版本
  （`effective_from_ms` 缺省为当前时刻，也可指定未来时刻）。
- 查询时刻 `at_ms` 下，生效的是 `effective_from_ms <= at_ms` 的最新版本。
- **生效前**：照常收打卡，成绩按旧时差计算；**生效后**：以新时差对全部历史
  打卡（含待生效期间收下的）重判。
- 所有查询端点支持 `?at_ms=` 模拟任意时刻，便于裁判复核与演示。

## 接口一览（Swagger 演示在 `/docs`）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/admin/setup` | 初始化赛事：发令时刻 + 必经站序（末站为终点），重置旧数据 |
| POST | `/admin/stations/{station}/offset` | 裁判更正一站时差，可定时生效 |
| GET | `/race` | 赛事信息、站序、各站当前时差与版本历史 |
| POST | `/punches` | 上报单笔打卡（乱序补传、同站多刷均可） |
| POST | `/punches/batch` | 批量补传打卡 |
| GET | `/results/{bib}` | 单选手成绩：最早完赛用时 + 所用打卡 / DNF |
| GET | `/results` | 全部有打卡选手的成绩一览 |
| GET | `/punches/{bib}` | 选手全部原始打卡及当前校正时刻（审计） |
| GET | `/health` | 健康检查 |

## 用 Docker Compose 启动

```bash
docker compose up --build
# 打开 http://localhost:8000/docs  交互演示
```

SQLite 数据库存放在命名卷 `timing-data` 挂载的 `/data/timing.db`，
容器重启数据不丢；已开启 WAL、外键与 busy_timeout。

## 本地直接运行（无 Docker 时）

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
TIMING_DB_PATH=./data/timing.db uvicorn app.main:app --reload --port 8000
```

## 测试与端到端实测

```bash
pytest -q                      # 16 个规则/快照测试（独立临时库）
python scripts/e2e_demo.py     # 对 :8000 运行中的服务做完整场景实测
python scripts/concurrent_check.py  # 榜单出表途中并发补传 / 校时的一致性实测
python scripts/mixed_stress.py      # 读写混合压力，检查 5xx 与榜单内部一致性
```

`scripts/e2e_demo.py` 演练：乱序补传 → 同站多刷取最早链 → 未来生效的时差更正
→ 生效前旧时差查成绩 → 待生效期间继续收打卡 → 生效后新时差重判 → DNF → 原始审计
→ 榜单取数途中补传 / 校时不混入本次榜单。

## 目录结构

```
app/            FastAPI 应用（db 持久层 / services 判罚引擎 / main 路由 / schemas）
tests/          pytest 规则测试
scripts/        端到端实测脚本（仅标准库）
Dockerfile, docker-compose.yml, requirements.txt
```
