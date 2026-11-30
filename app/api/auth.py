"""Account endpoints and the trusted Streamlit browser cookie bridge."""

from urllib.parse import urlsplit

from fastapi import APIRouter, Request, Response

from app.core.errors import AppError
from app.models.base import utc_now
from app.schemas.auth import SESSION_COOKIE, Credentials, LoginResponse, PasswordInput, ProfileInput, RegisterInput, UserInfo

router = APIRouter(prefix="/api/auth", tags=["accounts"])


BROWSER_SESSION_PATH = "/api/auth/browser-session"
# Streamlit reads this cookie from its initial WebSocket handshake.
SESSION_COOKIE_PATH = "/_stcore/stream"


def browser_session_headers(request):
    origin = request.headers.get("origin", "")
    allowed = {item.strip() for item in request.app.state.settings.browser_origins.split(",")}
    if not origin or origin not in allowed or urlsplit(origin).hostname != request.url.hostname:
        raise AppError(403, "BROWSER_ORIGIN_FORBIDDEN", "此页面地址不能保存登录状态。")
    return {
        "Access-Control-Allow-Origin": origin,
        "Access-Control-Allow-Credentials": "true",
        "Access-Control-Allow-Methods": "POST, DELETE",
        "Access-Control-Allow-Headers": "Authorization",
        "Vary": "Origin",
    }


@router.options("/browser-session", status_code=204)
def browser_session_preflight(request: Request):
    return Response(status_code=204, headers=browser_session_headers(request))


@router.post("/browser-session", status_code=204)
def store_browser_session(request: Request):
    response = Response(status_code=204, headers=browser_session_headers(request))
    authorization = request.headers.get("authorization", "")
    _, expires = service(request).authenticated_session(authorization)
    remaining = int((expires - utc_now()).total_seconds())
    if remaining <= 0:
        raise AppError(401, "AUTH_EXPIRED", "登录已失效，请重新登录。")
    response.set_cookie(
        key=SESSION_COOKIE, value=authorization.partition(" ")[2], max_age=remaining,
        path=SESSION_COOKIE_PATH, secure=request.url.scheme == "https", httponly=True, samesite="lax",
    )
    return response


@router.delete("/browser-session", status_code=204)
def clear_browser_session(request: Request):
    response = Response(status_code=204, headers=browser_session_headers(request))
    response.delete_cookie(
        key=SESSION_COOKIE, path=SESSION_COOKIE_PATH,
        secure=request.url.scheme == "https", httponly=True, samesite="lax",
    )
    return response


def service(request):
    if request.app.state.auth is None:
        raise AppError(503, "DATABASE_NOT_CONFIGURED", "请先配置数据库并执行迁移。")
    return request.app.state.auth


@router.post("/register", response_model=UserInfo, status_code=201)
def register(body: RegisterInput, request: Request):
    return service(request).register(body)


@router.post("/login", response_model=LoginResponse)
def login(body: Credentials, request: Request):
    return service(request).login(body)


@router.get("/me", response_model=UserInfo)
def me(request: Request):
    return request.state.user


@router.patch("/me", response_model=UserInfo)
def profile(body: ProfileInput, request: Request):
    return service(request).profile(request.state.user.id, body)


@router.post("/password", status_code=204)
def password(body: PasswordInput, request: Request):
    service(request).password(request.state.user.id, body)
    return Response(status_code=204)


@router.post("/logout", status_code=204)
def logout(request: Request):
    service(request).logout(request.headers.get("authorization", "").partition(" ")[2])
    return Response(status_code=204)
