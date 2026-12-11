"""Versioned, size-limited snapshots that can be rebuilt from durable records."""

import json
import logging
from urllib.parse import quote

from redis import Redis
from redis.backoff import NoBackoff
from redis.exceptions import RedisError
from redis.retry import Retry


logger = logging.getLogger("jobpilot.memory")


class RedisMemory:
    def __init__(self, settings):
        self.settings = settings
        url = settings.redis_url.get_secret_value()
        self.client = None
        if url:
            try:
                self.client = Redis.from_url(
                    url, socket_timeout=settings.memory_redis_timeout_seconds,
                    socket_connect_timeout=settings.memory_redis_timeout_seconds,
                    retry=Retry(NoBackoff(), 0),
                )
            except ValueError:
                logger.warning("memory_cache outcome=invalid_configuration")

    def close(self):
        if self.client is not None:
            self.client.close()

    def key(self, layer, owner, *parts):
        encoded = ":".join(quote(part, safe="") for part in (owner, *parts))
        return f"jobpilot:{self.settings.environment}:memory:{layer}:v1:{encoded}"

    def read(self, layer, owner, *parts, version, schema):
        if self.client is None:
            return None
        try:
            raw = self.client.get(self.key(layer, owner, *parts))
            if raw and len(raw) <= self.settings.memory_snapshot_max_bytes:
                value = json.loads(raw)
                if value["version"] == version:
                    payload = schema.model_validate(value["payload"])
                    if layer == "work":
                        self.client.expire(self.key(layer, owner, *parts), self.settings.memory_work_ttl_seconds)
                    logger.debug("memory_cache layer=%s outcome=hit", layer)
                    return payload
            logger.debug("memory_cache layer=%s outcome=miss", layer)
        except RedisError:
            logger.warning("memory_cache layer=%s outcome=unavailable", layer)
        except (ValueError, KeyError, TypeError):
            logger.debug("memory_cache layer=%s outcome=invalid", layer)
        return None

    def write(self, layer, owner, *parts, version, payload):
        if self.client is None:
            return
        ttl = self.settings.memory_short_ttl_seconds if layer == "short" else self.settings.memory_work_ttl_seconds
        raw = json.dumps({"version": version, "payload": payload.model_dump(mode="json", exclude_unset=True)},
                         ensure_ascii=False).encode()
        if len(raw) <= self.settings.memory_snapshot_max_bytes:
            try:
                self.client.set(self.key(layer, owner, *parts), raw, ex=ttl)
            except RedisError:
                logger.warning("memory_cache layer=%s outcome=write_failed", layer)

    def delete(self, layer, owner, *parts):
        if self.client is not None:
            try:
                self.client.delete(self.key(layer, owner, *parts))
            except RedisError:
                logger.warning("memory_cache layer=%s outcome=delete_failed", layer)
