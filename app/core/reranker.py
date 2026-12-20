"""Local BGE cross-encoder relevance scoring with ONNX Runtime."""

from functools import lru_cache
import logging
import os
from pathlib import Path
from threading import Lock
import time

import numpy as np

from app.core.errors import AppError


MODEL_NAME = "bge-reranker-v2-m3"
MAX_LENGTH = 512
BATCH_SIZE = 4
logger = logging.getLogger("jobpilot.reranker")
_inference_lock = Lock()


@lru_cache(maxsize=1)
def load_model(directory):
    import onnxruntime as ort
    from tokenizers import Tokenizer

    model = directory / "model_quantized.onnx"
    tokenizer_file = directory / "tokenizer.json"
    if not model.is_file() or not tokenizer_file.is_file():
        raise AppError(503, "RERANKER_MODEL_MISSING", "请先运行 scripts/setup_reranker.py 下载本地重排模型。")
    tokenizer = Tokenizer.from_file(str(tokenizer_file))
    tokenizer.enable_truncation(max_length=MAX_LENGTH)
    tokenizer.enable_padding(pad_id=tokenizer.token_to_id("<pad>"), pad_token="<pad>")
    options = ort.SessionOptions()
    options.intra_op_num_threads = min(8, os.cpu_count() or 4)
    options.inter_op_num_threads = 1
    session = ort.InferenceSession(str(model), sess_options=options, providers=["CPUExecutionProvider"])
    return tokenizer, session


def score_passages(settings, query, passages, *, deadline=None):
    """Return one sigmoid-normalized relevance score per input passage."""
    if not passages:
        return []
    deadline = deadline if deadline is not None else time.monotonic() + settings.agent_timeout_seconds
    remaining = deadline - time.monotonic()
    if remaining <= 0 or not _inference_lock.acquire(timeout=remaining):
        raise AppError(504, "RERANKER_TIMEOUT", "本地重排已超过执行时间限制。")
    try:
        tokenizer, session = load_model(Path(settings.reranker_model_directory).resolve())
        input_names = {item.name for item in session.get_inputs()}
        scores = []
        for start in range(0, len(passages), BATCH_SIZE):
            if time.monotonic() >= deadline:
                raise AppError(504, "RERANKER_TIMEOUT", "本地重排已超过执行时间限制。")
            batch = passages[start:start + BATCH_SIZE]
            encoded = tokenizer.encode_batch([(query, passage) for passage in batch])
            inputs = {
                "input_ids": np.asarray([item.ids for item in encoded], dtype=np.int64),
                "attention_mask": np.asarray([item.attention_mask for item in encoded], dtype=np.int64),
                "token_type_ids": np.asarray([item.type_ids for item in encoded], dtype=np.int64),
            }
            logits = session.run(["logits"], {name: inputs[name] for name in input_names})[0].reshape(-1)
            if len(logits) != len(batch) or not np.isfinite(logits).all():
                raise ValueError("Invalid reranker logits.")
            scores.extend((1 / (1 + np.exp(-np.clip(logits, -80, 80)))).tolist())
        if time.monotonic() >= deadline:
            raise AppError(504, "RERANKER_TIMEOUT", "本地重排已超过执行时间限制。")
        return scores
    except AppError:
        raise
    except Exception as exc:
        logger.warning("local_reranker_failed error_type=%s", type(exc).__name__)
        raise AppError(503, "RERANKER_UNAVAILABLE", "本地重排模型加载或推理失败。") from None
    finally:
        _inference_lock.release()
