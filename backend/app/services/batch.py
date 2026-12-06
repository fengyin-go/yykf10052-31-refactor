"""批量签章领域服务：字段、状态和动作沿用基类，成员续办统一走签名登记事务内核。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.signing import (
    LEDGER_KIND,
    LEDGER_REGISTERED,
    LEDGER_REJECTED,
    LEDGER_WITHDRAWN,
    SigningHookError,
    member_ledger_key,
    register_signing,
)
from app.store import store

# 成员在待办中的终态与核对记录类型对应。
MEMBER_DONE = "已登记"
MEMBER_WITHDRAWN = "已撤回"
MEMBER_RETURNED = "缺项退回"
MEMBER_PENDING = "待续办"


class BatchService(BaseModuleService):
    MODULE = "batch"
    ENTITY = "批量签章"
    OPERATION_TERM = "批次确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["批次编号", "任务数量", "完成条数", "开始时间", "负责人", "附注"]
    REQUIRED_FIELDS = ["批次编号", "任务数量", "完成条数"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"批次确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    # ---- 批量签章待办（统一写法，续交同一个签名登记） ----

    def submit_members(
        self,
        batch_no: str,
        members: list[dict[str, Any]],
        *,
        request_list_fields: list[str],
        request_required_fields: list[str],
        request_status_order: list[str],
    ) -> dict[str, Any]:
        """用原批次号续交成员：每个成员经同一签名登记内核续办同一个登记。

        回包中断后的重试凭事务核对记录辨明实际写成、已撤回与缺字段退回的成员，
        已成功登记的结果不会写第二次。
        """
        batch = self._ensure_batch_todo(batch_no, members)
        results = []
        for member_payload in members:
            member = str(member_payload.get("成员") or "").strip()
            values = member_payload.get("values", {})
            result = self._submit_one(
                batch_no,
                member,
                values,
                list_fields=request_list_fields,
                required_fields=request_required_fields,
                status_order=request_status_order,
            )
            results.append(result)
        self._sync_todo(batch_no)
        return {"批次编号": batch_no, "batch": batch, "results": results}

    def _submit_one(
        self,
        batch_no: str,
        member: str,
        values: dict[str, Any],
        *,
        list_fields,
        required_fields,
        status_order,
    ) -> dict[str, Any]:
        if not member:
            return {"成员": member, "outcome": MEMBER_RETURNED,
                    "missing": ["成员"], "entry": None}
        ledger_key = member_ledger_key(batch_no, member)
        # 被批次负责人撤回的成员不得重放（撤回优先于此前的已登记状态）。
        withdrawn = store.ledger_by_key(
            LEDGER_KIND, f"{ledger_key}:{LEDGER_WITHDRAWN}"
        )
        if withdrawn:
            return {"成员": member, "outcome": MEMBER_WITHDRAWN,
                    "missing": [], "entry": None, "ledger": withdrawn}
        # 已成功登记的成员：同一笔批量重放不能把登记结果写第二次。
        registered = store.ledger_by_key(LEDGER_KIND, ledger_key)
        if registered and registered.get("type") == LEDGER_REGISTERED:
            return {
                "成员": member,
                "outcome": MEMBER_DONE,
                "missing": [],
                "entry": registered.get("entry"),
                "ledger": {**registered, "replayed": True},
                "replayed": True,
            }
        try:
            entry, missing, ledger = register_signing(
                values,
                list_fields=list_fields,
                required_fields=required_fields,
                status_order=status_order,
                batch_no=batch_no,
                member=member,
            )
        except SigningHookError as exc:
            return {"成员": member, "outcome": "专项钩子失败",
                    "missing": [], "entry": None, "error": str(exc)}
        if missing:
            return {"成员": member, "outcome": MEMBER_RETURNED,
                    "missing": missing, "entry": None, "ledger": ledger}
        return {
            "成员": member,
            "outcome": MEMBER_DONE,
            "missing": [],
            "entry": entry,
            "ledger": ledger,
            "replayed": bool(ledger.get("replayed")),
        }

    def withdraw_member(self, batch_no: str, member: str) -> dict[str, Any]:
        """批次负责人撤回成员：撤回后该成员不能再被批量重放。"""
        ledger_key = member_ledger_key(batch_no, member)
        existing = store.ledger_by_key(LEDGER_KIND, ledger_key)
        with store.edit(self.MODULE):
            record = store.append_ledger(
                LEDGER_KIND,
                f"{ledger_key}:{LEDGER_WITHDRAWN}",
                {
                    "type": LEDGER_WITHDRAWN,
                    "批次编号": batch_no,
                    "成员": member,
                    "registered_entry_id": existing.get("entry_id") if existing else None,
                    "request_id": existing.get("request_id") if existing else None,
                },
            )
        self._sync_todo(batch_no)
        return {"批次编号": batch_no, "成员": member, "outcome": MEMBER_WITHDRAWN,
                "ledger": record}

    def reconcile_batch(self, batch_no: str) -> dict[str, Any]:
        """回包中断后的事务核对：按核对记录辨明三类成员并保留额度依据。"""
        records = store.ledger_rows(LEDGER_KIND, prefix=batch_no + ":")
        members: dict[str, dict[str, Any]] = {}
        for record in records:
            member = record.get("成员")
            if member is None:
                continue
            rtype = record.get("type")
            if rtype == LEDGER_REGISTERED:
                members[member] = {
                    "成员": member,
                    "outcome": MEMBER_DONE,
                    "entry_id": record.get("entry_id"),
                    "请求编号": record.get("request_id"),
                    "额度依据": record.get("quota_basis"),
                    "missing": [],
                }
            elif rtype == LEDGER_WITHDRAWN:
                current = members.get(member)
                members[member] = {
                    "成员": member,
                    "outcome": MEMBER_WITHDRAWN,
                    "entry_id": (current or {}).get("entry_id")
                    or record.get("registered_entry_id"),
                    "请求编号": record.get("request_id"),
                    "额度依据": (current or {}).get("额度依据"),
                    "missing": [],
                }
            elif rtype == LEDGER_REJECTED:
                # 已登记/已撤回的终态优先；仍缺项的成员显示原缺项。
                if member not in members:
                    members[member] = {
                        "成员": member,
                        "outcome": MEMBER_RETURNED,
                        "entry_id": None,
                        "请求编号": record.get("request_id"),
                        "额度依据": None,
                        "missing": list(record.get("missing", [])),
                    }
                else:
                    members[member]["missing"] = list(record.get("missing", []))
        items = sorted(members.values(), key=lambda item: str(item["成员"]))
        return {
            "批次编号": batch_no,
            "batch": self._find_todo(batch_no),
            "members": items,
            "统计": {
                MEMBER_DONE: sum(1 for item in items if item["outcome"] == MEMBER_DONE),
                MEMBER_WITHDRAWN: sum(
                    1 for item in items if item["outcome"] == MEMBER_WITHDRAWN
                ),
                MEMBER_RETURNED: sum(
                    1 for item in items if item["outcome"] == MEMBER_RETURNED
                ),
                MEMBER_PENDING: sum(
                    1 for item in items if item["outcome"] == MEMBER_PENDING
                ),
            },
        }

    # ---- 待办持久化与同步 ----

    def _find_todo(self, batch_no: str) -> dict[str, Any] | None:
        return next(
            (row for row in store.rows(self.MODULE) if row.get("批次编号") == batch_no),
            None,
        )

    def _ensure_batch_todo(
        self, batch_no: str, members: list[dict[str, Any]]
    ) -> dict[str, Any]:
        with store.edit(self.MODULE):
            todo = self._find_todo(batch_no)
            if todo is None:
                rows = store.rows(self.MODULE)
                todo = {
                    "id": max((int(row.get("id", 0)) for row in rows), default=0) + 1,
                    "批次编号": batch_no,
                    "任务数量": len(members),
                    "完成条数": 0,
                    "开始时间": members[0].get("开始时间", "") if members else "",
                    "负责人": members[0].get("负责人", "") if members else "",
                    "附注": "",
                    "status": self.STATUS_ORDER[0],
                    "pending": True,
                    "abnormal": False,
                }
                rows.append(todo)
            return dict(todo)

    def _sync_todo(self, batch_no: str) -> dict[str, Any] | None:
        """把签名登记的成功状态同步到批量签章待办（同批次只统计实际写成的成员）。"""
        with store.edit(self.MODULE):
            todo = self._find_todo(batch_no)
            if todo is None:
                return None
            records = store.ledger_rows(
                LEDGER_KIND, prefix=member_ledger_key(batch_no, "")
            )
            registered = {
                record.get("成员")
                for record in records
                if record.get("type") == LEDGER_REGISTERED
            }
            withdrawn = {
                record.get("成员")
                for record in records
                if record.get("type") == LEDGER_WITHDRAWN
            }
            returned = {
                record.get("成员")
                for record in records
                if record.get("type") == LEDGER_REJECTED
            }
            done = registered - withdrawn
            # 撤回是批次负责人主动作出的终态；只有当前仍处于缺项退回态的成员才让待办挂起。
            # 任务数量在首批续交时确定，撤回不改变任务数，未完成名额仍保留为待办。
            unresolved = returned - registered - withdrawn
            todo["完成条数"] = len(done)
            todo["pending"] = bool(unresolved) or len(done) < int(
                todo.get("任务数量", 0)
            )
            return dict(todo)
