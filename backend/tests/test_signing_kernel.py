# 签名登记事务内核与批量签章续办测试
import sys

import pytest

from app.store import store
from app.services import SERVICES
from app.services import signing as signing_kernel
from app.services.batch import (
    BatchService,
    MEMBER_DONE,
    MEMBER_RETURNED,
    MEMBER_WITHDRAWN,
)
from app.services.limit import LimitService
from app.services.request import RequestService
from app.services.signing import (
    LEDGER_KIND,
    LEDGER_REGISTERED,
    LEDGER_WITHDRAWN,
    SigningHookError,
    member_ledger_key,
    register_signing,
)


@pytest.fixture(autouse=True)
def fresh_db(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKBENCH_DB", str(tmp_path / "test.sqlite3"))
    # 构建指向临时库的新 store，并替换所有持有全局 store 的模块引用，
    # 服务类方法在调用时按模块全局名解析，因此实例无需重建。
    import app.store as store_module
    import app.services.base as base_module
    import app.services.signing as signing_module
    import app.services.batch as batch_module
    import app.services.request as request_module
    import app.services.limit as limit_module

    new_store = store_module.Store()
    for module in (
        store_module,
        base_module,
        signing_module,
        batch_module,
        request_module,
        limit_module,
    ):
        monkeypatch.setattr(module, "store", new_store, raising=False)
    # 测试模块顶部的 from app.store import store 也指向新库。
    monkeypatch.setattr(sys.modules[__name__], "store", new_store)
    yield new_store


def _request_values(no, summary="合同摘要", sign_type="CERT-NORMAL"):
    return {
        "请求编号": no,
        "请求摘要": summary,
        "请求时间": "2026-12-06",
        "签名类型": sign_type,
        "负责人": "经办人甲",
        "附注": "",
    }


def _set_quota(value):
    # 额度管理员整理余额：在独立事务里持久化，后续登记事务才能读到新值。
    db_store = globals()["store"]
    with db_store.edit("limit"):
        db_store.rows("limit")[0]["日剩余量"] = str(value)


class TestLegacyRequestEntry:
    def test_legacy_create_returns_same_shape_and_draft(self):
        _set_quota(4)
        svc = RequestService()
        before = len(store.rows("request"))
        entry, missing = svc.create_entry(_request_values("REQU-T1"))
        assert missing == []
        assert entry is not None
        assert entry["status"] == "草稿"
        assert entry["pending"] is True
        assert entry["请求编号"] == "REQU-T1"
        assert len(store.rows("request")) == before + 1
        # 旧口径：额度先读再扣减。
        assert store.rows("limit")[0]["日剩余量"] == "3"
        # 草稿上保留经办人核对时使用的额度依据。
        assert entry["额度依据"]["有效余额"] == 4

    def test_legacy_missing_summary_keeps_response_and_list_unchanged(self):
        svc = RequestService()
        before_rows = list(store.rows("request"))
        values = _request_values("REQU-T2")
        del values["请求摘要"]
        entry, missing = svc.create_entry(values)
        assert entry is None
        assert missing == ["请求摘要"]
        assert store.rows("request") == before_rows

    def test_legacy_quota_exhausted_marks_abnormal(self):
        _set_quota(0)
        svc = RequestService()
        entry, missing = svc.create_entry(_request_values("REQU-T3"))
        assert missing == []
        assert entry["abnormal"] is True
        assert entry["附注"] == "日配额用完"

    def test_legacy_revoked_cert_marks_abnormal(self):
        with store.edit("revoke"):
            store.rows("revoke")[0]["证书编号"] = "CERT-REVOKED"
        svc = RequestService()
        entry, missing = svc.create_entry(
            _request_values("REQU-T4", sign_type="CERT-REVOKED")
        )
        assert missing == []
        assert entry["abnormal"] is True
        assert entry["附注"] == "证书已吊销"

    def test_limit_module_fields_and_semantics_untouched(self):
        limit_svc = LimitService()
        entry, missing = limit_svc.create_entry(
            {"额度编号": "LIMI-X", "日剩余量": "6", "月剩余量": "60"}
        )
        assert missing == []
        assert entry["status"] == "草稿"
        assert entry["日剩余量"] == "6"

    def test_hook_failure_leaves_no_draft(self):
        def boom(_entry):
            raise RuntimeError("专项钩子炸了")

        before = len(store.rows("request"))
        with pytest.raises(SigningHookError):
            register_signing(
                _request_values("REQU-T5"),
                list_fields=RequestService.LIST_FIELDS,
                required_fields=RequestService.REQUIRED_FIELDS,
                status_order=RequestService.STATUS_ORDER,
                hooks=[boom],
            )
        assert len(store.rows("request")) == before
        assert store.ledger_rows(LEDGER_KIND) == []


class TestBatchReplay:
    def _submit(self, batch_no, members):
        svc = RequestService()
        return BatchService().submit_members(
            batch_no,
            members,
            request_list_fields=svc.LIST_FIELDS,
            request_required_fields=svc.REQUIRED_FIELDS,
            request_status_order=svc.STATUS_ORDER,
        )

    def test_full_interrupted_replay_scenario(self):
        # 额度管理员这轮开始前有效余额为 4，之后改为 6。
        _set_quota(4)
        batch_no = "BATC-REPLAY-1"

        # A 受理成功（回包迟到/中断）；C 缺摘要被退回。
        c_values = _request_values("REQU-C", summary="")
        outcome = self._submit(batch_no, [
            {"成员": "A", "values": _request_values("REQU-A")},
            {"成员": "C", "values": c_values},
        ])
        results = {item["成员"]: item for item in outcome["results"]}
        assert results["A"]["outcome"] == MEMBER_DONE
        assert results["C"]["outcome"] == MEMBER_RETURNED
        assert results["C"]["missing"] == ["请求摘要"]

        # A 实际只写成一条请求；C 未进请求列表。
        request_rows = store.rows("request")
        assert sum(1 for row in request_rows if row["请求编号"] == "REQU-A") == 1
        assert all(row["请求编号"] != "REQU-C" for row in request_rows)

        # 批次负责人撤回 B。
        withdraw = BatchService().withdraw_member(batch_no, "B")
        assert withdraw["outcome"] == MEMBER_WITHDRAWN

        # 额度管理员把有效余额由 4 整理为 6（A 当时取值仍是 4）。
        _set_quota(6)

        # 用原批次号续交：A、B、C 一起重放（C 仍缺摘要）。
        replay = self._submit(batch_no, [
            {"成员": "A", "values": _request_values("REQU-A")},
            {"成员": "B", "values": _request_values("REQU-B")},
            {"成员": "C", "values": c_values},
        ])
        replay_map = {item["成员"]: item for item in replay["results"]}
        assert replay_map["A"]["replayed"] is True
        assert replay_map["A"]["outcome"] == MEMBER_DONE
        assert replay_map["B"]["outcome"] == MEMBER_WITHDRAWN
        assert replay_map["C"]["outcome"] == MEMBER_RETURNED
        assert replay_map["C"]["missing"] == ["请求摘要"]

        # A 只有一条实际请求，B 不得重放成请求。
        request_rows = store.rows("request")
        assert sum(1 for row in request_rows if row["请求编号"] == "REQU-A") == 1
        assert all(row["请求编号"] != "REQU-B" for row in request_rows)

        # 待办同步：只登记了 A，完成条数为 1，仍有待办。
        todo = BatchService()._find_todo(batch_no)
        assert todo["完成条数"] == 1
        assert todo["pending"] is True

        # 事务核对记录辨明三类成员，且保留 A 当时的额度依据（4 而非当前的 6）。
        recon = BatchService().reconcile_batch(batch_no)
        member_map = {item["成员"]: item for item in recon["members"]}
        assert member_map["A"]["outcome"] == MEMBER_DONE
        assert member_map["A"]["额度依据"]["有效余额"] == 4
        assert member_map["B"]["outcome"] == MEMBER_WITHDRAWN
        assert member_map["C"]["outcome"] == MEMBER_RETURNED
        assert member_map["C"]["missing"] == ["请求摘要"]
        assert recon["统计"][MEMBER_DONE] == 1
        assert recon["统计"][MEMBER_WITHDRAWN] == 1
        assert recon["统计"][MEMBER_RETURNED] == 1

        # 补齐 C 后按原批次只办 C：采用当前余额 6，A 不重写。
        fixed = self._submit(batch_no, [
            {"成员": "C", "values": _request_values("REQU-C", summary="补齐的摘要")},
        ])
        c_result = fixed["results"][0]
        assert c_result["outcome"] == MEMBER_DONE
        c_ledger = c_result["ledger"]
        assert c_ledger["quota_basis"]["有效余额"] == 6

        # A 仍只有一条，且核对记录里 A 的取值保持 4；C 实际采用 6。
        request_rows = store.rows("request")
        assert sum(1 for row in request_rows if row["请求编号"] == "REQU-A") == 1
        assert sum(1 for row in request_rows if row["请求编号"] == "REQU-C") == 1
        recon2 = BatchService().reconcile_batch(batch_no)
        final_map = {item["成员"]: item for item in recon2["members"]}
        assert final_map["A"]["额度依据"]["有效余额"] == 4
        assert final_map["C"]["outcome"] == MEMBER_DONE
        assert final_map["C"]["额度依据"]["有效余额"] == 6

        # 待办完成条数更新为 2（A、C），B 撤回不计入完成。
        todo = BatchService()._find_todo(batch_no)
        assert todo["完成条数"] == 2

    def test_repeated_replay_does_not_double_write(self):
        _set_quota(4)
        batch_no = "BATC-REPLAY-2"
        svc_batch = BatchService()
        kwargs = dict(
            request_list_fields=RequestService.LIST_FIELDS,
            request_required_fields=RequestService.REQUIRED_FIELDS,
            request_status_order=RequestService.STATUS_ORDER,
        )
        svc_batch.submit_members(
            batch_no, [{"成员": "A", "values": _request_values("REQU-D")}], **kwargs
        )
        svc_batch.submit_members(
            batch_no, [{"成员": "A", "values": _request_values("REQU-D")}], **kwargs
        )
        svc_batch.submit_members(
            batch_no, [{"成员": "A", "values": _request_values("REQU-D")}], **kwargs
        )
        request_rows = store.rows("request")
        assert sum(1 for row in request_rows if row["请求编号"] == "REQU-D") == 1
        registered = store.ledger_rows(
            LEDGER_KIND, prefix=member_ledger_key(batch_no, "A")
        )
        assert sum(1 for row in registered if row["type"] == LEDGER_REGISTERED) == 1

    def test_withdraw_after_register_keeps_request_but_blocks_replay(self):
        _set_quota(4)
        batch_no = "BATC-REPLAY-3"
        svc_batch = BatchService()
        kwargs = dict(
            request_list_fields=RequestService.LIST_FIELDS,
            request_required_fields=RequestService.REQUIRED_FIELDS,
            request_status_order=RequestService.STATUS_ORDER,
        )
        svc_batch.submit_members(
            batch_no, [{"成员": "A", "values": _request_values("REQU-E")}], **kwargs
        )
        svc_batch.withdraw_member(batch_no, "A")
        replay = svc_batch.submit_members(
            batch_no, [{"成员": "A", "values": _request_values("REQU-E")}], **kwargs
        )
        assert replay["results"][0]["outcome"] == MEMBER_WITHDRAWN
        request_rows = store.rows("request")
        assert sum(1 for row in request_rows if row["请求编号"] == "REQU-E") == 1
        recon = svc_batch.reconcile_batch(batch_no)
        assert recon["members"][0]["outcome"] == MEMBER_WITHDRAWN
        assert recon["members"][0]["entry_id"] is not None

    def test_hook_failure_in_batch_rolls_back_member(self):
        def boom(_entry):
            raise RuntimeError("专项钩子炸了")

        svc = RequestService()
        # 直接调用内核验证批量路径的回滚；服务层捕获后该成员不算登记。
        with pytest.raises(SigningHookError):
            register_signing(
                _request_values("REQU-F"),
                list_fields=svc.LIST_FIELDS,
                required_fields=svc.REQUIRED_FIELDS,
                status_order=svc.STATUS_ORDER,
                batch_no="BATC-REPLAY-4",
                member="A",
                hooks=[boom],
            )
        assert all(row["请求编号"] != "REQU-F" for row in store.rows("request"))
        assert store.ledger_rows(LEDGER_KIND, prefix="BATC-REPLAY-4:") == []
        # 撤回记录仍可写入，不受失败回滚影响。
        result = BatchService().withdraw_member("BATC-REPLAY-4", "A")
        assert result["ledger"]["type"] == LEDGER_WITHDRAWN
