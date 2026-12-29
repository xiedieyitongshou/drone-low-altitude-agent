# 低空作业气象决策 Agent

一个面向无人机低空作业场景的气象决策 Agent 工程项目。系统接入天气数据，结合任务类型、逐小时天气、天气预警和业务规则，判断指定地点和时间段是否适合执行低空巡航、测绘、巡检等任务，并提供推荐执行窗口、多地点比选、历史复盘、RAG 操作建议、多轮上下文和管理员审计能力。

项目核心原则是将业务安全判断与 AI 增强能力解耦：LLM、RAG 和 Memory 负责理解、补全、解释和检索增强，最终适飞 / 慎飞 / 禁飞结论由确定性规则引擎给出，保证结果可复现、可测试、可追踪。

## 项目状态

当前版本支持本地运行、Docker Compose 联调、GitHub Actions CI 门禁、前后端控制台演示和阿里云 Linux 服务器私有部署验证。本地和 Docker Compose 默认使用 PostgreSQL 保存业务数据及登录后的 Session 上下文。免登录的 `/nl/parse` 使用 Redis 保存短期上下文。Docker 通过 `AGENT_RUNTIME_MODE=loop` 运行 Agent Loop。LLM 解析默认关闭，需要配置 API Key 后通过 `LLM_ENABLED=true` 和 `NL_PARSER_MODE=hybrid` 启用。

这个项目应被定义为“可运行的低空作业气象决策原型”，不是生产级航空安全系统。规则阈值、样例知识库和第三方天气数据都服务于工程化验证，不等同于权威适航标准或监管审批结论。

## 功能概览

- 核心决策：支持单地点评估、逐小时风险解释、天气预警修正和 `适飞 / 慎飞 / 禁飞` 结论输出。
- 天气有效性：检查本次时段覆盖和规则必需指标；数据不足时明确无法评估，保留 Agent 条件供重试，不生成成功评估快照。[处理规则](docs/天气数据有效性检查说明.md)
- 调度辅助：支持未来推荐执行窗口、多地点比选、历史复盘和任务单状态流转。
- 无窗口续接：原地点无可行窗口时，由 Planner 追问换地点权限或发出一次备选搜索计划；最多检查 3 个候选地点，任务选窗原子绑定地点与时间。[功能与验证](docs/窗口推荐一次备选地点搜索-功能与验证.md)
- 任务地点比选：按任务时段、连续时长与风险要求筛选方案；有解直接返回，无可行结果时复用一次新地点搜索。[功能与验证](docs/evidence/task-comparison-20261212/README.md)
- Agent 交互：支持自然语言统一入口、多轮上下文继承、字段覆盖、缺字段追问、失败恢复和工具编排。
- 知识增强：支持原问句检索、SOP/政策提示、权限及适用性过滤、逐条相关性复核、一次改写重试，并区分无答案 fallback 与检索异常。
- 用户体系：支持注册、登录、JWT 鉴权、普通用户数据隔离、Profile Memory、Conversation History 和管理员审计。
- 前端控制台：React + Vite 页面覆盖 Agent 对话、评估、推荐、比选、历史、Profile、Trace 和管理员功能。
- 部署验证：支持本地运行、Docker Compose 联调、PostgreSQL、Redis、GitHub Actions CI、服务器私有部署和轻量压测。

## 技术亮点

- Agent Runtime：通过 Business Route、Planner、Tool Registry、Tool Executor 和 Agent State 组织工具调用，而不是固定串行 workflow。
- 安全边界：LLM 不直接判断飞行安全，RAG 不覆盖规则结论，Guardrail 固定在输入、工具调用和最终输出阶段。
- 可解释 Trace：记录 plan、tool_call、tool_result、error、fallback、final_response 等事件，支持按用户查询执行链路。
- 多轮上下文：支持 pending task、字段继承、字段覆盖、会话隔离和 Profile Memory 补全。
- RAG 数据治理：支持知识类型、地域、租户、用户、可见性、生效/失效日期、审核状态、风险结论和预警要求等过滤；记录约束来源与候选拒绝原因。
- [RAG 方案、开关与实验索引](docs/evidence/rag-optimization/README.md) 汇总 Docker API 默认启用的混合检索与 LLM 证据校验。
- Eval 体系：包含 Tool Calling Eval、Multi-turn State Eval、Failure Recovery Eval 和 RAG Eval，用样例集量化 Agent 行为。
- Docker 化：提供后端、前端、PostgreSQL 和 Redis 的 Docker Compose 联调环境，便于本地运行和服务器部署前验证。

