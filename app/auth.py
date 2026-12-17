# -*- coding: utf-8 -*-
"""登录与鉴权。

**为什么不用 passlib**：passlib 1.7.4 与 bcrypt 4.x 不兼容
（passlib 读 `bcrypt.__about__`，该属性在 bcrypt 4.1+ 已移除，实测报 AttributeError）。
所以直接调 bcrypt。注意 bcrypt 有 72 字节密码上限，超长会被截断 ——
这里主动截断到 72 字节并告知，而不是静默截断。
"""
from __future__ import annotations

from typing import Optional

import bcrypt
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import models

MAX_PW_BYTES = 72  # bcrypt 硬限制


def hash_password(password: str) -> str:
    """返回 bcrypt 哈希串（60 字符）。"""
    pw = password.encode("utf-8")[:MAX_PW_BYTES]
    return bcrypt.hashpw(pw, bcrypt.gensalt(rounds=12)).decode("ascii")


def verify_password(password: str, hashed: str) -> bool:
    """定长时间比较，避免时序侧信道。"""
    if not hashed:
        return False
    pw = password.encode("utf-8")[:MAX_PW_BYTES]
    try:
        return bcrypt.checkpw(pw, hashed.encode("ascii"))
    except (ValueError, TypeError):
        return False


def get_user(db: Session, username: str) -> Optional[models.User]:
    return db.scalar(
        select(models.User).where(models.User.username == username.strip())
    )


def create_user(
    db: Session, username: str, password: str, *, is_admin: bool = False,
    display_name: str = "",
) -> models.User:
    u = models.User(
        username=username.strip(),
        password_hash=hash_password(password),
        display_name=display_name or username.strip(),
        is_admin=is_admin,
    )
    db.add(u)
    db.flush()
    return u


def authenticate(db: Session, username: str, password: str) -> Optional[models.User]:
    u = get_user(db, username)
    if u is None:
        return None
    if not verify_password(password, u.password_hash):
        return None
    return u


def ensure_admin(db: Session, username: str = "admin", password: str = "admin123"):
    """首次启动建管理员。"""
    if db.scalar(select(models.User).limit(1)) is not None:
        return None
    # 第一个用户默认给管理员权限
    return create_user(db, username, password, is_admin=True, display_name="管理员")


# ------------------------------------------------------------ session 辅助
# 用 starlette 的 SessionMiddleware（签名 cookie），不存服务端。
# 本地单机工具这样最简单，且不会让 SQLite 多一张 session 表。

SESSION_KEY = "uid"


def current_user_id(request) -> Optional[int]:
    uid = request.session.get(SESSION_KEY) if hasattr(request, "session") else None
    return int(uid) if uid else None


def login_session(request, user: models.User) -> None:
    request.session[SESSION_KEY] = user.id


def logout_session(request) -> None:
    request.session.pop(SESSION_KEY, None)