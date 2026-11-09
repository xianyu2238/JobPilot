"""Bounded embedding requests with strict vector validation and no raw data logs."""

import logging
import math
import time
import ipaddress
from urllib.parse import urlsplit

import httpx

from app.core.errors import AppError

logger = logging.getLogger("jobpilot.embeddings")


def is_local_endpoint(url):
    host = urlsplit(url).hostname
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host or "").is_loopback
    except ValueError:
        return False


class EmbeddingClient:
    def __init__(self, settings, transport=None):
        self.settings, self.transport = settings, transport

    def key_source(self):
        settings = self.settings
        if settings.embedding_api_key.get_secret_value():
            return "dedicated"
        if (settings.embedding_reuse_llm_key and settings.embedding_base_url
                and settings.embedding_base_url == settings.llm_base_url
                and settings.llm_api_key.get_secret_value()):
            return "chat_key_same_endpoint"
        return "missing"

    def configured(self):
        settings = self.settings
        return bool(settings.embedding_base_url and settings.embedding_model
                    and settings.embedding_dimensions and self.key_source() != "missing")

    def _key(self):
        if not self.configured():
            raise AppError(503, "EMBEDDING_NOT_CONFIGURED", "请配置 Embedding 地址、模型、向量维度和密钥；复用聊天密钥需显式开启且服务地址相同。")
        return (self.settings.embedding_api_key if self.key_source() == "dedicated" else self.settings.llm_api_key).get_secret_value()

    def embed_query(self, query, *, deadline=None):
        if not isinstance(query, str) or not query.strip():
            raise AppError(422, "EMBEDDING_INPUT_INVALID", "查询内容不能为空。")
        instruction = self.settings.embedding_query_instruction
        text = f"Instruct: {instruction}\nQuery: {query}" if instruction else query
        return self.embed_documents([text], deadline=deadline)[0]

    def embed_documents(self, texts, *, deadline=None):
        key = self._key()
        settings = self.settings
        if not isinstance(texts, list) or not 1 <= len(texts) <= 256:
            raise AppError(422, "EMBEDDING_INPUT_INVALID", "每次向量处理需提供1–256段文字。")
        if any(not isinstance(item, str) or not item.strip() or len(item) > settings.embedding_max_text_chars for item in texts):
            raise AppError(422, "EMBEDDING_INPUT_INVALID", "向量输入为空或超过单段长度上限，请先正确切块。")
        deadline = deadline if deadline is not None else time.monotonic() + settings.embedding_timeout_seconds
        vectors = []
        for start in range(0, len(texts), settings.embedding_batch_size):
            vectors.extend(self._batch(texts[start:start + settings.embedding_batch_size], key, deadline))
        return vectors

    def _batch(self, texts, key, deadline):
        settings = self.settings
        body = {"model": settings.embedding_model, "input": texts, "encoding_format": "float"}
        if settings.embedding_send_dimensions:
            body["dimensions"] = settings.embedding_dimensions
        for attempt in range(2):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AppError(504, "EMBEDDING_TIMEOUT", "向量处理超时，请减少本批数量后重试。")
            started = time.monotonic()
            try:
                proxy = None if is_local_endpoint(settings.embedding_base_url) else settings.embedding_proxy or settings.llm_proxy or None
                with httpx.Client(transport=self.transport, proxy=proxy, trust_env=False,
                    timeout=httpx.Timeout(min(settings.embedding_timeout_seconds, remaining), connect=min(10, remaining))) as client:
                    response = client.post(settings.embedding_base_url + "/embeddings", json=body,
                        headers={"Authorization": "Bearer " + key})
            except httpx.TimeoutException:
                raise AppError(504, "EMBEDDING_TIMEOUT", "向量服务请求超时，未自动重复提交该批内容。") from None
            except httpx.RequestError:
                raise AppError(502, "EMBEDDING_UPSTREAM_ERROR", "无法连接向量服务，请检查地址、网络和代理。") from None
            logger.info("embedding_response model=%s count=%s dimensions=%s status=%s duration_ms=%s", settings.embedding_model,
                len(texts), settings.embedding_dimensions, response.status_code, round((time.monotonic() - started) * 1000))
            if response.status_code in {502, 503, 504} and attempt == 0:
                continue
            if response.status_code in {401, 403}:
                raise AppError(502, "EMBEDDING_AUTH_FAILED", "向量服务拒绝访问，请检查密钥及模型权限。")
            if response.status_code == 429:
                raise AppError(503, "EMBEDDING_RATE_LIMIT", "向量服务限流或额度不足，请检查账户后重试。")
            if response.status_code >= 300:
                raise AppError(502, "EMBEDDING_UPSTREAM_ERROR", "向量服务请求失败，请检查模型名称、输入限制和接口兼容性。")
            if time.monotonic() > deadline:
                raise AppError(504, "EMBEDDING_TIMEOUT", "向量处理已超过本轮时间限制。")
            try:
                if len(response.content) > 10 * 1024 * 1024:
                    raise ValueError("response size")
                data = response.json()["data"]
                if not isinstance(data, list) or len(data) != len(texts):
                    raise ValueError("response count")
                ordered = [None] * len(texts)
                for item in data:
                    index, vector = item["index"], item["embedding"]
                    if type(index) is not int or not 0 <= index < len(texts) or ordered[index] is not None:
                        raise ValueError("response ordering")
                    if not isinstance(vector, list) or len(vector) != settings.embedding_dimensions:
                        raise ValueError("vector dimensions")
                    if any(type(value) not in (int, float) or not math.isfinite(value) for value in vector):
                        raise ValueError("invalid vector value")
                    norm = math.hypot(*vector)
                    if not norm or not math.isfinite(norm):
                        raise ValueError("invalid vector norm")
                    ordered[index] = [value / norm for value in vector]
                return ordered
            except (ValueError, TypeError, KeyError, IndexError, OverflowError):
                raise AppError(502, "EMBEDDING_OUTPUT_INVALID", "向量返回的数量、序号、维度或数值不符合配置，未保存本批结果。") from None
        raise AppError(502, "EMBEDDING_UPSTREAM_ERROR", "向量服务暂不可用。")
