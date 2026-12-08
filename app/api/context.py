"""Per-request resources are owner-scoped; legacy memory exists only in unit tests."""

from ipaddress import ip_address
from types import SimpleNamespace

from app.core.errors import AppError
from app.services.boss_service import BossJobService

def store(request):
    return getattr(request.state, "store", request.app.state.store)


def sessions(request):
    return getattr(request.state, "sessions", request.app.state.agent_sessions)


def generator(request):
    return getattr(request.state, "generator", request.app.state.resume_generator)


def boss_owner(request):
    user = getattr(request.state, "user", None)
    if user is None:
        raise AppError(401, "AUTH_REQUIRED", "请先登录 JobPilot。")
    settings = request.app.state.settings
    local = False
    if request.client:
        try:
            local = ip_address(request.client.host).is_loopback
        except ValueError:
            pass
    if (settings.environment == "development" and local or settings.environment == "test") and settings.boss_collector == "drission":
        return user.id
    raise AppError(503, "BOSS_LOCAL_BROWSER_REQUIRED", "BOSS 连接需要在运行 JobPilot 的本机使用专用浏览器。")


def boss_jobs(request):
    app = request.app.state
    if not getattr(request.state, "user", None) or not isinstance(app.boss_jobs, BossJobService):
        return app.boss_jobs
    try:
        owner = boss_owner(request)
    except AppError as exc:
        async def unavailable(_, error=exc):
            raise error

        return SimpleNamespace(search=unavailable)
    return app.boss_connections.scoped_service(app.boss_jobs, owner)