## 系统架构

Docker API 的检索流程见[混合检索与 LLM 证据校验](docs/rag-ef1b.md)。2026 年 11 月使用 BM25 和模拟向量的早期评测保留在 [RAG 检索与无答案处理说明](docs/RAG检索与无答案处理说明.md)。

```text
Browser / React Console
  -> Auth / Axios Client
  -> FastAPI API Layer
      -> Auth Dependency / User Scope
      -> Agent Orchestrator
          -> NL Parser: rule / llm / hybrid
          -> Context Manager: session + profile + pending task
          -> Business Route / Planner
          -> Tool Registry / Tool Executor
          -> Guardrail / Failure Policy / Trace
      -> Business Services
          -> Weather Provider / Mapper
          -> Rule Engine
          -> Recommendation Engine
          -> Location Comparison
          -> Conversation History
          -> RAG Retriever
      -> Storage
          -> SQLite or PostgreSQL / SQLAlchemy / Alembic
          -> Session Memory / PostgreSQL, Redis, or TTLCache
```

详细架构见：[docs/架构设计说明.md](docs/架构设计说明.md)。

## 快速启动

### 本地启动

首次运行时从 `.env.example` 创建 `.env`。已有配置的环境沿用现有 `.env`。

```powershell
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
docker compose up -d --wait postgres redis
.\.venv\Scripts\activate
python -m pip install -r requirements.txt
python -m uvicorn main:app --reload
```

后端启动时默认自动检查数据库版本并应用待执行的迁移，数据库已是最新时直接启动；本机运行也不需要另行手动更新表结构。

本机通过 `127.0.0.1:5432` 访问 Compose 的 PostgreSQL。要使用 SQLite，在 `.env` 设置 `DATABASE_URL=sqlite:///./data/drone_agent.db` 后重启后端。两种数据库各自存储数据，有旧数据时可执行迁移。[本地配置与切换](docs/本地开发与测试说明.md)

后端入口：

```text
http://localhost:8000/health
http://localhost:8000/docs
```

前端启动：

```powershell
cd frontend
npm install
npm run dev
```

前端入口：

```text
http://localhost:5173
```

### Docker Compose 启动

Docker API 默认使用 **单轮混合检索、BGE 统一重排和 DeepSeek 证据校验**。BM25 和 BGE 向量通道按切片融合，口语问法只辅助召回。要回退到旧的两轮检索，设置 `RAG_SINGLE_PASS_ENABLED=false` 并重新创建 API 容器。新部署先复制环境模板，再填写 `.env` 中的 `DEEPSEEK_API_KEY` 和 `RAG_BGE_HOST_DIR`。模型目录需要包含 `embedding/model.safetensors`、`reranker/onnx/model_quantized.onnx` 和各自的配置与分词器。模型和密钥不随仓库分发。

校验会把原问题和入选正文发送给配置的模型服务，可能产生费用。已有部署请核对 [开关、模型要求和离线回退](docs/rag-ef1b.md)，尤其是旧配置中的 `LLM_ENABLED=false`。

```powershell
if (-not (Test-Path .env)) { Copy-Item .env.docker.example .env }
# 先在 .env 填好密钥与模型目录，再启动
docker compose up -d --build app frontend
```

访问入口：

```text
前端：http://localhost:5173
后端：http://localhost:8000
OpenAPI：http://localhost:8000/docs
```

如需初始化管理员账号：

```powershell
docker compose --profile tools run --rm admin-init
```

GitHub 仓库不包含运行数据库文件，也不包含管理员账号、测试账号或压测数据。首次从 GitHub 部署时数据库为空；如需登录管理后台，需要先在 `.env` 中配置 `INITIAL_ADMIN_USERNAME` / `INITIAL_ADMIN_PASSWORD`，再执行上面的 `admin-init`。
普通 `docker compose up -d` 不会自动创建管理员账号。管理员初始化是显式操作，必须由部署者在 `.env` 中设置强密码后执行 `docker compose --profile tools run --rm admin-init`。

更多启动、测试和环境变量说明见：[docs/本地开发与测试说明.md](docs/本地开发与测试说明.md) 和 [docs/Docker部署说明.md](docs/Docker部署说明.md)。

### 服务器私有部署验证

当前服务器部署定位为未备案阶段的私有测试环境：服务运行在阿里云 Linux 服务器上，前端、后端和 Redis 均只绑定服务器本机 `127.0.0.1`，默认通过 SSH 隧道在本地访问，不公开公网 IP、真实演示地址或演示账号。

