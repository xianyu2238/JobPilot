# JobPilot

## 阶段3实施进度

已接入 PostgreSQL、注册登录、一用户一份简历、分析和聊天持久化，以及历史记录、账户设置。启动前请先配置并迁移数据库，见 [数据库配置与迁移](docs/数据库配置与迁移.md)；完整页面及接口使用见 [账户与持久化使用说明](docs/账户与持久化使用说明.md)。

## Agent 助手聊天页

启动 Streamlit 后先注册、登录，侧边栏提供「个人信息」「Agent 助手」「历史记录」和「账户设置」。「个人信息」负责上传、识别、编辑与保存，识别成功自动保存；重新上传会替换当前内容，需要明确确认，不保留历史简历。目标岗位输入、修改建议与学习计划在助手对话中。

LangGraph 已提供四个工具：`read_resume`、`search_boss_jobs`、`suggest_resume_changes`、`create_learning_plan`。可以问“总结我的项目经历”“针对Python后端岗位给我简历修改建议”，或搜索岗位后问“根据第二个岗位制定学习计划”。支持粘贴真实JD、引用岗位卡片或仅按岗位名称生成标明来源的通用建议。结果在对话中展示，不自动改写个人信息。具体使用见 [个人信息与建议工具](docs/个人信息与建议工具.md)、[Agent 助手](docs/Agent助手使用说明.md) 和 [BOSS 岗位查询](docs/BOSS岗位查询使用说明.md)。

BOSS 默认参考 JobOS 的 DrissionPage 方式：复用专用浏览器配置，监听页面自然搜索返回的职位 JSON。2026-11-04 已实测取得 3 条上海 Python 后端全职岗位、3 条杭州后端实习岗位，并验证真实模型返回招聘卡片。首次可运行 `.\.venv\Scripts\python.exe scripts/boss_browser.py login` 完成登录/验证；旧 Playwright 会话中的 BOSS Cookie 会一次性迁移到专用配置。验证失败仍如实报错。

轻量级 AI 求职助手，面向 Python 后端与 AI Agent 实习作品开发。

当前支持 PDF/PNG/JPG/JPEG 本地识别、五类个人信息整理、Agent 岗位搜索、简历修改建议及学习计划，以及通用 HTML 简历制作。资料、分析和会话保存在 PostgreSQL，文件保存在持久目录；重新登录或后端重启后可恢复。早期记录见 [阶段1使用说明](docs/阶段1使用说明.md)，当前流程以 [账户与持久化使用说明](docs/账户与持久化使用说明.md) 为准。

## 本地启动（Windows PowerShell）

需要 Python 3.11+ 和 Git。本次实际验证使用 Python 3.14，其他版本尚未验证。以下命令均在项目根目录执行：

```powershell
# 首次创建；如果已有 .venv，则跳过
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt

# 仅首次复制；已有 .env 时不要覆盖自己的配置
Copy-Item .env.example .env

# 先配置 PostgreSQL 连接，再建表与检查；详见数据库配置说明
.\.venv\Scripts\python.exe -m alembic upgrade head
.\.venv\Scripts\python.exe scripts/check_database.py

.\.venv\Scripts\python.exe -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

无需激活虚拟环境，也无需修改 PowerShell 执行策略。阶段 0 不需要数据库或 LLM API Key。安装依赖需要访问包源。

以上命令启动后端。阶段 1 还需在 `.env` 配置模型，并在另一个终端启动页面：

```powershell
.\.venv\Scripts\python.exe -m streamlit run frontend/streamlit_app.py --server.address 127.0.0.1
```

打开 http://127.0.0.1:8501 ，先注册并登录。图片和扫描型 PDF 默认使用本地 OCR，无需视觉模型；识别后填入五类表单，也可手动填写。保存后，建议分析使用当前内容。远程视觉识别仅作为手动备用。

保存表单后，可在“制作简历”调用 AiHubMix DeepSeek 生成完整 HTML，在页面内预览或下载。模型配置与提示词位置见 [DeepSeek简历制作流程](docs/DeepSeek简历制作流程.md)。

本次机器默认的清华镜像下载返回 403，改用官方 PyPI 后安装成功。如遇同样问题，可仅对本次安装指定包源：

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt --index-url https://pypi.org/simple
```

启动后访问：

- 健康检查：http://127.0.0.1:8000/health ，预期 `{"status":"ok"}`。
- 接口文档：http://127.0.0.1:8000/docs 。Swagger UI 使用 CDN 资源，浏览器需可访问该 CDN；原始模式可通过 `/openapi.json` 查看。

在终端按 `Ctrl+C` 停止服务。端口占用时可改为 `--port 8001` 并访问相应端口。

