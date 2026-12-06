"""签名登记与批量签章续办路由。

收拢后的事务入口：单条签名登记与批量成员续交都落到同一个签名登记内核，
旧的 /api/request、/api/limit 资源入口字段与返回语义保持不变。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter
from pydantic import BaseModel, Field

from app.schemas import ActionResult
from app.services import SERVICES
from app.services.batch import BatchService
from app.services.request import RequestService
from app.services.signing import SigningHookError, register_signing

router = APIRouter(prefix="/api/signing", tags=["签名登记内核"])


class SigningPayload(BaseModel):
    values: dict[str, Any] = Field(default_factory=dict)
    批次编号: str | None = None
    成员: str | None = None


class BatchMember(BaseModel):
    成员: str
    values: dict[str, Any] = Field(default_factory=dict)


class BatchSubmitPayload(BaseModel):
    批次编号: str
    members: list[BatchMember]


class BatchMemberPayload(BaseModel):
    批次编号: str
    成员: str


def _request_service() -> RequestService:
    return SERVICES["request"]


def _batch_service() -> BatchService:
    return SERVICES["batch"]


@router.post("/register", response_model=ActionResult)
def register(payload: SigningPayload) -> ActionResult:
    """统一签名登记入口；带批次/成员时即为该批量签章待办续交同一个登记。"""
    svc = _request_service()
    try:
        entry, missing, _ = register_signing(
            payload.values,
            list_fields=svc.LIST_FIELDS,
            required_fields=svc.REQUIRED_FIELDS,
            status_order=svc.STATUS_ORDER,
            batch_no=payload.批次编号,
            member=payload.成员,
        )
    except SigningHookError as exc:
        return ActionResult(ok=False, message=f"专项处理失败，登记已回滚：{exc}")
    if missing:
        return ActionResult(ok=False, message=f"缺少必填字段：{'、'.join(missing)}")
    return ActionResult(ok=True, message="签名请求已登记", entry=entry)


@router.post("/batch/submit")
def batch_submit(payload: BatchSubmitPayload) -> dict[str, Any]:
    """用原批次号续交成员：成功状态同步到批量签章待办，重放不重复登记。"""
    svc = _request_service()
    return _batch_service().submit_members(
        payload.批次编号,
        [member.model_dump() for member in payload.members],
        request_list_fields=svc.LIST_FIELDS,
        request_required_fields=svc.REQUIRED_FIELDS,
        request_status_order=svc.STATUS_ORDER,
    )


@router.post("/batch/withdraw")
def batch_withdraw(payload: BatchMemberPayload) -> dict[str, Any]:
    """批次负责人撤回成员，撤回后的成员不会被批量重放。"""
    return _batch_service().withdraw_member(payload.批次编号, payload.成员)


@router.get("/batch/{batch_no}/reconcile")
def batch_reconcile(batch_no: str) -> dict[str, Any]:
    """回包中断后的事务核对：辨明实际写成、已撤回与缺字段退回的成员及额度依据。"""
    return _batch_service().reconcile_batch(batch_no)
