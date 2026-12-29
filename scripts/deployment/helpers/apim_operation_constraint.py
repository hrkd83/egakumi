"""照合済みの操作IDから制約を取得する部品を、Azure用XMLへ展開する。"""
from __future__ import annotations

from .apim_audit import CORE_API_OPERATION_CONSTRAINT_MARKER, render_audit_policy
from .paths import REPOSITORY


OPERATION_CONSTRAINT_FRAGMENT_ID = "core-api-operation-constraint"
_DIRECTORY = REPOSITORY / "apps/api-gateway/policies/fragments/request" / OPERATION_CONSTRAINT_FRAGMENT_ID


def render_operation_constraint_fragment() -> str:
    """同名XMLとC#を、説明コメントを含む一つのフラグメントへ展開する。"""
    template = (_DIRECTORY / (OPERATION_CONSTRAINT_FRAGMENT_ID + ".xml")).read_text(encoding="utf-8")
    if template.count(CORE_API_OPERATION_CONSTRAINT_MARKER) != 1:
        raise ValueError("Operation constraint needs one direct C# source insertion point")
    return render_audit_policy(template)
