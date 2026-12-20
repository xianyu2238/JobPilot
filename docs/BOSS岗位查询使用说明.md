# BOSS直聘岗位查询与聊天卡片

已实现 `search_boss_jobs` 工具、浏览器采集服务、岗位结构校验、默认 3 条，支持指定数量、短时缓存、会话岗位追问及聊天卡片。卡片字段直接来自采集服务的工具 artifact，不从模型回答中解析，也不生成虚构公司、薪资或来源链接。

**真实验证状态（2026-11-04）：** 已参考 [JobOS 的 DrissionPage 采集器](https://github.com/bcefghj/JobOS/blob/main/crawlers/boss_drission.py) 改为持久化浏览器和自然搜索响应监听。已实测取得 3 条上海 Python 后端全职岗位、3 条杭州后端实习岗位；真实模型已跑通澄清条件、选择搜索工具及返回 3 张岗位来源卡片。此前 Playwright 临时上下文方式反复触发验证，保留为可选旧实现。自动化使用合成响应验证字段解析与错误分支，真实网站验证单独记录，不用硬编码岗位兜底。

## 安装与首次连接

从项目根目录更新依赖：

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
```

默认采集器为 DrissionPage，Windows 优先使用已安装的 Chrome，其次为 Edge。

1. 在「Agent 助手」输入岗位条件。首次查询或需要重新登录时，点击「连接 BOSS 直聘」。
2. 在弹出的专用窗口里，于 BOSS 官方页面扫码或用手机号登录，并完成网站要求的验证。若 JobPilot 仍显示等待，点击「我已登录，检查连接」。
3. 检查成功后窗口自动关闭，原对话会继续查询。可在「账户设置」重新连接或断开连接。断开连接会清除该 JobPilot 账号在本机保存的 BOSS 浏览器配置。

这项功能适用于本机运行的 JobPilot。不同 JobPilot 账号各自保存专用的浏览器配置。以下命令供开发人员单独排查浏览器连接，使用独立于页面账号的 CLI 配置：

```powershell
.\.venv\Scripts\python.exe scripts/boss_browser.py login
```

在打开的专用浏览器中自行登录、完成网站验证，并确认能正常查看目标职位列表。不要提前关闭浏览器；回到终端按 Enter 验证已收到真实职位响应，程序会关闭窗口。也可以追加 `--auto-save`，列表响应出现后自动完成，无需按 Enter。账号密码只在网站中输入。

CLI 浏览器配置默认保存在 `data/boss/browser_profile/`，页面账号的配置位于其中的 `accounts/` 目录。`data/` 已被 Git 忽略，请保留在本机。旧 Playwright 会话仅可迁移到 CLI 配置。浏览器配置通过文件锁保护，同一个专用配置在登录和查询之间互斥。

仅在选择旧 Playwright 采集器时，如需使用其自带 Chromium，在 `.env` 设置 `JOBPILOT_BOSS_COLLECTOR=playwright`、`JOBPILOT_BOSS_BROWSER_CHANNEL=`，再运行：

```powershell
.\.venv\Scripts\python.exe -m playwright install chromium
```

已有 `.env` 不要用模板覆盖。更新代码和依赖后重启后端与 Streamlit。

## 使用

进入「Agent 助手」，可以输入：

- “我想了解一下后端工程师岗位薪资”——助手先追问城市及实习/全职。
- “上海，Python 后端，全职”——调用工具，最多展示 3 张招聘卡片。
- “看看杭州后端开发实习岗位”——搜索实习，保留原始日薪等单位。
- “第二个岗位要求什么？”——读取本会话最近一次采集的卡片，不重复爬取。

招聘查询不要求上传简历。当前城市支持列表由 `app/services/boss_service.py` 的 `CITIES` 定义；城市未覆盖时明确提示，不猜测城市代码。全国仅在用户明确选择时使用。每轮查询一组条件。例如“帮我搜五条上海 Agent 开发实习岗位”。

卡片包含职位、公司、薪资、地点、经验、学历、要求摘要、职位描述、公司简介、原职位链接和采集时间。取得职位详情时，岗位详情弹窗展示职位描述原文；否则展示搜索列表摘要并提示。选定岗位生成简历建议或学习计划时，会使用详情页职位描述；缺少时重新读取该职位，仍无法取得则请用户粘贴 JD 后继续。模型汇总失败时，已成功采集的卡片仍可展示。

## 配置与采集范围

```dotenv
JOBPILOT_BOSS_CONNECTION_TTL_SECONDS=86400
JOBPILOT_BOSS_TIMEOUT_SECONDS=30
JOBPILOT_BOSS_CACHE_SECONDS=300
JOBPILOT_BOSS_COLLECTOR=drission
JOBPILOT_BOSS_PROFILE_PATH=data/boss/browser_profile
JOBPILOT_BOSS_BROWSER_EXECUTABLE=
# 以下仅供旧 Playwright 采集器使用
JOBPILOT_BOSS_BROWSER_CHANNEL=msedge
JOBPILOT_BOSS_STORAGE_STATE_PATH=data/boss/storage_state.json
```

每次连接成功后，JobPilot 默认保留连接 24 小时。可在项目根目录的 .env 中设置 JOBPILOT_BOSS_CONNECTION_TTL_SECONDS（正整数，单位为秒），修改后重启后端。有效期从本机连接标记写入时开始计算，查询和重启不会续期。账户设置会显示到期时间。到期或 BOSS 提前要求登录时，点击「重新连接 BOSS 直聘」完成验证，助手会继续原查询。已登录且无匹配岗位时可直接调整条件。

默认采集器先启动 `joblist` 响应监听，再打开一个搜索页，从浏览器正常收到的 `zpData.jobList` 提取公司、薪资、地点、学历、经验、技能及标签。过滤去重后数量不足且网站提示有更多结果时，继续滚动加载，直到满足需求、没有新结果或等待超时。随后在同一专用浏览器中打开选中的职位详情页，在剩余查询时间内读取真实可见的职位描述。遇到登录或验证要求时停止详情采集并保留已经获取的岗位。软件后端查询还会排除标题明确属于数字芯片后端的岗位，除非用户明确搜索该方向。

参考 JobOS 的持久配置和响应监听模式，没有接入其逆向 CLI、手动复制 Cookie 请求、硬编码岗位兜底，也未添加关闭浏览器沙箱或伪装自动化标识的参数。浏览器仍正常执行站点校验，需要验证时由用户完成。链接仅允许 BOSS HTTPS 职位地址，不附带跟踪令牌。缓存最多 20 组成功查询，保留原采集时间；错误和空结果不缓存。旧 Playwright 实现仅从首个搜索页选取岗位，再按剩余时间读取详情。

浏览器在独立工作线程中运行，避免阻塞 FastAPI。网站验证、浏览器未安装、超时、页面结构变化或网络错误分别返回明确业务状态，模型不会将工具错误改写成招聘成功。安全验证状态会在聊天中显示「连接 BOSS直聘」帮助。

## 接口与验证

独立采集接口：`POST /api/jobs/boss/search`。

```json
{"keyword":"Python 后端","city":"上海","job_type":"fulltime"}
```

`job_type` 可为 `fulltime`、`internship`；可选参数 limit 为正整数，默认 3。响应包含 `jobs`、查询条件、`cached` 和 `warnings`。Agent 接口 `/api/agent/chat` 新增 `job_cards`；卡片随前端对应助手消息保存，后端最近 12 轮对话中也保留最近搜索结果，以支持按序号追问。历史重绘不会重新采集。

直接验证真实网站：

```powershell
.\.venv\Scripts\python.exe scripts/boss_browser.py search --keyword "Python 后端" --city 上海 --job-type fulltime
```

验证真实模型动态选择工具（会请求配置的模型，可能产生 API 费用）：

```powershell
.\.venv\Scripts\python.exe scripts/verify_boss_agent.py
```

本次真实模型验证已通过“条件不全先追问 → 补充后调用招聘工具 → 返回三张真实岗位卡片”。另以独立查询验证了杭州后端实习，保留原始日薪单位；这些结果只证明本次样例可用，后续结果取决于实时职位和站点访问状态。

自动化测试：

```powershell
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m pip check
```

浏览器 API 参考 [Playwright 官方文档](https://playwright.dev/python/docs/library) 与 [会话状态保存](https://playwright.dev/python/docs/auth#reusing-signed-in-state)。
