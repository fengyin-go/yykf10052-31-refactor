"""签名请求领域服务：登记事务统一委托签名内核，字段、状态和返回口径保持原样。"""
from __future__ import annotations

from app.services.base import BaseModuleService
from app.services.signing import SigningHookError, register_signing


class RequestService(BaseModuleService):
    MODULE = "request"
    ENTITY = "签名请求"
    OPERATION_TERM = "请求确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["请求编号", "请求摘要", "请求时间", "签名类型", "负责人", "附注"]
    REQUIRED_FIELDS = ["请求编号", "请求摘要", "请求时间"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"请求确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def create_entry(self, values):
        """旧签名登记入口：经统一事务内核登记，返回 (entry, missing) 口径不变。"""
        try:
            entry, missing, _ = register_signing(
                values,
                list_fields=self.LIST_FIELDS,
                required_fields=self.REQUIRED_FIELDS,
                status_order=self.STATUS_ORDER,
            )
        except SigningHookError:
            raise
        return entry, missing
