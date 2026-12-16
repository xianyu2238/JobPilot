# AiHubMix 在线 Embedding

以下示例使用 AiHubMix 的 `qwen3-embedding-0.6b`，向量保存在 PostgreSQL。在线向量化会将待处理文本发送至服务商，可能产生费用。如需在本地处理向量，请参考 [本地 Embedding 部署](本地Embedding部署.md)。

在本地 `.env` 中设置以下参数。

```dotenv
JOBPILOT_EMBEDDING_BASE_URL=https://aihubmix.com/v1
JOBPILOT_EMBEDDING_MODEL=qwen3-embedding-0.6b
JOBPILOT_EMBEDDING_DIMENSIONS=1024
JOBPILOT_EMBEDDING_BATCH_SIZE=4
JOBPILOT_EMBEDDING_MAX_TEXT_CHARS=1800
JOBPILOT_EMBEDDING_TIMEOUT_SECONDS=120
JOBPILOT_EMBEDDING_SEND_DIMENSIONS=false
JOBPILOT_EMBEDDING_QUERY_INSTRUCTION=Given a question, retrieve relevant passages that answer the question.
```

将密钥填入 `JOBPILOT_EMBEDDING_API_KEY`。如需复用聊天密钥，确保两个服务的地址完全相同，留空独立密钥并设置 `JOBPILOT_EMBEDDING_REUSE_LLM_KEY=true`。需要单独设置代理时可填写 `JOBPILOT_EMBEDDING_PROXY`。

修改配置后重启后端，运行以下命令检查模型和数据库连接。

```powershell
.\.venv\Scripts\python.exe scripts/check_embeddings.py
.\.venv\Scripts\python.exe scripts/check_rag_environment.py
```

更换模型、查询指令或维度后需要重新构建相应索引。即使维度相同，BGE-M3 和 Qwen 的向量也不能混用。

参考：[AiHubMix 模型页面](https://aihubmix.com/model/qwen3-embedding-0.6b)。
