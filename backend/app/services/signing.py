"""签名请求登记的事务内核。

收拢签名请求登记的统一事务入口，所有签名登记（原签名登记入口与批量签章续办入口）
都经由 ``register_signing`` 完成，共用同一套：

* 必填校验（缺项不写草稿，返回字段与旧入口保持一致）；
* 额度读取（先追加草稿，再读取并扣减日剩余量，同时留下当时取值的快照）；
* 专项处理边界（吊销证书等专项钩子，钩子失败整体回滚，不得留下草稿）；
* 事务核对记录（同事务写入 ledger，重放凭它辨明实际写成、已撤回与因缺字段退回的成员）。

旧入口的字段、返回语义与保存口径不在本文件里改动，由各领域服务按原样委托。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Callable

from app.store import store

REQUEST_MODULE = "request"
LIMIT_MODULE = "limit"
LEDGER_KIND = "signing"
LEDGER_REGISTERED = "registered"
LEDGER_REJECTED = "rejected-missing"
LEDGER_WITHDRAWN = "withdrawn"


class SigningHookError(RuntimeError):
    """专项处理钩子失败：登记事务必须整体回滚，不得留下草稿。"""


def required_missing(values: dict[str, Any], required_fields: list[str]) -> list[str]:
    """共用必填校验，口径与基类登记保持一致（空串或纯空白视为缺项）。"""
    return [
        field for field in required_fields
        if not str(values.get(field) or "").strip()
    ]


def _to_int(value: Any) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def read_quota_basis() -> dict[str, Any]:
    """读取额度管理当前有效余额并留下快照，供经办人核对时引用。

    与旧登记行为一致：取第一条额度记录的「日剩余量」；非数值余额按 0 处理。
    """
    rows = store.rows(LIMIT_MODULE)
    if not rows:
        return {"额度编号": None, "日剩余量": None, "有效余额": 0, "可签章": False}
    row = rows[0]
    remaining = _to_int(row.get("日剩余量"))
    return {
        "额度编号": row.get("额度编号"),
        "日剩余量": row.get("日剩余量"),
        "有效余额": 0 if remaining is None else remaining,
        "可签章": (remaining or 0) > 0,
    }


def _apply_quota(entry: dict[str, Any]) -> dict[str, Any]:
    """先追加草稿后执行的额度处理，完整保留旧登记的保存口径。"""
    basis = read_quota_basis()
    rows = store.rows(LIMIT_MODULE)
    if not rows:
        entry["abnormal"] = True
        entry["附注"] = "日配额用完"
        return basis
    row = rows[0]
    remaining = _to_int(row.get("日剩余量", "0")) or 0
    if remaining <= 0:
        entry["abnormal"] = True
        entry["附注"] = "日配额用完"
        return basis
    row["日剩余量"] = str(remaining - 1)
    # 额度管理是签名登记事务的联动模块，显式登记后随同一事务提交。
    store.persist_with(LIMIT_MODULE, rows)
    entry["额度依据"] = {**basis, "扣减后余额": remaining - 1}
    return basis


def default_revocation_hook(entry: dict[str, Any]) -> None:
    """吊销证书专项处理：命中吊销则沿用旧口径标记异常，不抛错。"""
    cert_id = entry.get("签名类型", "")
    for row in store.rows("revoke"):
        if row.get("证书编号") == cert_id:
            entry["abnormal"] = True
            entry["附注"] = "证书已吊销"
            return


def member_ledger_key(batch_no: str, member: str) -> str:
    return f"{batch_no}:{member}"


def register_signing(
    values: dict[str, Any],
    *,
    list_fields: list[str],
    required_fields: list[str],
    status_order: list[str],
    batch_no: str | None = None,
    member: str | None = None,
    hooks: list[Callable[[dict[str, Any]], None]] | None = None,
) -> tuple[dict[str, Any] | None, list[str], dict[str, Any]]:
    """统一签名登记事务入口。

    返回 ``(entry, missing, ledger)``：成功时 entry 为新草稿、missing 为空；
    缺必填值时 entry 为 None、missing 为缺项字段，且列表不新增记录；
    专项钩子抛错时事务整体回滚，调用方收到 :class:`SigningHookError`。
    """
    ledger_key = None
    if batch_no is not None and member is not None:
        ledger_key = member_ledger_key(batch_no, member)
        existed = store.ledger_by_key(LEDGER_KIND, ledger_key)
        if existed is not None:
            # 同一笔批量重放：已写成、已撤回、已退回都凭核对记录短路，绝不写第二次。
            replay = dict(existed)
            replay["replayed"] = True
            return replay.get("entry"), list(replay.get("missing", [])), replay

    with store.edit(REQUEST_MODULE):
        return _register_signing(
            values,
            list_fields=list_fields,
            required_fields=required_fields,
            status_order=status_order,
            batch_no=batch_no,
            member=member,
            ledger_key=ledger_key,
            hooks=list(hooks or [default_revocation_hook]),
        )


def _register_signing(
    values,
    *,
    list_fields,
    required_fields,
    status_order,
    batch_no,
    member,
    ledger_key,
    hooks,
):
    missing = required_missing(values, required_fields)
    if missing:
        record = None
        if ledger_key is not None:
            # 同一成员的退回记录保持单条：重试/补齐前都显示最近一次的原缺项。
            record = store.upsert_ledger(
                LEDGER_KIND,
                f"{ledger_key}:{LEDGER_REJECTED}",
                {
                    "type": LEDGER_REJECTED,
                    "批次编号": batch_no,
                    "成员": member,
                    "missing": missing,
                    "entry": None,
                    "request_id": values.get("请求编号"),
                    "created_at": datetime.now().isoformat(timespec="seconds"),
                },
            )
        return None, missing, record or {}

    rows = store.rows(REQUEST_MODULE)
    entry: dict[str, Any] = {
        "id": max((int(row.get("id", 0)) for row in rows), default=0) + 1
    }
    entry.update({field: values.get(field) for field in list_fields})
    entry["status"] = status_order[0]
    entry["pending"] = True
    entry["abnormal"] = False
    rows.append(entry)

    # 旧口径：先追加草稿，再读额度管理。
    quota_basis = _apply_quota(entry)

    # 专项处理边界：任一钩子失败都包装成登记错误，由事务回滚，草稿与核对记录都不会留下。
    for hook in hooks:
        try:
            hook(entry)
        except SigningHookError:
            raise
        except Exception as exc:  # noqa: BLE001 - 专项边界统一转换为可回滚的登记错误
            raise SigningHookError(str(exc)) from exc

    record = {
        "type": LEDGER_REGISTERED,
        "批次编号": batch_no,
        "成员": member,
        "entry_id": entry["id"],
        "request_id": entry.get("请求编号"),
        "entry": entry,
        "missing": [],
        "quota_basis": quota_basis,
        "created_at": datetime.now().isoformat(timespec="seconds"),
    }
    if ledger_key is not None:
        record = store.append_ledger(LEDGER_KIND, ledger_key, record)
    else:
        record = store.append_ledger(
            LEDGER_KIND,
            f"direct:{entry['id']}",
            {**record, "批次编号": None, "成员": None},
        )
    return entry, [], record