已覆盖内容：

- Docker、Docker Compose、Git、Nginx 基础环境准备
- GitHub `main` 分支代码拉取和部署 commit 记录
- 服务器本地 `.env`、管理员凭据和数据库权限收敛
- Redis / API / 前端容器健康检查
- 知识库导入与索引重建
- 日志敏感信息检查和 `AGENT_LOG_RAW_PAYLOAD=false`
- SQLite/PostgreSQL 数据库、知识索引和 `.env` 的最小备份方案

详细步骤和检查结果见：[docs/服务器部署说明.md](docs/服务器部署说明.md)。

## LLM 与 DeepSeek 配置

Docker Compose 的 API 默认开启模型服务和 RAG 证据校验。直接使用 Python 运行时沿用轻量配置，按需启用。自然语言任务解析单独配置。

```env
LLM_ENABLED=true
RAG_EF1B_ENABLED=true
RAG_SINGLE_PASS_ENABLED=true
RAG_LLM_EVIDENCE_ENABLED=true
LLM_PROVIDER=deepseek
LLM_MODEL=deepseek-v4-flash
NL_PARSER_MODE=rule
```

需要启用自然语言 LLM 结构化解析时，在本地 `.env` 中配置：

```env
LLM_ENABLED=true
LLM_PROVIDER=deepseek
LLM_MODEL=deepseek-v4-flash
DEEPSEEK_API_KEY=your_deepseek_api_key
NL_PARSER_MODE=hybrid
NL_PARSER_STRATEGY=semantic_v2
```

Docker 镜像中不写 API Key。`Dockerfile` 只提供无密钥默认值，实际运行时由 `docker-compose.yml` 从宿主机 `.env` 注入：

```yaml
LLM_PROVIDER: ${LLM_PROVIDER:-deepseek}
LLM_MODEL: ${LLM_MODEL:-deepseek-v4-flash}
LLM_API_KEY: ${LLM_API_KEY:-}
DEEPSEEK_API_KEY: ${DEEPSEEK_API_KEY:-}
```

启用 hybrid 或 llm 后，Compose 默认使用 `semantic_v2` 处理 `/agent/query` 的草稿、复制与任务切换。回退时将 `.env` 的 `NL_PARSER_STRATEGY` 改为 `semantic_v1`，用原部署的 Compose 文件组合重新创建 app 容器，并开启新会话验证。仅重启进程不会刷新容器环境。独立的 `/nl/parse` 不用于验证这个开关。详见[多轮对照与回退注意事项](docs/evidence/dialogue-ab-20261228/README.md)。

RAG 校验需要有效的 DeepSeek 密钥，`NL_PARSER_MODE=rule` 时也可使用。不要把真实 API Key 写入 `Dockerfile`、README 或 Git 仓库。

`POST /agent/query` 默认共享 45 秒处理预算，解析、工具执行和外部请求重试均计入；工具同时受 `ToolSpec.timeout_ms` 限制。可通过 `AGENT_REQUEST_TIMEOUT_MS`、`AGENT_REQUEST_WORKERS` 和 `AGENT_TOOL_WORKERS` 调整。超时后继续使用原操作 ID 确认已提交结果。具体边界与回归场景见 [Agent 工具超时与请求预算说明](docs/Agent工具超时与请求预算说明.md)。

## 演示入口

- 前端控制台：[frontend/](frontend/)
- 自然语言 Agent API：`POST /agent/query`
- 结构化评估 API：`POST /cruise/evaluate`
- 知识检索 API：`POST /knowledge/advice/retrieve`
- 管理员初始化脚本：[scripts/create_initial_admin.py](scripts/create_initial_admin.py)
- Eval 报告目录：[evals/reports/](evals/reports/)

典型演示输入：

```text
帮我判断明天下午深圳湾适不适合巡航
那换成后天上午呢
深圳湾、南山区、宝安机场附近明天下午哪个更适合先巡检？
强风天气下无人机巡航有什么操作建议？
```

## 技术栈

- 后端：FastAPI、SQLAlchemy、Alembic、Pydantic、PyJWT、Redis、httpx、scikit-learn、pytest。
- 前端：React、Vite、TypeScript、React Router、Axios、Nginx。
- 工程化：Docker、Docker Compose、GitHub Actions、Alembic migration、Agent Eval、RAG Eval、单元测试与回归测试。

## 目录结构

