# Agent 助手：简历读取路径

Main Agent 先用高精度正则识别明确请求，未命中时融合 Pattern、BGE-M3 意图示例和结构化 LLM 输出。包含多个任务时，Planner 根据参数和依赖关系安排顺序，依次委托 Career Agent、Job Search Agent 或 Interview Coach Agent 执行相应步骤。可展开「工具执行记录」查看识别依据、计划和完成状态。Langfuse Trace 中的 `agent.career_agent`、`agent.job_search_agent` 和 `agent.interview_coach_agent` 显示实际执行的专业 Agent。

组合计划缺少信息时会随对话保存。直接回复缺少的城市、岗位类型或岗位序号即可继续；已完成的步骤复用原结果。从历史记录继续本次对话也能恢复。发送「取消计划」可以结束等待。

Agent 助手使用同一个对话入口。明确的招聘、简历和学习计划请求会使用求职工具，其他问题先尝试本机知识库检索，强相关命中时显示原文来源。明确要求只查题库时，查无结果会直接提示。「按岗位筛选知识库」只限定资料检索范围。

> 阶段3已接入账户鉴权和数据库，会话可恢复，“新建对话”不删除历史。当前运行方式见 [账户与持久化使用说明](账户与持久化使用说明.md)，下文的临时会话描述仅作早期记录。

> 当前页面与工具流程已更新：入口改为「个人信息」，识别后自动保存，不再要求确认；新增简历修改建议与学习计划工具。完整说明见 [个人信息与建议工具](个人信息与建议工具.md)。下文的早期验证记录保留作历史参考，涉及旧确认流程时以新说明为准。

已实现聊天提问 → Agent 选择 `read_resume` → 读取已确认简历 → 模型回答，并新增 `search_boss_jobs` 招聘查询工具及岗位卡片。JD 解析与岗位匹配工具仍待接入。BOSS 实际采集受站点验证影响，详见 [BOSS 岗位查询使用说明](BOSS岗位查询使用说明.md)，阶段 2 尚未全部完成。

## 运行与体验

在项目根目录更新依赖，已有 `.env` 不要覆盖：

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

另开终端启动前端：

```powershell
.\.venv\Scripts\python.exe -m streamlit run frontend/streamlit_app.py --server.address 127.0.0.1
```

1. 打开 http://127.0.0.1:8501，在工作台上传、整理、保存并确认简历。
2. 点击侧边栏「Agent 助手」，输入“先读取我的简历，总结项目经历”。
3. 检查回答下的「工具执行记录」，应出现 `read_resume` 成功记录。
4. 追问“再读取技能部分，区分掌握与计划学习的技术”。
5. 新建对话后发送“你好，你能做什么？”，一般无需调用工具。

存在未保存修改时，岗位查询和通用聊天仍可使用，但请求不会携带简历 ID；个人经历问题需先返回工作台保存并确认。未确认、已过期或版本冲突由工具返回明确提示，失败的工具结果不会交给模型编造成成功分析。请求失败显示错误与请求编号，可手动重试，页面重绘不会自动重复请求。

## 模型与限制

Agent 沿用 `JOBPILOT_LLM_BASE_URL`、`JOBPILOT_LLM_API_KEY`、`JOBPILOT_LLM_MODEL`、模型超时及代理配置；要求模型支持 Chat Completions 的 `tools`、`tool_choice` 和工具结果消息。不对 Agent 开启结构化抽取的 JSON 模式。Qwen 沿用现有 thinking 配置。

新增可选配置（未写入现有 `.env` 时使用默认值）：

```dotenv
JOBPILOT_AGENT_TIMEOUT_SECONDS=120
JOBPILOT_AGENT_MAX_TOOL_CALLS=4
```

整轮异步执行设有总超时。工具调用按实际数量计数，同时提出多个调用也受上限约束；达到上限后明确停止。工具名或参数不合法时终止该轮并给出提示。日志仅记录工具名、状态、耗时，不记录简历或模型原始响应。

初次提问由模型动态决定是否读取简历。已经通过工具读取过简历的会话，针对个人简历或含糊的个人追问会使用 `tool_choice=required`，仅提供读取工具以强制刷新。明确的招聘查询、岗位卡片追问和常见问候不强制读简历；这项范围判断使用有限的中文意图关键词，复杂表达可能仍会多读一次。模型拒绝执行必要工具调用时返回 `LLM_TOOL_CALL_REQUIRED`，不会展示该次未经读取的回答。工具读取不等于模型回答必然准确，仍需核对概括和建议。

招聘条件的简短补充（如“上海 实习”“上海，实习”“全职”或单独城市）不会触发强制简历刷新，模型可继续选择招聘搜索工具或追问缺失条件。“总结实习经历”“我的实习经历”等仍按个人经历处理。已增加完整会话回归，覆盖“读取简历 → 询问城市与工作类型 → 上海 实习 → 返回岗位卡片”。

工具按 `all`、`education`、`experiences`、`projects`、`skills` 读取结构化经历，保留来源类型与技能掌握情况；不发送个人信息字段、原文件或页面图片，文字中的邮箱与手机号会脱敏。工具结果超过长度上限时提示缩小问题范围。模型不能自行指定另一个简历 ID。

## 会话与接口

`POST /api/agent/chat` 请求示例：

```json
{
  "message": "总结我的项目经历",
  "resume_id": "resume_...",
  "resume_revision": 2,
  "jd_text": "",
  "session_id": null
}
```

首次请求不传 `session_id`；后续发送返回的会话 ID。响应包含 `session_id`、`answer`、`tool_steps` 和 `context_reset`。

简历 ID、版本、确认状态或 JD 发生变化时，后端丢弃旧上下文的消息历史，返回 `context_reset=true`；前端旧消息作为历史显示。工具读取后、回答返回前会再检查简历版本和确认状态，避免生成期间的变更被忽略。

后端会话容量和过期时间分别沿用 `JOBPILOT_STORE_CAPACITY` 和 `JOBPILOT_STORE_TTL_SECONDS`，与简历存储分别计数。每个会话最多保留最近 12 轮完整用户/助手消息，工具原始结果不跨轮保存；同一会话不允许并发处理。新建对话会尝试删除旧后端会话。`DELETE /api/agent/sessions/{session_id}` 可清理会话，重复删除不报错。重启或过期后收到 `AGENT_SESSION_NOT_FOUND`，请新建对话。

## 验证

自动化覆盖真实 LangGraph 执行、HTTP 层模型替身、工具选择、连续追问、上下文重置、版本检查、错误参数、调用上限、总超时、模型错误、失败会话释放，以及前端展示和手动重试。

2026-11-04 全量验证：92 项测试通过，`pip check` 未发现依赖冲突。LangSmith 依赖在 Python 3.14 下产生 13 条弃用提示，不影响本次执行。

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

另提供使用合成简历的真实模型检查。此命令会向 `.env` 配置的模型发送请求，可能产生 API 费用，不读取真实简历：

```powershell
.\.venv\Scripts\python.exe scripts/verify_agent.py
```

2026-11-04 使用当前配置的 `qwen3.8-flash` 实测：新会话问候未调用工具；合成项目经历读取成功；技能追问强制刷新成功，并读取到 Python（applied）与 Redis（planned）。这些结果验证接口兼容性及本次样例，不代表已完成人工准确性全面验收。

Main Agent 使用 StateGraph 的节点和条件边调度对话、计划和题库检索，专业 Agent 在各自的子图运行所属工具。图的实现参考 [LangGraph 官方 Quickstart](https://docs.langchain.com/oss/python/langgraph/quickstart)。
