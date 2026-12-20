"""Launch local Embedding, FastAPI and Streamlit from one console."""

import argparse
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
from urllib.request import ProxyHandler, build_opener
from urllib.parse import urlsplit
import webbrowser


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.core.config import Settings
from app.core.embeddings import EmbeddingClient, is_local_endpoint
from app.core.errors import AppError

HOST = "127.0.0.1"
API = f"http://{HOST}:8000"
UI = f"http://{HOST}:8501"


def ensure_local_embeddings(settings):
    if not is_local_endpoint(settings.embedding_base_url):
        return
    client = EmbeddingClient(settings)
    if not client.configured():
        print("本地 Embedding 配置尚不完整，跳过自动启动。", flush=True)
        return
    endpoint = urlsplit(settings.embedding_base_url)
    port = endpoint.port or (443 if endpoint.scheme == "https" else 80)
    print("正在检查本地 Embedding 服务…", flush=True)
    try:
        with socket.create_connection((endpoint.hostname, port), timeout=1):
            pass
    except OSError:
        # The managed Ollama startup script listens on an IPv4 loopback port.
        if endpoint.hostname not in {"localhost", HOST} or endpoint.scheme != "http" or not 1024 <= port <= 65535:
            raise RuntimeError("本地 Embedding 地址无法连接，且不适用于项目 Ollama 启动脚本。") from None
        started = subprocess.run([
            "powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
            str(ROOT / "scripts" / "start_local_embeddings.ps1"), "-Port", str(port),
        ])
        if started.returncode:
            raise RuntimeError("本地 Embedding 服务启动失败，请查看上方 Ollama 日志。")
    try:
        client.embed_query("JobPilot 本地向量模型启动检查")
    except AppError as exc:
        raise RuntimeError(f"本地 Embedding 检查失败：{exc.code}，{exc.message}") from None
    print(f"本地 Embedding 已就绪：{settings.embedding_model} · {settings.embedding_dimensions} 维", flush=True)


def check_processes(servers):
    for name, process in servers.items():
        if process.poll() is not None:
            raise RuntimeError(f"{name}已退出，请查看上方日志。")


def wait_for_servers(servers):
    pending = {"后端": API + "/health", "前端": UI + "/_stcore/health"}
    local = build_opener(ProxyHandler({}))
    deadline = time.monotonic() + 60
    while pending:
        check_processes(servers)
        if time.monotonic() >= deadline:
            raise RuntimeError(f"{'、'.join(pending)}启动超时，请查看上方日志。")
        for name, url in list(pending.items()):
            try:
                with local.open(url, timeout=1) as response:
                    if response.status == 200:
                        del pending[name]
            except OSError:
                pass
        time.sleep(0.25)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true", help="验证启动后自动停止，不打开浏览器")
    args = parser.parse_args()
    os.chdir(ROOT)
    for port in (8000, 8501):
        with socket.socket() as probe:
            try:
                probe.bind((HOST, port))
            except OSError as exc:
                raise RuntimeError(f"端口 {port} 不可用。若 JobPilot 已启动，请打开 {UI}。") from exc

    print("正在检查数据库…", flush=True)
    if subprocess.call([sys.executable, "-X", "utf8", "scripts/check_database.py"]):
        return 1

    ensure_local_embeddings(Settings())
    servers = {}
    try:
        print("正在启动 JobPilot…", flush=True)
        servers["后端"] = subprocess.Popen([
            sys.executable, "-m", "uvicorn", "app.main:app", "--host", HOST, "--port", "8000",
        ])
        servers["前端"] = subprocess.Popen([
            sys.executable, "-m", "streamlit", "run", "frontend/streamlit_app.py",
            "--server.address", HOST, "--server.port", "8501", "--server.headless", "true",
            "--browser.gatherUsageStats", "false",
        ], env={**os.environ, "JOBPILOT_API_BASE_URL": API})
        wait_for_servers(servers)
        print(f"前端 {UI}  后端 {API}/docs", flush=True)
        if args.check:
            return 0
        print("请保留此窗口。按 Ctrl+C 同时停止前后端。", flush=True)
        webbrowser.open(UI)
        while True:
            time.sleep(1)
            check_processes(servers)
    finally:
        for process in servers.values():
            if process.poll() is None:
                process.terminate()
            process.wait()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("已停止。")
    except (OSError, RuntimeError) as error:
        print(f"启动失败：{error}", file=sys.stderr)
        sys.exit(1)
