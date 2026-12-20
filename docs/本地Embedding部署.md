# 本地 Embedding 部署

本地方案使用 Ollama 运行 `bge-m3`，生成 1024 维向量。项目服务监听 `http://127.0.0.1:11435`，与默认的 11434 端口分开。聊天模型仍使用单独的配置。也可选择 [AiHubMix 在线部署](AiHubMixEmbedding部署.md)。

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

首次配置和下载模型后，运行根目录的 `启动JobPilot.cmd` 会自动检查本地 Embedding，按需启动项目的 Ollama 服务并验证配置的向量模型，然后启动前后端。单独启动向量服务时，可在项目根目录执行以下命令。脚本自动查找本机 Ollama，也支持显式传入 `-OllamaExecutable`。已运行的项目服务会复用；端口被其他进程占用时停止并提示。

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

## 本地 Reranker

知识库问答使用 BGE-reranker-v2-m3 的量化 ONNX 模型对 RRF 融合后的候选片段打分。模型在后端进程中首次检索时加载，使用 CPU 推理。选择最多 3 个达到相关性阈值且所属小节不同的片段，再交由 LLM 生成带引用的回答。

首次安装依赖后，在项目根目录下载模型与 tokenizer，脚本支持断点续传及 SHA256 校验。量化模型及 tokenizer 合计约 588 MB，存放在 Git 忽略的 `data/reranker/bge-reranker-v2-m3/`。

```powershell
.\.venv\Scripts\python.exe scripts/setup_reranker.py
# 如需使用本地下载代理
.\.venv\Scripts\python.exe scripts/setup_reranker.py --proxy http://127.0.0.1:7897
```

可通过 `JOBPILOT_RERANKER_MODEL_DIRECTORY` 配置模型目录，并通过 `JOBPILOT_RERANKER_MIN_SCORE` 调整归一化相关性分数阈值（默认 0.1）。模型不可用时降级使用 RRF 排序，Trace 的 `knowledge.rerank` 记录重排分数或错误。

参考：[BGE-reranker-v2-m3 模型](https://huggingface.co/BAAI/bge-reranker-v2-m3)、[ONNX 量化版本](https://huggingface.co/onnx-community/bge-reranker-v2-m3-ONNX)。

参考：[BGE-M3 官方模型页](https://ollama.com/library/bge-m3)、[Ollama Windows](https://docs.ollama.com/windows)、[兼容接口说明](https://docs.ollama.com/api/openai-compatibility)。
