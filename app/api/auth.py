"""Account endpoints. Middleware authenticates all but register/login."""

from fastapi import APIRouter, Request, Response

from app.core.errors import AppError
from app.schemas.auth import Credentials, LoginResponse, PasswordInput, ProfileInput, RegisterInput, UserInfo

router = APIRouter(prefix="/api/auth", tags=["accounts"])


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
