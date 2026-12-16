# JobPilot

JobPilot 是一款 AI 求职助手，支持从 PDF 或图片整理简历、搜索岗位、分析职位要求、制定学习计划、生成 HTML 简历和模拟面试。个人资料、分析和会话保存在 PostgreSQL，上传文件保存在本地数据目录。

首次启动请先完成 [数据库配置与迁移](docs/数据库配置与迁移.md)。注册登录、历史记录和账户设置见 [账户与持久化使用说明](docs/账户与持久化使用说明.md)。

## Agent 助手聊天页

登录后打开「Agent 助手」，在左侧搜索或点击对话摘要即可切换会话。右上角「对话设置」可以粘贴 JD 和筛选知识库。打开对应的历史对话即可查看简历修改建议和学习计划。「个人信息」负责上传、识别、编辑与保存，重新上传需要确认替换当前内容。

Main Agent 使用 LangGraph 识别意图、处理澄清、调度专业 Agent 并汇总一轮结果。组合任务按依赖执行，缺少条件时可以在后续消息中补充并恢复计划。

| 专业 Agent | 当前职责 |
| --- | --- |
| Career Agent | 调用现有简历识别与结构化服务建立个人资料，读取已保存的简历供总结，使用目标 JD 分析差距、给出简历建议和学习计划。 |
| Job Search Agent | 提取岗位搜索条件，调用 BOSS 查询并返回筛选去重后的岗位卡片。现有简历与 JD 匹配接口也由它调用匹配服务。 |
| Interview Coach Agent | 检索本地题库，在独立面试页完成个性化出题、逐题评估、动态追问和 PDF 报告。 |

例如「找上海 Python 后端实习，再按第二个岗位制定学习计划」会先交给 Job Search Agent 搜索，再把选定岗位交给 Career Agent。也可以粘贴真实 JD，或只提供岗位名称获取通用建议。具体使用见 [个人信息与建议工具](docs/个人信息与建议工具.md)、[Agent 助手](docs/Agent助手使用说明.md) 和 [BOSS 岗位查询](docs/BOSS岗位查询使用说明.md)。

首次查询时，在「Agent 助手」点击「连接 BOSS 直聘」，在弹出的专用浏览器中登录并完成网站验证。连接成功后，助手会继续原查询。可在「账户设置」查看状态、重新连接或断开连接。此流程适用于本机运行的 JobPilot。

## 本地启动（Windows PowerShell）

已配置虚拟环境、`.env` 和数据库后，双击根目录的 **启动JobPilot.cmd**。启动器会检查端口和数据库迁移版本，等待前后端就绪后自动打开 http://127.0.0.1:8501 。保留启动窗口，按 Ctrl+C 同时停止两个服务。后端文档位于 http://127.0.0.1:8000/docs 。

仅验证启动可运行 `.\启动JobPilot.cmd --check`。检查通过后两个服务会自动退出。需要后端热重载时使用下方手动命令。

需要 Python 3.11+、PostgreSQL 和 pgvector。以下命令在项目根目录执行。

