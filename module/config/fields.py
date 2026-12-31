from copy import deepcopy
from typing import Any

from pydantic import BaseModel

_MISSING = object()


def _resolve(model: BaseModel, key: str) -> tuple[Any, str]:
    *parents, name = key.split(".")
    target: Any = model
    for parent in parents:
        target = getattr(target, parent, _MISSING)
        if target is _MISSING:
            return _MISSING, name
    return target, name


def get_field(model: BaseModel, key: str, default: Any = None) -> Any:
    target, name = _resolve(model, key)
    if target is _MISSING:
        return default
    value = getattr(target, name, _MISSING)
    return default if value is _MISSING else value


def set_field(model: BaseModel, key: str, value: Any) -> bool:
    """按点号路径写入字段，返回值是否真的变了；校验失败时抛 ValidationError 且不改动原值。"""
    target, name = _resolve(model, key)
    if not isinstance(target, BaseModel) or name not in type(target).model_fields:
        raise AttributeError(f"{type(model).__name__} has no nested field {key!r}")
    if not target.model_config.get("validate_assignment"):
        raise TypeError(f"{type(target).__name__} must set validate_assignment=True")
    # after 校验器可能先原地修改列表再拒绝赋值，失败后恢复字段也无法修复外部引用。
    candidate = target.model_copy(deep=True)
    setattr(candidate, name, deepcopy(value))
    changed = getattr(candidate, name) != getattr(target, name)
    target.__setstate__(candidate.__getstate__())
    return changed
