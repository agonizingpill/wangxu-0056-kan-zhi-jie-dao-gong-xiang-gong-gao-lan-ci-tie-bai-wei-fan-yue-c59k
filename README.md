# 刊值 · 街道共享公告栏磁贴摆位翻阅计量

文苑街角由四位社区人员轮管共享公告栏。常规活动贴和服务贴争抢视平位置，手工翻阅登记需要考虑进出客流，审批换人后容易倒置贴出顺序或压住应急磁槽。系统保存许可、物理槽宽、翻阅计量及回收凭据，用计数模型预估版位表现，签贴仍受次序、有效窗、槽位和实物冲突约束。数据为合成演示。

| 角色 | 职责 |
|---|---|
| operator | 开展示计划、估计、实物回收与计数 |
| admin | 登许可、参考计数、审签实物挂条 |
| viewer | 查看许可、版位模型和回收记录 |

1. 08:30 查看 `WY-STREET` 四条磁轨，`RAIL-911` 留应急。
2. 08:35 核对 `NOTE-A11` 与 `NOTE-A12` 的许可到点。
3. 08:40 按 160 位经过者建立展示计划。
4. 08:43 计算视平、中位及边缘位置的预期翻阅。
5. 08:45 对照早贴顺序先签 A11，普通贴不得占预留架。
6. 10:00 回收 A11 的实物、160 人和 32 次计数。
7. 10:03 更新 A12 模型后择可用宽槽，保留其新数据摘要和签号。
8. 11:00 回写 A12 的回收时钟和计数。

## 启动与使用

```sh
cp .env.example .env
docker compose config --quiet
docker compose up -d --build --wait
docker compose exec -T backend python -m scripts.seed_demo
```

查 `docker compose port gateway 80`、 `GET /health` 和 `GET /openapi.json`。 `POST /auth/login` 接受 `username`、`password`，之后用 Bearer Token。演示 `admin`、`operator`、`viewer` 的密码分别为 `admin-wangxu-demo`、`operator-wangxu-demo`、`viewer-wangxu-demo`。

从 `GET /street-boards/WY-STREET` 读许可和槽。使用 `POST /placement-plans` 建档，在该档的 `/count-forecast` 下提交作业，`GET /jobs/{id}` 查询。管理员调用 `/mounting` 领实物批准，值班 `/returns` 登回收，`GET /placement-plans/{code}` 回读完整记录。

| 技术 | 作用 |
|---|---|
| Python 3.12 / FastAPI | 许可、物理槽、挂条和计数 |
| SciPy / NumPy | NB2 极大似然 |
| PostgreSQL | 持久版位、计数和回收 |
| Redis / Nginx | 心跳和 API 代理 |
| Docker Compose | 五服务 |

三端口、数据库、JWT 与 demo 开关见 `.env.example`。初次可覆写 `DEMO_ADMIN_PASSWORD`、`DEMO_OPERATOR_PASSWORD`、`DEMO_VIEWER_PASSWORD`。本机进入 `backend/` 安装依赖，用 `DATABASE_URL`、`REDIS_URL`、`JWT_SECRET`、`PROJECT_ID` 运行 `uvicorn main:app` 和 `python -m core.queue_worker`。

## 办事单配纸（街口 / 巷口）

街口和巷口的服务贴下夹着同一种办事单：街口翻阅多，纸放过去容易发完；巷口领不到单的人要绕远路。`backend/domain/paper_allocation.py` 是只依赖标准库的纯算法核心（可被测试直接导入），`paper_routes.py` / `paper_service.py` 配合迁移 `040_paper_dispatch.sql` 提供值班员的「配纸接口」，沿用项目的 JWT 角色与事务约定（写操作需 operator/admin）。

| 接口 | 作用 |
|---|---|
| `POST /paper-allocation` | 一站式配纸：可带 `code` 建档，按 `capacity`、`forecast`、`records` 分一箱纸并返回方案 |
| `POST /paper-boxes` / `GET /paper-boxes` / `GET /paper-boxes/{code}` | 建箱、列表、回读箱子余量、各版本分配、领取与取单记录 |
| `POST /paper-boxes/{code}/allocate` | 按预计翻阅数与往期取单记录对整箱做整数分配，留存 `initial` 版本 |
| `POST /paper-boxes/{code}/claims` | 登记一笔领纸；事务内 `SELECT ... FOR UPDATE` 加余量校验，两人并发合计也不超过箱内张数 |
| `POST /paper-boxes/{code}/pickup-records` | 登记往期取单记录（含取空档、迟到标记） |
| `POST /paper-boxes/{code}/reallocate` | 迟到记录到位后重分**箱里剩的纸**，生成 `late_realloc` 版本；已领走的份额冻结在原处 |

请求里的地点接受 `street`/`jiekou`/`街口` 与 `alley`/`xiangkou`/`巷口` 等写法；预计翻阅数支持 `{"street": 120, "alley": 40}` 或 `[{"location": "street", "predicted_flips": 120}]`。

算法与业务语义：

