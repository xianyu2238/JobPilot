# JobPilot · AI 求职助手

JobPilot 是一款基于多 Agent 协作的 AI 求职助手，集成简历管理、岗位搜索、求职规划、知识库检索和模拟面试，帮助用户完成从求职准备到面试练习的全过程。

## 已实现功能

- **简历识别与制作** 支持上传 PDF、PNG、JPG 简历，通过本地 OCR 和大模型提取结构化个人信息，支持手动编辑，并使用 DeepSeek 生成可预览、下载的 HTML 简历。
- **多 Agent 协作** Main Agent 基于 LangGraph 进行意图识别、任务拆解和调度，协调 Career Agent、Job Search Agent 和 Interview Coach Agent，支持多轮对话、复合任务及任务恢复。
- **岗位搜索** 接入 BOSS 直聘，按城市、岗位方向、实习或全职等条件搜索，通过岗位卡片展示公司、薪资、技能要求和原始职位链接。
- **简历优化与学习规划** 结合个人简历、目标岗位或 JD，分析岗位匹配情况和能力差距，提供针对性的简历修改建议与学习计划。
- **个人知识库（RAG）** 支持导入 PDF 和 Markdown 资料，按岗位主题管理，结合向量检索、BM25、RRF 和本地 Reranker 精排，生成带原文引用的综合回答。
- **AI 模拟面试** 结合简历、岗位要求和知识库个性化出题，支持真实模拟和辅导练习、动态追问、回答评分、面试进度恢复及 PDF 报告下载。
- **分层记忆与数据持久化** 支持用户注册登录、历史会话管理、跨会话求职偏好和历史任务摘要检索，通过 PostgreSQL 持久化数据，可使用 Redis 缓存近期对话和任务进度。

## 技术栈

- 前后端使用 FastAPI、Streamlit
- Agent 与模型使用 LangGraph、LangChain Core、Qwen、DeepSeek
- 数据与检索使用 PostgreSQL、pgvector、Redis、Ollama / BGE-M3、BM25、RRF、BGE-reranker-v2-m3
- 文档与岗位采集使用 PyMuPDF、RapidOCR、DrissionPage
- 可观测性使用 Langfuse（可选）

## 快速启动（Windows）

需要 Python 3.11+、PostgreSQL 和 pgvector，并准备大模型 API Key。

首次启动时，在项目根目录创建虚拟环境并安装依赖。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
```

参照 [数据库配置与迁移](docs/数据库配置与迁移.md) 准备数据库，在 `.env` 中填写数据库连接及模型配置。使用知识库时，参照 [本地 Embedding 部署](docs/本地Embedding部署.md) 首次配置并下载向量和重排模型。之后一键启动器会自动启动并检查已配置的本地 Embedding 服务，再启动前后端。

```powershell
.\.venv\Scripts\python.exe -m alembic upgrade head
.\启动JobPilot.cmd
```

启动后访问 [JobPilot](http://127.0.0.1:8501)，注册登录即可使用。首次搜索岗位需在助手中连接 BOSS 直聘，详见 [岗位查询使用说明](docs/BOSS岗位查询使用说明.md)。

后端 API 文档位于 [Swagger UI](http://127.0.0.1:8000/docs)。
