"""Argon2 password hashes and revocable opaque login sessions."""

import hashlib
import secrets
from datetime import timedelta, timezone

from argon2 import PasswordHasher
from argon2.exceptions import VerificationError, InvalidHashError
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from app.core.errors import AppError
from app.models.base import utc_now
from app.models.persistence import AuthSession, User
from app.schemas.auth import LoginResponse, UserInfo

HASHER = PasswordHasher()
# Unknown users still incur password verification, without recording their password.
DUMMY_HASH = HASHER.hash(secrets.token_urlsafe(32))


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def public_user(user):
    return UserInfo(id=user.id, email=user.email, display_name=user.display_name)


def verify_password(encoded, password):
    try:
        return HASHER.verify(encoded, password)
    except (VerificationError, InvalidHashError):
        return False


class AuthService:
    def __init__(self, database, settings):
        self.db, self.settings = database, settings

    def register(self, body):
        encoded = HASHER.hash(body.password.get_secret_value())
        try:
            with self.db.transaction() as session:
                user = User(email=body.email, display_name=body.display_name, password_hash=encoded)
                session.add(user)
                session.flush()
                return public_user(user)
        except IntegrityError:
            raise AppError(409, "EMAIL_REGISTERED", "该邮箱已注册，请直接登录。") from None

    def login(self, body):
        with self.db.transaction() as session:
            user = session.scalar(select(User).where(User.email == body.email).with_for_update())
            password = body.password.get_secret_value()
            if not verify_password(user.password_hash if user else DUMMY_HASH, password):
                raise AppError(401, "LOGIN_FAILED", "邮箱或密码不正确。")
            if HASHER.check_needs_rehash(user.password_hash):
                user.password_hash = HASHER.hash(password)
            token = secrets.token_urlsafe(48)
            expires = utc_now() + timedelta(hours=self.settings.auth_session_hours)
            session.add(AuthSession(user_id=user.id, token_digest=digest(token), expires_at=expires))
            return LoginResponse(user=public_user(user), access_token=token, expires_at=expires)

    def authenticate(self, authorization):
        return self.authenticated_session(authorization)[0]

    def authenticated_session(self, authorization):
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() != "bearer" or not 32 <= len(token) <= 256:
            raise AppError(401, "AUTH_REQUIRED", "请先登录。")
        with self.db.transaction() as session:
            result = session.execute(select(User, AuthSession.expires_at).join(AuthSession, AuthSession.user_id == User.id).where(
                AuthSession.token_digest == digest(token), AuthSession.revoked_at.is_(None),
                AuthSession.expires_at > utc_now(),
            )).first()
            if result is None:
                raise AppError(401, "AUTH_EXPIRED", "登录已失效，请重新登录。")
            user, expires = result
            if expires.tzinfo is None:
                expires = expires.replace(tzinfo=timezone.utc)
            return public_user(user), expires

    def logout(self, token):
        with self.db.transaction() as session:
            session.execute(update(AuthSession).where(AuthSession.token_digest == digest(token)).values(revoked_at=utc_now()))

    def profile(self, user_id, body):
        with self.db.transaction() as session:
            user = session.get(User, user_id)
            user.display_name = body.display_name
            session.flush()
            return public_user(user)

    def password(self, user_id, body):
        with self.db.transaction() as session:
            user = session.scalar(select(User).where(User.id == user_id).with_for_update())
            if not verify_password(user.password_hash, body.current_password.get_secret_value()):
                raise AppError(400, "PASSWORD_INCORRECT", "原密码不正确。")
            user.password_hash = HASHER.hash(body.new_password.get_secret_value())
            session.execute(update(AuthSession).where(AuthSession.user_id == user_id, AuthSession.revoked_at.is_(None)).values(revoked_at=utc_now()))