1. **兼顾发出张数与巷口白跑人数**：目标函数为 `score = 已发出张数 - alley_penalty * 巷口未满足人数`（`alley_penalty` 是每人绕远路的代价，默认 1）。逐张纸选择边际收益最大的口：街口每张需求内的纸边际收益为 1，巷口为 `1 + alley_penalty`；边际收益单调不增，贪心得到该可分凹目标的整数全局最优（测试用小规模暴力枚举对照）。
2. **纸夹取空那档，实取数只算需求下限**：记录带 `clip_emptied=true`（或 `tier`/`state` 为 `empty`、`取空`、`ran_out` 等）即右删截观测；需求估计融合预测与历史，并保证不低于该口最大的取空实取数，不会把取空时的实取误当成真实需求。
3. **并发领取不超箱**：纯内存 `PaperBox` 用 `threading.RLock` 把「检查余量 + 扣减」原子化；数据库路径用行锁 + 条件校验。超量请求返回 `409` 且不扣减；批量提交 `claim_batch` 的 `strict` 模式在合计超余量时整批拒绝。
4. **迟到记录重分剩余**：`reallocate` 只对当前 `remaining` 张重新分配（分配合计恰等于余量），`issued` 各口已领数量原样保留并写入版本的 `frozen_issued`。

演示数据包含箱子 `PAPER-WY-01`（240 张、`alley_penalty=2`、8 条往期记录，街口与巷口各有一条取空档），执行 `python -m scripts.seed_demo` 后即可 `GET /paper-boxes/PAPER-WY-01` 看到首版分配 `{street: 186, alley: 54}`。核心规格测试在 `backend/tests/test_paper_dispatch_core.py`（50 项，无需数据库）：

```sh
cd backend
/opt/solo2611/python/bin/pytest tests -q
```

核心模块另提供 `paper_dispatch`、`paper_box`、`paper_distribution`、`form_allocation`、`paper`、`papers` 及顶层 `paper_allocation` 等兼容导入别名，函数也有 `allocate_paper` / `split_paper_box` / `distribute_paper` 等别名。

## 模型

拟合负二项 NB2，偏置项取经过人数除以 100 的对数，自变量为槽高、告示类别与雨天。离散系数与回归值使用加轻量正则的极大似然，保留历史摘要、样本数与系数。一次完好并按时回收的计数补进新一轮拟合。迟收事实保留但排除训练。签帖须使用当前训练集。枚举 `Category`、`Visibility` 见 `backend/domain/contracts.py` 与迁移 010。MIT License，见 [LICENSE](LICENSE)。

## 目录结构

```text
├── backend/                      FastAPI 应用、业务处理和后台任务
│   ├── main.py                   应用入口，注册 API 路由并在启动时执行数据库迁移
│   ├── Dockerfile                构建 API 和 worker 共用的 Python 镜像
│   ├── requirements.txt          Python 依赖清单
│   ├── core/                     运行配置、权限、数据库、审计与任务队列
│   │   ├── config.py             读取数据库、Redis 和应用运行配置
│   │   ├── auth_routes.py        登录和身份查询接口
│   │   ├── jobs.py               后台任务入队与状态查询
│   │   └── queue_worker.py       从 PostgreSQL 取任务，执行后记录结果并更新 Redis 心跳
│   ├── domain/                   公告栏磁槽、许可审批、客流与翻阅计量、贴出回收、办事单配纸
│   │   ├── routes.py             业务 API 的路由入口
│   │   ├── flip_history.py       登记翻阅量与客流观测
│   │   ├── negative_binomial.py  用负二项模型预估版位翻阅量
│   │   ├── slot_policy.py        核对磁槽占用、应急槽和张贴窗口
│   │   ├── mounting.py           核验并记录现场张贴
│   │   ├── tasks.py              为 worker 注册本项目的异步任务
│   │   ├── seed.py               准备业务演示数据
│   │   ├── paper_allocation.py   配纸纯核心：删截需求估计、整数分配、线程安全领纸箱与迟到重分
│   │   ├── paper_contracts.py    配纸接口的 pydantic 输入模型
│   │   ├── paper_service.py      配纸台账的 PostgreSQL 事务与行锁
│   │   ├── paper_routes.py       `/paper-*` 配纸 HTTP 接口
│   │   ├── paper_seed.py         街口/巷口配纸演示数据
│   │   └── paper_dispatch.py 等  模块名兼容别名（paper_box/paper_distribution/form_allocation/paper/papers）
│   ├── tests/                    配纸核心规格测试（pytest，无需数据库）
│   │   └── test_paper_dispatch_core.py
│   ├── pytest.ini / conftest.py  测试路径引导
│   ├── migrations/               按编号执行的 PostgreSQL 迁移，覆盖公告栏资源、翻阅试验、贴出记录与配纸台账
│   │   ├── 001_core.sql          创建账号、审计事件和任务队列表
│   │   └── 040_paper_dispatch.sql 配纸箱、分配版本、领纸与取单记录表
│   └── scripts/                  演示环境初始化命令
│       └── seed_demo.py          初始化演示账号并导入业务样例（含配纸演示箱）
├── gateway/                      Nginx 网关配置
│   └── default.conf              转发 HTTP 请求到 API，并限制登录频率
├── .env.example                  本地启动所需的环境变量示例
└── docker-compose.yml            编排网关、API、worker、PostgreSQL 与 Redis
```
