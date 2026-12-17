# -*- coding: utf-8 -*-
"""内部反馈队列。

形似 PR 的评审流：提交 → 待评审 → 采纳/驳回。
截图可选推送到 GitHub Issue（用本机已登录的 gh CLI）。

截图存 data/feedback/ 下，数据库只存路径。
"""
from __future__ import annotations

import base64
import re
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import db as database
from . import models

FEEDBACK_DIR = database.DATA_DIR / "feedback"
MAX_SHOT_BYTES = 4 * 1024 * 1024  # 4MB

ALLOWED_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def list_feedback(db: Session, status: Optional[str] = None) -> list[models.Feedback]:
    q = select(models.Feedback).order_by(models.Feedback.created_at.desc())
    if status:
        q = q.where(models.Feedback.status == status)
    return list(db.scalars(q))


def save_screenshot(data_url: str) -> Optional[str]:
    """把 base64 data URL 存成文件，返回相对路径。

    走 base64 JSON 而不是 multipart —— 前端用 canvas.toDataURL 直接拿，
    这是 MeetingRoom 项目的做法，比处理 UploadFile 简单。
    """
    if not data_url:
        return None

    # data:image/png;base64,xxxx
    m = re.match(r"^data:image/(\w+);base64,(.+)$", data_url, re.DOTALL)
    if not m:
        return None

    ext = m.group(1).lower()
    if ext == "jpeg":
        ext = "jpg"
    if f".{ext}" not in ALLOWED_EXT:
        return None

    try:
        raw = base64.b64decode(m.group(2))
    except (ValueError, TypeError):
        return None

    if len(raw) > MAX_SHOT_BYTES:
        return None

    FEEDBACK_DIR.mkdir(parents=True, exist_ok=True)
    fname = f"fb_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}.{ext}"
    (FEEDBACK_DIR / fname).write_bytes(raw)
    return f"feedback/{fname}"


def create_feedback(
    db: Session,
    *,
    title: str,
    description: str,
    category: str = "bug",
    user_id: Optional[int] = None,
    screenshot_data_url: str = "",
) -> models.Feedback:
    shot = save_screenshot(screenshot_data_url) if screenshot_data_url else None
    fb = models.Feedback(
        title=title.strip()[:200],
        description=description.strip(),
        category=category,
        user_id=user_id,
        screenshot_path=shot or "",
    )
    db.add(fb)
    db.flush()
    return fb


def review(db: Session, feedback_id: int, status: str, note: str = "") -> bool:
    fb = db.get(models.Feedback, feedback_id)
    if fb is None or status not in ("accepted", "rejected", "done", "pending"):
        return False
    fb.status = status
    fb.review_note = note
    fb.reviewed_at = _now()
    db.flush()
    return True


# ------------------------------------------------------------ GitHub 推送


def github_repo_configured() -> bool:
    """是否配置了要推送的 GitHub 仓库。"""
    s = get_setting("github_repo")
    return bool(s)


def get_setting(key: str, default: str = "") -> str:
    with database.session_scope() as db:
        row = db.get(models.Setting, key)
        return row.value if row else default


def set_setting(key: str, value: str) -> None:
    with database.session_scope() as db:
        row = db.get(models.Setting, key)
        if row is None:
            db.add(models.Setting(key=key, value=value))
        else:
            row.value = value
            row.updated_at = _now()


def gh_available() -> tuple[bool, str]:
    """检查 gh CLI 是否可用且已登录。"""
    exe = shutil.which("gh")
    if not exe:
        return False, "未找到 gh 命令行工具"
    try:
        r = subprocess.run(
            ["gh", "auth", "status"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20,
        )
    except (subprocess.TimeoutExpired, OSError) as e:
        return False, f"gh 调用失败: {e}"
    if r.returncode != 0:
        return False, "gh 未登录，请运行 gh auth login"
    return True, "gh 已登录"


def push_to_github(feedback_id: int) -> tuple[bool, str]:
    """把一条反馈推成 GitHub Issue。

    截图无法通过 gh CLI 直接附加（需要先上传到 issue 附件再取 URL），
    所以这里把截图路径与本地可访问链接写进正文，用户可手动补图。
    """
    ok, msg = gh_available()
    if not ok:
        return False, msg

    repo = get_setting("github_repo")
    if not repo:
        return False, "未配置仓库（在设置页填 owner/repo）"

    with database.session_scope() as db:
        fb = db.get(models.Feedback, feedback_id)
        if fb is None:
            return False, "反馈不存在"
        title, desc, shot, cat = fb.title, fb.description, fb.screenshot_path, fb.category

    body = f"{desc}\n\n---\n*类别: {cat}*\n"
    if shot:
        body += f"\n截图（本地路径）: `{shot}`\n"

    try:
        r = subprocess.run(
            [
                "gh", "issue", "create",
                "--repo", repo,
                "--title", title[:200],
                "--body", body,
            ],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=40,
        )
    except (subprocess.TimeoutExpired, OSError) as e:
        return False, f"gh 调用失败: {e}"

    if r.returncode != 0:
        return False, f"创建 Issue 失败: {(r.stderr or r.text)[:200]}"

    url = (r.stdout or "").strip().splitlines()[-1] if r.stdout else ""
    if url.startswith("http"):
        with database.session_scope() as db:
            fb = db.get(models.Feedback, feedback_id)
            if fb:
                fb.pushed_issue_url = url
                db.flush()
        return True, f"已推送: {url}"
    return True, "已创建（未取到 URL）"