```powershell
# 首次创建；如果已有 .venv，则跳过
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt

# 仅首次复制；已有 .env 时不要覆盖自己的配置
Copy-Item .env.example .env

# 在 .env 中配置数据库和模型，确认目标数据库已启用 vector 扩展后再执行迁移
.\.venv\Scripts\python.exe -m alembic upgrade head
.\.venv\Scripts\python.exe scripts/check_database.py

.\.venv\Scripts\python.exe -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

以上命令启动后端。在另一个终端启动页面。

```powershell
.\.venv\Scripts\python.exe -m streamlit run frontend/streamlit_app.py --server.address 127.0.0.1
```

打开 http://127.0.0.1:8501 ，先注册并登录。图片和扫描型 PDF 默认使用本地 OCR，无需视觉模型；识别后填入五类表单，也可手动填写。保存后，建议分析使用当前内容。远程视觉识别仅作为手动备用。

保存表单后，可在“制作简历”调用 AiHubMix DeepSeek 生成完整 HTML，在页面内预览或下载。模型配置与提示词位置见 [DeepSeek简历制作流程](docs/DeepSeek简历制作流程.md)。

启动后访问：

- 健康检查：http://127.0.0.1:8000/health ，预期 `{"status":"ok"}`。
- 接口文档：http://127.0.0.1:8000/docs 。Swagger UI 使用 CDN 资源，浏览器需可访问该 CDN；原始模式可通过 `/openapi.json` 查看。

在终端按 `Ctrl+C` 停止服务。端口占用时可改为 `--port 8001` 并访问相应端口。

## 模拟面试

第一次使用面试时，官方 PostgreSQL Checkpointer 会在当前 schema 初始化自己的表。启动后端和 Streamlit 后，在「Agent 助手」输入「根据我的简历，模拟一场 AI Agent 开发工程师面试」。先保存结构化简历，再选岗位、模式和题量。可附岗位 JD，或在聊天中引用已有岗位卡片。题目准备好后，点击「打开面试窗口」在独立浏览器窗口开始面试。

- 每道主问题最多追问两次，追问会显示「【追问】」和次数。整题答完先显示简评，点击「下一题」继续。真实模拟结束后展示详细评分，辅导练习也可即时查看详细反馈。
- 侧边栏「面试记录」可以打开未完成面试或查看报告。关闭面试窗口会保留已提交的回答、题目位置和待确认的简评。
- 主动结束后，报告保留原始回答、追问、各能力评分及建议。可以在原对话或面试记录里下载 PDF，并请 Career Agent 根据薄弱点生成学习计划。

### 实现结构

`interview_setup` 负责把明确的面试请求交给独立面试页。Interview Coach 的 [状态图](app/agents/interview_graph.py) 依次分析简历、检索题库、生成问题，然后在 `await_input` 用 `interrupt()` 等待用户操作，以 `Command(resume=...)` 继续。评估失败时，重试从已保存的回答继续。原有题库片段来自当前用户已有资料，面试出题采用 pgvector + BM25，经 RRF 融合后由现有 LLM 重排。

| 模块 | 职责 |
| --- | --- |
| `app/services/interview/` | 检索、出题、评分、追问、报告，以及 Checkpointer 和会话协调 |
| `app/repositories/interviews.py` | 所有者校验、将工作流状态同步到业务记录、保存私有 PDF 和回写对话 |
| `frontend/interview.py` | 独立面试页、模式切换、计时、操作、历史恢复和报告入口 |

业务记录使用 `interview_sessions`、`interview_questions`、`interview_answers`、`interview_evaluations` 和 `interview_reports`。每场面试独立分配 `session_id` 和 `thread_id`。题库内容沿用现有表，面试生成的问题只属于当场会话。

| API | 职责 |
| --- | --- |
| `POST /api/interviews` | 准备面试，返回会话与进度 |
| `GET /api/interviews` · `GET /api/interviews/{id}` | 列表与单场进度 |
| `POST /api/interviews/{id}/actions` | 开始、作答、下一题、跳过、暂停、继续、结束或重试 |
| `GET /api/interviews/{id}/report.pdf` | 按用户权限下载 PDF |
| `POST /api/interviews/{id}/learning-plan` | Career Agent 生成针对性学习计划 |

## 分层记忆

更新依赖后运行 `alembic upgrade head`。如需启用 Redis，在本地启动实例并设置 `JOBPILOT_REDIS_URL=redis://127.0.0.1:6379/0`。使用 Docker 时可运行 `docker run --rm --name jobpilot-redis -p 127.0.0.1:6379:6379 redis:7`。近期对话和任务进度分别缓存 30 分钟和 2 小时。Redis 不可用时，聊天、岗位计划和面试从已提交的数据库记录或检查点继续。

在「账户设置 → 跨会话求职偏好」中保存默认城市、岗位方向、求职类型和技术方向，也可发送「长期记住：城市是上海，求职类型是实习」。清空字段并保存可删除偏好。本轮明确指定的条件优先。发送「回顾历史模拟面试」或「回顾之前的任务」可查询记忆摘要。

长期摘要的语义检索使用 PostgreSQL 的 pgvector 和项目配置的 1024 维 Embedding 模型，默认使用本机 Embedding。需要把脱敏摘要交给已配置的远程服务时，在本地设置 `JOBPILOT_MEMORY_ALLOW_REMOTE_EMBEDDINGS=true`。没有可用 Embedding 时，仍可以按文本匹配摘要或回顾最近的历史。