## 测试

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

测试覆盖应用启动、配置、识别与结构化、编辑保存、建议分析、HTML 简历生成与页面交互，以及阶段3数据库迁移和约束。自动测试使用模型替身和隔离的临时 SQLite 数据库，不调用真实模型或个人 PostgreSQL 数据库。

2026-11-09 验证结果：全量175项测试通过；另在真实 PostgreSQL 的隔离 schema 中完成10项集成测试；`pip check` 未发现依赖冲突。依赖有13条弃用提示，不影响本次执行。本轮未重新调用真实模型或 BOSS 站点。

## 目录和文件

| 路径 | 放什么 |
| --- | --- |
| `app/main.py` | FastAPI 实例、应用工厂、路由注册 |
| `app/api/` | 健康检查、简历上传/整理/编辑保存/预览/确认、JD 原文分析接口 |
| `app/core/` | 配置、日志、模型客户端、业务错误与技能别名 |
| `app/schemas/` | 健康检查、简历、JD 分析输入、原文证据和建议的数据结构 |
| `app/services/` | PDF/PNG/JPG/JPEG 内容提取、简历结构化、直接对照 JD 给出建议 |
| `app/agents/` | Agent State、LangGraph 图、简历读取工具和提示词 |
| `app/models/` | 阶段3 SQLAlchemy 模型：用户、登录会话、当前简历、文件、岗位、分析和聊天 |
| `migrations/` / `alembic.ini` | 数据库结构迁移及配置，不保存真实连接密码 |
| `tests/` | 健康检查、配置、业务接口、解析、匹配和页面交互测试 |
| `app/prompts/` | 简历抽取提示词 |
| `app/repositories/` | 按用户隔离的简历、文件、分析和会话存储；内存实现仅供隔离测试及独立验证脚本 |
| `frontend/` | Streamlit 页面、五类信息编辑器和后端 HTTP 客户端 |
| `examples/` | 合成简历文本与岗位 JD 样例 |
| `scripts/` | 将合成文本生成 PDF/PNG 的工具 |
| `docs/` | MVP 范围、输入输出约定和初始架构说明 |
| `项目开发进度计划/` | 阶段 0–6 的开发任务和验收标准 |
| `.venv/` | 本机 Python 虚拟环境与依赖，不提交 Git |
| `.git/` | 本地 Git 历史及仓库配置，由 Git 管理 |
| `.env.example` / `.env` | 可提交的配置示例 / 不提交的个人配置 |
| `requirements.txt` | 后端运行依赖及兼容版本范围 |
| `requirements-dev.txt` | 开发与测试依赖，包含运行依赖 |
| `pyproject.toml` | pytest 测试目录及导入路径配置 |
| `.gitignore` | 排除虚拟环境、个人配置、PDF、上传数据、缓存等 |

每个 Python 包的 `__init__.py` 用于标记包并说明用途。测试后出现的 `__pycache__/`、`.pytest_cache/` 属于可重新生成的缓存。

## Git 与发布到 GitHub

本地仓库初始化不代表已经上传。此项目不替你设置 Git 身份、不自动提交或推送；发布时请先确认文件列表不含个人简历与真实密钥。

在 GitHub 登录你的账号，新建空仓库（例如 `jobpilot`）；不要勾选初始化 README、`.gitignore` 或 License，以便关联现有项目。然后在项目根目录执行：

```powershell
# 查看当前身份；未配置或需要本项目专用身份时再设置
git config user.name
git config user.email
git config user.name "你的名字"
git config user.email "你的邮箱或 GitHub noreply 邮箱"

git status --short
git add .
git diff --cached --stat
git commit -m "chore: initialize JobPilot stage 0"
git branch -M main

# 将地址中的 YOUR_USERNAME 替换为自己的 GitHub 用户名
git remote add origin https://github.com/YOUR_USERNAME/jobpilot.git
git push -u origin main
```

首次推送时按 Git Credential Manager 的提示登录 GitHub。不要把密码或令牌写进仓库地址或代码。若已配置 `origin`，先运行 `git remote -v` 检查，再按需要使用 `git remote set-url origin <仓库地址>`。

本地仓库由开发沙箱初始化。如果自己的终端报告 `detected dubious ownership`，先确认报错路径就是此项目，再执行下面的命令信任此项目目录，然后重试 Git 命令：

```powershell
git config --global --add safe.directory 'E:/wife/找实习/jobPilot'
```

依赖当前使用兼容版本范围，尚未生成用于完全复现环境的锁文件；后续部署阶段应固定验证过的依赖版本。个人简历、`.env`、虚拟环境与数据目录均不应上传。
