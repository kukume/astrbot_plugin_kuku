"""读取 _conf_schema.json 中的 command_permissions 并校验指令调用权限。"""

from __future__ import annotations

from typing import Any

from .config import get_config

_VALID_LEVELS = {"member", "admin", "group_admin", "shared_group_admin"}
_GROUP_ADMIN_ROLES = {"admin", "owner", "administrator", "creator"}


def get_command_permission(command_name: str) -> str:
    perms = get_config("command_permissions")
    if not isinstance(perms, dict):
        return "member"
    level = str(perms.get(command_name) or "member").strip().lower()
    return level if level in _VALID_LEVELS else "member"


def _is_bot_admin(event: Any) -> bool:
    checker = getattr(event, "is_admin", None)
    if callable(checker):
        try:
            if checker():
                return True
        except Exception:
            pass
    return str(getattr(event, "role", "") or "").lower() == "admin"


def _is_group_chat(event: Any) -> bool:
    getter = getattr(event, "get_group_id", None)
    if callable(getter):
        try:
            return bool(getter())
        except Exception:
            pass
    private_checker = getattr(event, "is_private_chat", None)
    if callable(private_checker):
        try:
            return not private_checker()
        except Exception:
            pass
    return False


def _is_group_admin(event: Any) -> bool:
    checker = getattr(event, "is_group_admin", None)
    if callable(checker):
        try:
            if checker():
                return True
        except Exception:
            pass
    message_obj = getattr(event, "message_obj", None)
    sender = getattr(message_obj, "sender", None)
    sender_role = str(getattr(sender, "role", "") or "").lower()
    if sender_role in _GROUP_ADMIN_ROLES:
        return True
    raw = getattr(message_obj, "raw_message", None)
    if isinstance(raw, dict):
        raw_sender = raw.get("sender")
        if isinstance(raw_sender, dict):
            if str(raw_sender.get("role") or "").lower() in _GROUP_ADMIN_ROLES:
                return True
    return False


def _is_shared_group_session(context: Any) -> bool:
    get_cfg = getattr(context, "get_config", None)
    if not callable(get_cfg):
        return True
    try:
        cfg = get_cfg()
    except Exception:
        return True
    if not isinstance(cfg, dict):
        return True
    platform_settings = cfg.get("platform_settings")
    if isinstance(platform_settings, dict) and "unique_session" in platform_settings:
        return not bool(platform_settings["unique_session"])
    if "unique_session" in cfg:
        return not bool(cfg["unique_session"])
    return True


def _try_astrbot_filter(event: Any, level: str, context: Any) -> bool | None:
    """运行在真实 AstrBot 内时，优先复用框架自带的 PermissionTypeFilter。"""
    try:
        from astrbot.core.star.filter.permission import PermissionType, PermissionTypeFilter
    except Exception:
        return None
    mapping = {
        "admin": getattr(PermissionType, "ADMIN", None),
        "member": getattr(PermissionType, "MEMBER", None),
        "group_admin": getattr(PermissionType, "GROUP_ADMIN", None),
        "shared_group_admin": getattr(PermissionType, "SHARED_GROUP_ADMIN", None),
    }
    perm_type = mapping.get(level)
    if perm_type is None:
        return None
    try:
        get_cfg = getattr(context, "get_config", None)
        cfg = get_cfg() if callable(get_cfg) else {}
        return bool(PermissionTypeFilter(perm_type).filter(event, cfg))
    except Exception:
        return None


def has_command_permission(event: Any, command_name: str, context: Any = None) -> bool:
    level = get_command_permission(command_name)
    if level == "member":
        return True
    native = _try_astrbot_filter(event, level, context)
    if native is not None:
        return native
    if _is_bot_admin(event):
        return True
    if level == "admin":
        return False
    if not _is_group_chat(event):
        return True
    if level == "group_admin":
        return _is_group_admin(event)
    if level == "shared_group_admin":
        return _is_group_admin(event) if _is_shared_group_session(context) else True
    return True