设置 `JOBPILOT_TEST_REDIS_URL` 和 `JOBPILOT_TEST_DATABASE_URL` 后，运行 `pytest -q tests/test_memory_layers.py` 验证 Redis 回源、进度恢复和 pgvector 检索。

## Langfuse 跟踪

本地部署 Langfuse v4 后，可在 `.env` 配置 `JOBPILOT_LANGFUSE_BASE_URL`、`JOBPILOT_LANGFUSE_PROJECT_ID` 和项目的 `JOBPILOT_LANGFUSE_PUBLIC_KEY`、`JOBPILOT_LANGFUSE_SECRET_KEY`，再重启后端。Agent 对话、BOSS 连接操作和查询恢复会生成 Trace。在 Langfuse 的项目追踪页查看 Trace。上报内容包括执行路径、状态、模型参数、Token 用量和错误码。设置 JOBPILOT_LANGFUSE_CAPTURE_LLM_CONTENT=true 并重启后端，可在开发环境的本机 Langfuse 查看文本模型调用的 Input 和 Output。该开关默认关闭。标记为敏感的结构化请求和图片请求会省略原文。开启后，聊天 Prompt 和模型回复可能包含简历等个人资料，请仅在本机调试时启用。

Langfuse 中的 `llm_calls` 显示每次模型尝试，`state_changes` 显示流程状态变化，`error_trace` 显示失败阶段及可用的字段路径，`final_result` 显示步骤和交付状态。`final_result.receipt` 表示 Streamlit 服务收到了 API 响应。开发环境连接本机 Langfuse 时，可设置 `JOBPILOT_LANGFUSE_CAPTURE_FAILED_OUTPUT=true` 并重启后端，查看截断的失败输出预览。预览会遮蔽常见联系方式和密钥格式，其他业务文本仍可能出现。默认关闭。

## 测试

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

自动测试默认使用模型替身和临时 SQLite 数据库。PostgreSQL、pgvector 和 Redis 集成测试需要单独配置测试服务，详见 [分层记忆](#分层记忆)。

## 目录和文件

| 路径 | 放什么 |
| --- | --- |
| `app/main.py` | FastAPI 实例、应用工厂、路由注册 |
| `app/api/` | 健康检查、简历上传/整理/编辑保存/预览/确认、JD 原文分析接口 |
| `app/core/` | 配置、日志、模型客户端、业务错误与技能别名 |
| `app/schemas/` | 健康检查、简历、JD 分析输入、原文证据和建议的数据结构 |
| `app/services/` | PDF/PNG/JPG/JPEG 内容提取、简历结构化、直接对照 JD 给出建议 |
| `app/agents/` | Main Agent 调度图、三个专业子图、计划与工具 |
| `app/models/` | 用户、会话、简历、岗位、知识库、面试和记忆的 SQLAlchemy 模型 |
| `migrations/` / `alembic.ini` | 数据库结构迁移及配置，不保存真实连接密码 |
| `tests/` | 健康检查、配置、业务接口、解析、匹配和页面交互测试 |
| `app/prompts/` | 简历抽取提示词 |
| `app/repositories/` | 按用户隔离的简历、文件、分析和会话存储；内存实现仅供隔离测试及独立验证脚本 |
| `frontend/` | Streamlit 页面、五类信息编辑器和后端 HTTP 客户端 |
| `examples/` | 合成简历文本与岗位 JD 样例 |
| `scripts/` | 启动服务、检查数据库、导入题库、生成样例和验证功能 |
| `docs/` | 使用说明、数据库迁移、[在线向量模型](docs/AiHubMixEmbedding部署.md)和[本地向量模型](docs/本地Embedding部署.md)部署指南 |
| `.env.example` / `.env` | 可提交的配置示例 / 不提交的个人配置 |
| `requirements.txt` | 后端运行依赖及兼容版本范围 |
| `requirements-dev.txt` | 开发与测试依赖，包含运行依赖 |
| `pyproject.toml` | pytest 测试目录及导入路径配置 |
| `.gitignore` | 排除虚拟环境、个人配置、PDF、上传数据、缓存等 |

个人简历、密钥、浏览器登录状态和开发记录请保留在本地。提交前可用 `git diff --cached --stat` 检查暂存内容。
