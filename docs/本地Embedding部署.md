# 本地 Embedding 部署

> 历史可选方案：用户现已选择 AiHubMix 在线 Qwen3 Embedding，当前 `.env` 不再使用本地 BGE-M3。参见 [当前在线部署](AiHubMixEmbedding部署.md)。

## 运行方案

复用本机已安装的 Ollama，在 `http://127.0.0.1:11435` 启动项目独立服务；不替换原11434服务。模型与日志保存在项目E盘目录，环境变量仅传递给项目服务，不修改系统或用户全局设置。

首个部署模型为 `bge-m3`，预期输出1024维向量。原候选 Qwen3 Embedding 需要更新本机较旧的 Ollama；官方新版程序包约1.5 GiB，实际下载速度不足，因此先使用兼容现有运行时的 BGE-M3。模型选择以用户的中文题库检索效果为后续评估依据，不声称未经测试的准确率优势。

当前本地服务只负责向量化，用户账号、文件、向量和检索结果仍由 JobPilot 后端及 PostgreSQL 管理。最终回答继续使用原在线聊天模型；本地向量化不等于整个问答流程离线。

## 目录

| 内容 | 位置 |
| --- | --- |
| Ollama 程序 | 复用本机安装的 `ollama.exe` |
| 模型文件 | `data/ollama/models/` |
| 服务日志 | `data/ollama/logs/` |
| 项目服务进程记录 | `data/ollama/runtime.json` |
| 本地连接配置 | 已有 `.env` 中的 `JOBPILOT_EMBEDDING_*` |

这些本地模型和运行状态均在 Git 忽略目录中，不应提交模型文件或 `.env`。

## 启动、停止与下载

在项目根目录执行以下启动命令。脚本自动查找本机 Ollama，也支持显式传入 `-OllamaExecutable`。已运行的项目服务会复用；端口被其他进程占用时停止并提示，不会替换其他服务。

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File scripts/start_local_embeddings.ps1
```

初次下载模型可以在同一 PowerShell 中，将客户端指向项目服务后执行：

```powershell
$env:OLLAMA_HOST = 'http://127.0.0.1:11435'
ollama pull bge-m3
```

模型将保存在服务配置的E盘目录，而不是客户端所在目录。只需首次下载，后续重启不需要重复拉取。

停止项目服务：

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File scripts/stop_local_embeddings.ps1
```

脚本校验已记录的进程与可执行文件身份，仅停止项目管理的服务。关闭服务会释放模型及GPU资源，重新运行启动脚本即可恢复；开机后未设置自动启动时也需执行启动命令。

## 项目配置

```dotenv
JOBPILOT_EMBEDDING_BASE_URL=http://127.0.0.1:11435/v1
JOBPILOT_EMBEDDING_MODEL=bge-m3
JOBPILOT_EMBEDDING_DIMENSIONS=1024
JOBPILOT_EMBEDDING_API_KEY=ollama
JOBPILOT_EMBEDDING_REUSE_LLM_KEY=false
JOBPILOT_EMBEDDING_SEND_DIMENSIONS=false
JOBPILOT_EMBEDDING_BATCH_SIZE=4
JOBPILOT_EMBEDDING_TIMEOUT_SECONDS=120
JOBPILOT_EMBEDDING_MAX_TEXT_CHARS=1800
JOBPILOT_EMBEDDING_QUERY_INSTRUCTION=
```

`ollama` 是兼容接口的本地占位值，不是云平台密钥；不复用聊天密钥。客户端对 loopback 地址绕过云模型代理，并检查返回数量、顺序、维度、有限数值和非零向量后归一化。单段字符上限用于约束输入，不代表精确的token计数；题库入库仍需正确分块并验证服务端限制。

## 验证

```powershell
.\.venv\Scripts\python.exe scripts/check_embeddings.py
.\.venv\Scripts\python.exe scripts/check_rag_environment.py
```

前者只用两条合成文档和一个合成问题验证本地接口，输出维度和相似度排序；不发送PDF、不写数据库。后者检查 pgvector 与配置完整性，不能代替实际模型请求验证。

使用 `OLLAMA_HOST=http://127.0.0.1:11435` 对应的 `ollama ps` 或服务的 `/api/ps` 查看模型/GPU加载情况；首次加载比后续请求慢，模型闲置后可能自动卸载。确认实际 GPU 运行后再记录耗时，不能仅根据安装了显卡推断已使用 GPU。

参考：[BGE-M3 官方模型页](https://ollama.com/library/bge-m3)、[Ollama Windows](https://docs.ollama.com/windows)、[兼容接口说明](https://docs.ollama.com/api/openai-compatibility)。

## 本机验证结果（2026-11-09）

- 模型下载完成，Ollama 校验通过，模型清单指纹为 `7907646426070047a77226ac3e684fbbe8410524f7b4a74d02837e43f2146bab`。后续入库应保存模型指纹及配置，模型变更时不能直接沿用旧向量。
- 实际输出1024维。中文合成问题与相关RAG文档相似度约0.686，无关面包文档约0.324，简单语义排序通过；这些数字不是题库准确率。
- CUDA 日志确认25/25层加载到 RTX 4080 SUPER，`/api/ps` 报告模型显存1808326656字节，约1.68 GiB。
- 3次热启动单问题向量化约138、162、155毫秒，仅针对短合成文字，不代表整份PDF的处理速度或并发性能。
- 使用真实1024维向量在 `jobpilot` 的 pgvector 执行临时查询，相关资料排名第一；没有创建测试业务表或写入题库向量。
- 重复启动、停止后重启及模型文件保留均已验证；全量192项测试通过，依赖检查无冲突。
- 原始检查记录保存在 `output/local_embedding_deployment.json`；7份PDF仍未解析切块入库，下一步实施资料处理及知识库数据表迁移。
