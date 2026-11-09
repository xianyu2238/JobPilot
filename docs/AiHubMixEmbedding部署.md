# AiHubMix 在线 Embedding

用户已选择改用在线接口。当前配置为 AiHubMix 的 `qwen3-embedding-0.6b`，地址 `https://aihubmix.com/v1`，实际验证输出1024维；向量仍由本地 PostgreSQL + pgvector 存储。无需继续下载 Ollama 或 Qwen 本地模型。

项目 `.env` 显式开启 `JOBPILOT_EMBEDDING_REUSE_LLM_KEY=true`，复用同一 AiHubMix 地址已有聊天密钥，不在文档中记录密钥。独立 Embedding 密钥留空；以后可单独配置。聊天模型和数据库配置没有改动。

本机直连 AiHubMix 超时，通过 Windows 已启用的 `http://127.0.0.1:7897` 代理验证成功。该地址仅用于本机 `JOBPILOT_EMBEDDING_PROXY`，不是服务商通用配置；代理需保持运行，端口变化时更新此项。独立代理优先于聊天代理，本地 Ollama 请求绕过两者。

查询使用指令 `Given a question, retrieve relevant passages that answer the question.`，文档不加查询指令。每批4段、每段最多1800字符、超时120秒，暂不发送可选 dimensions 参数。后续按服务限制与题库评估调整。

验证命令：

```powershell
.\.venv\Scripts\python.exe scripts/check_embeddings.py
.\.venv\Scripts\python.exe scripts/check_rag_environment.py
```

2026-11-09 已完成在线连通性检查：2条合成文档、1条合成查询，输出1024维，相关文档相似度0.673800、无关文档0.166038。单次接口还验证了1条英文合成文本。测试未发送 PDF 内容、未写入知识库表，不代表真实题库检索质量验收。

下一步为知识库表迁移及7份 PDF 结构化解析、分块和入库。在线向量化会把待处理文本发送至 AiHubMix，产生按供应商规则计费的调用；原始文件及向量保存在本地。模型、查询指令或维度改变后，需重新构建相应索引，不能将 BGE-M3 与 Qwen 的向量混用，即使同为1024维。

修改配置后重启后端，使新配置生效。本地 BGE-M3 的模型文件保留作为可选方案，旧部署说明只作历史参考。

参考：[AiHubMix 模型页面](https://aihubmix.com/model/qwen3-embedding-0.6b)。
