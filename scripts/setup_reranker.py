"""Download the local BGE reranker ONNX weights and tokenizer."""

import argparse
from hashlib import file_digest
from pathlib import Path
import sys

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.core.config import Settings


MODEL_URL = "https://huggingface.co/onnx-community/bge-reranker-v2-m3-ONNX/resolve/90213ffc6a8e6f051a6331269a0f5526cdd896f6"
FILES = (
    ("tokenizer.json", "tokenizer.json", 17082900, "8bf8afbfd11306bd872018c53bfdf2e160a56f8edbcf49933324404791c148d3"),
    ("onnx/model_quantized.onnx", "model_quantized.onnx", 570727094, "912fc1215c2dbff6499700534bd8d31253af01573861abbfc43afd1fab6cce5d"),
)


def checksum(path):
    with path.open("rb") as file:
        return file_digest(file, "sha256").hexdigest()


def download(client, directory, remote_name, filename, size, digest):
    target = directory / filename
    if target.is_file() and checksum(target) == digest:
        print(f"{filename} 已就绪", flush=True)
        return
    partial = directory / f"{filename}.part"
    offset = partial.stat().st_size if partial.exists() else 0
    if offset >= size:
        if offset == size and checksum(partial) == digest:
            partial.replace(target)
            return
        offset = 0
    headers = {"Range": f"bytes={offset}-"} if offset else {}
    with client.stream("GET", f"{MODEL_URL}/{remote_name}", headers=headers) as response:
        response.raise_for_status()
        append = offset > 0 and response.status_code == 206
        if append and not response.headers.get("content-range", "").startswith(f"bytes {offset}-"):
            raise RuntimeError("模型下载返回的断点续传位置不正确。")
        downloaded = offset if append else 0
        next_report = downloaded + 32 * 1024 * 1024
        with partial.open("ab" if append else "wb") as file:
            for data in response.iter_bytes(chunk_size=1024 * 1024):
                file.write(data)
                downloaded += len(data)
                if downloaded >= next_report:
                    print(f"{filename}: {downloaded / (1024 * 1024):.0f} MiB", flush=True)
                    next_report += 32 * 1024 * 1024
    if checksum(partial) != digest:
        raise RuntimeError(f"{filename} 校验失败，请重新下载。")
    partial.replace(target)
    print(f"{filename} 下载及校验完成", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--proxy", help="可选下载代理，例如 http://127.0.0.1:7897")
    args = parser.parse_args()
    directory = ROOT / Settings().reranker_model_directory
    directory.mkdir(parents=True, exist_ok=True)
    with httpx.Client(proxy=args.proxy, follow_redirects=True, timeout=httpx.Timeout(60, connect=15)) as client:
        for remote_name, filename, size, digest in FILES:
            download(client, directory, remote_name, filename, size, digest)


if __name__ == "__main__":
    main()