```text
app/                    FastAPI 后端、Agent Runtime、业务服务、鉴权、规则与 RAG
alembic/                数据库迁移
frontend/               React + Vite 前端控制台
tests/                  后端单元测试、API 测试和 Eval 快速门禁
evals/                  Agent/RAG 评测样例和报告
scripts/                Eval、管理员初始化、知识库导入和辅助脚本
docs/                   架构、部署、测试、权限、设计取舍和阶段说明
data/                   本地 SQLite、样例数据和知识库索引；Docker PostgreSQL 使用 named volume 持久化
docker-compose.yml      本地 Docker Compose 联调入口
```

## 文档导航

| 主题 | 文档 |
|---|---|
| 文档总览 | [docs/README.md](docs/README.md) |
| 系统架构与 Agent Runtime | [docs/架构设计说明.md](docs/架构设计说明.md) |
| 天气数据检查、报错与重试 | [docs/天气数据有效性检查说明.md](docs/天气数据有效性检查说明.md) |
| 无窗口时一次备选搜索与任务选窗 | [docs/窗口推荐一次备选地点搜索-功能与验证.md](docs/窗口推荐一次备选地点搜索-功能与验证.md) |
| 无窗口追问、一次备选和任务选窗的真实 DeepSeek 实测 | [docs/evidence/deepseek-recommendation-20261211/README.md](docs/evidence/deepseek-recommendation-20261211/README.md) |
| 建单地点漏解析修复与真实 DeepSeek 实测 | [docs/evidence/create-task-location-20261212/README.md](docs/evidence/create-task-location-20261212/README.md) |
| 当前 RAG 链路与 11 月 20 日验收 | [docs/RAG检索与无答案处理说明.md](docs/RAG检索与无答案处理说明.md) |
| RAG 指标与报告维护 | [docs/RAG Eval 测试指标设计.md](docs/RAG%20Eval%20测试指标设计.md) |
| 本地开发、测试与 Eval | [docs/本地开发与测试说明.md](docs/本地开发与测试说明.md) |
| Docker 部署 | [docs/Docker部署说明.md](docs/Docker部署说明.md) |
| 服务器私有部署验证 | [docs/服务器部署说明.md](docs/服务器部署说明.md) |
| SSH 隧道访问 | [docs/SSH隧道访问说明.md](docs/SSH隧道访问说明.md) |
| 负载测试与容量评估 | [docs/负载测试说明.md](docs/负载测试说明.md) |
| Day156 线上轻量压测报告 | [docs/Day156-线上轻量压测报告.md](docs/Day156-线上轻量压测报告.md) |
| SQLite 到 PostgreSQL 迁移 | [docs/数据库迁移说明.md](docs/数据库迁移说明.md) |
| CI/CD 与质量门禁 | [docs/CI-CD说明.md](docs/CI-CD说明.md) |
| 关键设计取舍 | [docs/设计取舍说明.md](docs/设计取舍说明.md) |
| 权限与数据隔离 | [docs/权限模型说明.md](docs/权限模型说明.md) |
| 项目完成度与能力映射 | [docs/项目完成度与能力映射.md](docs/项目完成度与能力映射.md) |

## 代码入口

| 能力 | 代码 / 测试 |
|---|---|
| Agent Loop | [app/agent/loop.py](app/agent/loop.py) |
| Planner | [app/agent/planner.py](app/agent/planner.py) |
| Tool Registry | [app/agent/tools.py](app/agent/tools.py) |
| Guardrail | [app/agent/guardrail.py](app/agent/guardrail.py) |
| Trace | [app/agent/trace.py](app/agent/trace.py) |
| 任务编排服务 | [app/services/task_orchestrator.py](app/services/task_orchestrator.py) |
| RAG 检索 | [app/services/knowledge_retrievers.py](app/services/knowledge_retrievers.py) |
| 规则引擎 | [app/rules/cruise.py](app/rules/cruise.py) |
| Agent 测试 | [tests/test_agent_loop.py](tests/test_agent_loop.py) |
| Eval 回归 | [tests/test_eval_regression.py](tests/test_eval_regression.py) |

## 当前边界

- 天气数据只接入一个第三方来源，气象准确性依赖外部服务。
- 规则阈值是工程化原型，不等同于权威适航标准或监管审批结论。
- RAG 知识库是样例知识库，不应包装成实时权威政策库。
- LLM 在配置中关闭，但自主部署需要重新配置环境，主要用于结构化解析和解释增强。
- SQLite 适合本地裸跑和功能验证，不适合高并发写入场景。
- 当前 Docker Compose 已支持同机 PostgreSQL，适合演示和迁移演练；生产化还需要独立 Nginx 反代、HTTPS、监控告警和备份策略。
