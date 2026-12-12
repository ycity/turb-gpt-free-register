# -*- coding: utf-8 -*-
"""订阅成功后给导入的账号换绑 2FA 的测试。

背景（2026-12-07）：买来的席位号（import-seat 导入）卖家同时握着邮箱、密码和
2FA 密钥。导入预热会在测出单席位时自动换绑一次，但 #341/#342/#353 是手工补跑的，
没走预热那一步，库里仍是卖家的密钥。用户定的规矩：这类号订阅成功后必须换绑
2FA；系统自己注册的 outlook 号不用。

需求：
  - 只挑 import-seat 导入、已付费、没换绑过、过了等待期的号
  - 一拍最多换一个；别人正在换、或首次设置 2FA 排着队时让路
  - 失败按 15 分钟 × 已试次数退避，到上限就停，等人工
  - 总开关可关；调度线程每拍在 run_once 之后触发

订阅成功后补开 2FA（2026-12-12）：候选筛选不看 2FA，注册时没开成 2FA 的号照样会被
订掉（#280）。已付费、过了等待期还没有密钥的号，由同一个调度线程排队补开——走
「开启2FA」按钮那条后台队列，结果经 future 的回调记回来；等待期 / 重试 / 退避 /
跳过名单沿用换绑那一套。
"""
from __future__ import annotations

import contextlib
import datetime
import inspect
import json
import sys
import threading
import time
import unittest
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core import auto_subscribe_scheduler as sched  # noqa: E402
from core import totp_rotate_service  # noqa: E402

ROTATE_KEY = "AUTO_SUBSCRIBE_ROTATE_2FA_AFTER_SUB"
DELAY_KEY = "AUTO_SUBSCRIBE_ROTATE_2FA_DELAY_MIN"
MAX_KEY = "AUTO_SUBSCRIBE_ROTATE_2FA_MAX_ATTEMPTS"
SKIP_KEY = "AUTO_SUBSCRIBE_ROTATE_2FA_SKIP_IDS"
SETUP_KEY = "AUTO_SUBSCRIBE_SETUP_2FA_AFTER_SUB"


class _Meta:
    """storage_meta 内存替身：get/set_meta 都走这里。"""

    def __init__(self):
        self.data = {}

    def get(self, key, default=None):
        return self.data.get(key, default)

    def set(self, key, value):
        self.data[key] = value


def _patch_meta(meta: _Meta):
    @contextlib.contextmanager
    def _ctx():
        with patch("core.db.get_meta",
                   side_effect=lambda k: meta.get(k)), \
             patch("core.db.set_meta",
                   side_effect=lambda k, v: meta.set(k, v)):
            yield

    return _ctx()


def _ago(now: float, minutes: float) -> str:
    """库里 paid_at 的形态：不带时区的 UTC。"""
    stamp = datetime.datetime.fromtimestamp(now, datetime.timezone.utc) - datetime.timedelta(minutes=minutes)
    return stamp.strftime("%Y-%m-%dT%H:%M:%S")


def _cfg(overrides: dict):
    return lambda name, default: overrides.get(name, default)


def _acc(aid: int, *, paid: str | None = None, imported: bool = True,
         rotated: bool = False, trigger: str | None = None,
         setup_status: str | None = None, extra_is_str: bool = True,
         secret: str | None = None, live_status: str | None = None) -> dict:
    extra = {"imported_seat": True} if imported else {}
    if secret is not None:
        rotated, trigger, setup_status = True, trigger or "registration_auto", setup_status or "success"
    return {
        "id": aid,
        "email": "user%d@example.com" % aid,
        "extra_json": json.dumps(extra) if extra_is_str else extra,
        "paid_at": paid,
        "totp_secret": secret or "",
        "totp_setup_ok": rotated,
        "totp_setup_status": setup_status if setup_status is not None else ("success" if rotated else None),
        "totp_setup_trigger": trigger if trigger is not None else ("rotate:seat_import" if rotated else None),
        "access_token": "token%d" % aid,
        "proxy_used": "",
        "live_check_status": live_status,
        "live_check_error": "account_deactivated" if live_status == "deactivated" else None,
    }


class DueTest(unittest.TestCase):
    def test_only_imported_paid_unrotated_after_delay(self):
        now = time.time()
        rows = [
            _acc(1, paid=_ago(now, 20)),                               # 该换
            _acc(2, paid=_ago(now, 2)),                                # 刚付费，还在等待期
            _acc(3, paid=_ago(now, 20), imported=False),               # 系统自己注册的号
            _acc(4, paid=_ago(now, 20), rotated=True),                 # 导入预热时已换绑
            _acc(5, paid=None),                                        # 还没订阅
            _acc(6, paid=_ago(now, 20), rotated=True, trigger="registration_auto"),  # 设置过但没换绑过
        ]
        with patch("core.db.list_accounts", return_value=rows), \
             patch.object(sched, "_cfg", _cfg({})):
            ids = [a["id"] for a in sched.rotate_2fa_due(now)]
        self.assertEqual(ids, [1, 6])

    def test_extra_json_as_dict_is_accepted(self):
        now = time.time()
        rows = [_acc(1, paid=_ago(now, 20), extra_is_str=False),
                dict(_acc(2, paid=_ago(now, 20)), extra_json="not json")]
        with patch("core.db.list_accounts", return_value=rows), \
             patch.object(sched, "_cfg", _cfg({})):
            ids = [a["id"] for a in sched.rotate_2fa_due(now)]
        self.assertEqual(ids, [1])

    def test_paid_at_with_utc_suffix(self):
        now = time.time()
        stamp = datetime.datetime.fromtimestamp(now, datetime.timezone.utc) - datetime.timedelta(minutes=30)
        rows = [_acc(1, paid=stamp.strftime("%Y-%m-%dT%H:%M:%SZ"))]
        with patch("core.db.list_accounts", return_value=rows), \
             patch.object(sched, "_cfg", _cfg({})):
            self.assertEqual(len(sched.rotate_2fa_due(now)), 1)

    def test_oldest_payment_first(self):
        now = time.time()
        rows = [_acc(9, paid=_ago(now, 12)), _acc(3, paid=_ago(now, 40)), _acc(5, paid=_ago(now, 25))]
        with patch("core.db.list_accounts", return_value=rows), \
             patch.object(sched, "_cfg", _cfg({})):
            ids = [a["id"] for a in sched.rotate_2fa_due(now)]
        self.assertEqual(ids, [3, 5, 9])

    def test_delay_setting_is_honoured(self):
        now = time.time()
        rows = [_acc(1, paid=_ago(now, 1))]
        with patch("core.db.list_accounts", return_value=rows), \
             patch.object(sched, "_cfg", _cfg({DELAY_KEY: 0})):
            self.assertEqual(len(sched.rotate_2fa_due(now)), 1)

    def test_skip_ids_are_excluded(self):
        """跳过名单：想挑时间手工换的号先挡住，名单清掉下一拍就接着换。"""
        now = time.time()
        rows = [_acc(1, paid=_ago(now, 30)), _acc(2, paid=_ago(now, 30)), _acc(3, paid=_ago(now, 30))]
        with patch("core.db.list_accounts", return_value=rows), \
             patch.object(sched, "_cfg", _cfg({SKIP_KEY: " 1, 3，x "})):
            self.assertEqual([a["id"] for a in sched.rotate_2fa_due(now)], [2])
            self.assertEqual(sched._rotate_2fa_skip_ids(), {1, 3})
        with patch("core.db.list_accounts", return_value=rows), \
             patch.object(sched, "_cfg", _cfg({})):
            self.assertEqual([a["id"] for a in sched.rotate_2fa_due(now)], [1, 2, 3])

    def test_list_failure_is_empty_not_raise(self):
        with patch("core.db.list_accounts", side_effect=RuntimeError("db down")), \
             patch.object(sched, "_cfg", _cfg({})):
            self.assertEqual(sched.rotate_2fa_due(time.time()), [])


class RotateOnceTest(unittest.TestCase):
    def _run(self, rows, *, now, overrides=None, rotate=None, running=False):
        meta = _Meta()
        rot = rotate if rotate is not None else {"ok": True, "new_secret": "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"}
        with patch("core.db.list_accounts", return_value=rows), \
             patch.object(sched, "_cfg", _cfg(overrides or {})), _patch_meta(meta), \
             patch("core.totp_rotate_service.is_running", return_value=running), \
             patch("core.totp_rotate_service.rotate_totp_secret", return_value=rot) as mock_rot:
            res = sched.rotate_imported_2fa_once(now)
        return res, meta, mock_rot

    def test_rotates_one_per_call_and_clears_old_state(self):
        now = time.time()
        rows = [_acc(1, paid=_ago(now, 30)), _acc(2, paid=_ago(now, 20))]
        res, meta, mock_rot = self._run(rows, now=now)
        self.assertEqual((res["account_id"], res["ok"]), (1, True))
        mock_rot.assert_called_once_with(1, trigger="seat_sub")
        self.assertEqual(json.loads(meta.get(sched._ROTATE_2FA_KEY)), {})

    def test_failure_backs_off_15min_times_attempts(self):
        now = time.time()
        rows = [_acc(1, paid=_ago(now, 30))]
        fail = {"ok": False, "error": "登录失败：HTTP Error 403"}
        res, meta, mock_rot = self._run(rows, now=now, rotate=fail)
        self.assertFalse(res["ok"])
        self.assertEqual(res["attempt"], 1)
        state = json.loads(meta.get(sched._ROTATE_2FA_KEY))
        self.assertEqual(state["1"]["n"], 1)
        self.assertEqual(mock_rot.call_count, 1)

        # 15 分钟内不再试
        with patch("core.db.list_accounts", return_value=rows), \
             patch.object(sched, "_cfg", _cfg({})), _patch_meta(meta), \
             patch("core.totp_rotate_service.is_running", return_value=False), \
             patch("core.totp_rotate_service.rotate_totp_secret", return_value=fail) as mock_rot2:
            self.assertIsNone(sched.rotate_imported_2fa_once(now + 14 * 60)["account_id"])
            self.assertEqual(mock_rot2.call_count, 0)
            # 满 15 分钟 → 第 2 次；之后要等 30 分钟（到 now + 45 分钟 + 1 秒）
            self.assertEqual(sched.rotate_imported_2fa_once(now + 15 * 60 + 1)["attempt"], 2)
            self.assertIsNone(sched.rotate_imported_2fa_once(now + 45 * 60)["account_id"])
            self.assertEqual(sched.rotate_imported_2fa_once(now + 45 * 60 + 2)["attempt"], 3)

    def test_gives_up_after_max_attempts(self):
        now = time.time()
        rows = [_acc(1, paid=_ago(now, 30))]
        fail = {"ok": False, "error": "x"}
        with patch("core.db.list_accounts", return_value=rows), \
             patch.object(sched, "_cfg", _cfg({MAX_KEY: 2})), _patch_meta(_Meta()), \
             patch("core.totp_rotate_service.is_running", return_value=False), \
             patch("core.totp_rotate_service.rotate_totp_secret", return_value=fail) as mock_rot:
            self.assertEqual(sched.rotate_imported_2fa_once(now)["attempt"], 1)
            self.assertEqual(sched.rotate_imported_2fa_once(now + 16 * 60)["attempt"], 2)
            self.assertIsNone(sched.rotate_imported_2fa_once(now + 5 * 3600)["account_id"])
            self.assertEqual(mock_rot.call_count, 2)

    def test_skips_when_rotation_in_progress_or_setup_queued(self):
        now = time.time()
        rows = [_acc(1, paid=_ago(now, 30))]
        res, _, mock_rot = self._run(rows, now=now, running=True)
        self.assertIsNone(res["account_id"])
        mock_rot.assert_not_called()
        rows = [_acc(1, paid=_ago(now, 30), setup_status="queued")]
        res, _, mock_rot = self._run(rows, now=now)
        self.assertIsNone(res["account_id"])
        mock_rot.assert_not_called()

    def test_switch_off_does_nothing(self):
        now = time.time()
        rows = [_acc(1, paid=_ago(now, 30))]
        res, meta, mock_rot = self._run(rows, now=now, overrides={ROTATE_KEY: False})
        self.assertIsNone(res["account_id"])
        mock_rot.assert_not_called()
        self.assertIsNone(meta.get(sched._ROTATE_2FA_KEY))

    def test_state_from_storage_survives_calls(self):
        """上次失败记在 storage_meta 里，换个进程/线程也认得上次的退避。"""
        now = time.time()
        rows = [_acc(1, paid=_ago(now, 30))]
        meta = _Meta()
        meta.set(sched._ROTATE_2FA_KEY, json.dumps({"1": {"n": 1, "last": now - 60}}))
        with patch("core.db.list_accounts", return_value=rows), \
             patch.object(sched, "_cfg", _cfg({})), _patch_meta(meta), \
             patch("core.totp_rotate_service.is_running", return_value=False), \
             patch("core.totp_rotate_service.rotate_totp_secret", return_value={"ok": True}) as mock_rot:
            self.assertIsNone(sched.rotate_imported_2fa_once(now)["account_id"])
            mock_rot.assert_not_called()


class SetupDueTest(unittest.TestCase):
    """订阅后补开 2FA：哪些号算"该补"。"""

    def test_only_paid_without_secret_after_delay(self):
        now = time.time()
        rows = [
            _acc(1, paid=_ago(now, 20), imported=False),       # 系统注册、付费、没 2FA（#280）→ 补
            _acc(2, paid=_ago(now, 2)),                        # 刚付费，还在等待期
            _acc(3, paid=_ago(now, 20), secret="ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"),  # 已有 2FA
            _acc(4, paid=None, imported=False),                # 还没订阅，不补
            _acc(5, paid=_ago(now, 20), live_status="deactivated"),   # 付费后被停用
            _acc(6, paid=_ago(now, 20), setup_status="failed", imported=False),  # 注册时开失败 → 补
        ]
        with patch("core.db.list_accounts", return_value=rows), \
             patch.object(sched, "_cfg", _cfg({})):
            ids = [a["id"] for a in sched.missing_2fa_due(now)]
        self.assertEqual(ids, [1, 6])

    def test_oldest_payment_first_and_skip_ids(self):
        now = time.time()
        rows = [_acc(9, paid=_ago(now, 12)), _acc(3, paid=_ago(now, 40)), _acc(5, paid=_ago(now, 25))]
        with patch("core.db.list_accounts", return_value=rows), \
             patch.object(sched, "_cfg", _cfg({SKIP_KEY: "3"})):
            self.assertEqual([a["id"] for a in sched.missing_2fa_due(now)], [5, 9])

    def test_delay_setting_is_honoured(self):
        now = time.time()
        rows = [_acc(1, paid=_ago(now, 1))]
        with patch("core.db.list_accounts", return_value=rows), \
             patch.object(sched, "_cfg", _cfg({DELAY_KEY: 0})):
            self.assertEqual(len(sched.missing_2fa_due(now)), 1)

    def test_list_failure_is_empty_not_raise(self):
        with patch("core.db.list_accounts", side_effect=RuntimeError("db down")), \
             patch.object(sched, "_cfg", _cfg({})):
            self.assertEqual(sched.missing_2fa_due(time.time()), [])


class SetupOnceTest(unittest.TestCase):
    def _run(self, rows, *, now, overrides=None, queued=None, active=None, meta=None, finish=None):
        """跑一拍。queued 是 enqueue 的返回值；默认入队成功并返回一个由测试决定结果的 future。

        finish(future, meta) 在替身还生效时调用：2FA 队列的结果就是在这里送回去的。
        """
        meta = meta if meta is not None else _Meta()
        future = Future()
        res = queued if queued is not None else {"accepted": True, "busy": False, "future": future}
        with patch("core.db.list_accounts", return_value=rows), \
             patch.object(sched, "_cfg", _cfg(overrides or {})), _patch_meta(meta), \
             patch("core.twofa_service.enqueue_account_totp_setup", return_value=res) as mock_enq, \
             patch("core.vcc_pay_session.list_active", return_value=active):
            out = sched.setup_missing_2fa_once(now)
            if finish is not None:
                finish(future, meta)
        return out, meta, mock_enq

    @staticmethod
    def _state(meta: _Meta) -> dict:
        return json.loads(meta.get(sched._SETUP_2FA_KEY) or "{}")

    @staticmethod
    def _result(value):
        return lambda future, _meta: future.set_result(value)

    def test_queues_one_per_call_and_success_clears_state(self):
        now = time.time()
        rows = [_acc(1, paid=_ago(now, 30), imported=False), _acc(2, paid=_ago(now, 20), imported=False)]
        rows[0]["proxy_used"] = "http://user:secret@10.0.0.1:8080"
        out, meta, mock_enq = self._run(rows, now=now)
        self.assertEqual((out["ok"], out["account_id"], out["attempt"]), (True, 1, 1))
        mock_enq.assert_called_once_with(
            account_id=1, email="user1@example.com", access_token="token1",
            trigger="sub_auto", proxy="http://user:secret@10.0.0.1:8080")
        self.assertEqual(self._state(meta)["1"], {"n": 1, "last": now, "error": ""})   # 入队先记账

        out, meta, _ = self._run(rows, now=now, finish=self._result({"ok": True, "status": "success"}))
        self.assertEqual(self._state(meta), {})                                     # 成功 → 清掉
        self.assertEqual(sched._LAST_SETUP_2FA["ok"], True)

    def test_queue_failure_backs_off_15min_times_attempts(self):
        now = time.time()
        rows = [_acc(1, paid=_ago(now, 30), imported=False)]
        fail = self._result({"ok": False, "status": "failed", "error": "HTTPError: HTTP Error 403:"})
        out, meta, _ = self._run(rows, now=now, finish=fail)
        state = self._state(meta)
        self.assertEqual(state["1"]["n"], 1)
        self.assertEqual(state["1"]["error"], "HTTPError: HTTP Error 403:")
        self.assertEqual(sched._LAST_SETUP_2FA["ok"], False)

        # 回调按真实时钟记失败时刻（≈ now）：15 分钟内不再试，满 15 分钟 → 第 2 次，之后要等 30 分钟
        out, meta, mock_enq = self._run(rows, now=now + 14 * 60, meta=meta)
        self.assertIsNone(out["account_id"])
        mock_enq.assert_not_called()
        out, meta, _ = self._run(rows, now=now + 15 * 60 + 1, meta=meta, finish=fail)
        self.assertEqual((out["account_id"], out["attempt"]), (1, 2))
        out, meta, mock_enq = self._run(rows, now=now + 29 * 60, meta=meta)
        self.assertIsNone(out["account_id"])
        mock_enq.assert_not_called()
        out, _, _ = self._run(rows, now=now + 30 * 60 + 2, meta=meta)
        self.assertEqual(out["attempt"], 3)

    def test_exception_in_queue_counts_as_failure(self):
        now = time.time()
        rows = [_acc(1, paid=_ago(now, 30), imported=False)]
        _, meta, _ = self._run(rows, now=now, finish=lambda future, _meta: future.set_exception(RuntimeError("boom")))
        rec = self._state(meta)["1"]
        self.assertEqual((rec["n"], rec["error"]), (1, "RuntimeError: boom"))

    def test_cancelled_future_counts_as_failure(self):
        now = time.time()
        rows = [_acc(1, paid=_ago(now, 30), imported=False)]
        out, meta, _ = self._run(rows, now=now, finish=lambda future, _meta: future.cancel())
        self.assertEqual(out["account_id"], 1)
        self.assertEqual(self._state(meta)["1"]["error"], "任务被取消")

    def test_enqueue_rejection_counts_as_failure(self):
        now = time.time()
        rows = [_acc(1, paid=_ago(now, 30), imported=False)]
        out, meta, mock_enq = self._run(
            rows, now=now, queued={"accepted": False, "busy": False, "error": "缺少 access_token"})
        self.assertEqual((out["ok"], out["account_id"], out["error"]), (False, 1, "缺少 access_token"))
        self.assertEqual(self._state(meta)["1"], {"n": 1, "last": now, "error": "缺少 access_token"})
        mock_enq.assert_called_once()

    def test_busy_is_not_a_failure(self):
        now = time.time()
        rows = [_acc(1, paid=_ago(now, 30), imported=False)]
        out, meta, _ = self._run(
            rows, now=now, queued={"accepted": False, "busy": True, "error": "该账号正在设置 2FA"})
        self.assertTrue(out["ok"])
        self.assertEqual(self._state(meta), {})        # 别人刚排上的，不记失败

    def test_skips_queued_running_and_own_pay_session(self):
        now = time.time()
        for status in ("queued", "running"):
            rows = [_acc(1, paid=_ago(now, 30), imported=False, setup_status=status)]
            out, _, mock_enq = self._run(rows, now=now)
            self.assertIsNone(out["account_id"])
            mock_enq.assert_not_called()
        rows = [_acc(1, paid=_ago(now, 30), imported=False)]
        out, _, mock_enq = self._run(rows, now=now, active=SimpleNamespace(account_id=1))
        self.assertIsNone(out["account_id"])           # 自己的支付会话还没结束：别把它的 token 弄失效
        mock_enq.assert_not_called()
        out, _, mock_enq = self._run(rows, now=now, active=SimpleNamespace(account_id=99))
        self.assertEqual(out["account_id"], 1)         # 别的号在付款，不影响

    def test_gives_up_after_max_attempts(self):
        now = time.time()
        rows = [_acc(1, paid=_ago(now, 30), imported=False)]
        fail = self._result({"ok": False, "status": "failed", "error": "x"})
        out, meta, _ = self._run(rows, now=now, overrides={MAX_KEY: 2}, finish=fail)
        self.assertEqual(out["attempt"], 1)
        out, meta, _ = self._run(rows, now=now + 16 * 60, overrides={MAX_KEY: 2}, meta=meta, finish=fail)
        self.assertEqual(out["attempt"], 2)
        out, _, mock_enq = self._run(rows, now=now + 5 * 3600, overrides={MAX_KEY: 2}, meta=meta)
        self.assertIsNone(out["account_id"])
        mock_enq.assert_not_called()
        self.assertEqual(self._state(meta)["1"]["n"], 2)   # status() 的 setup_backoff 里看得到

    def test_switch_off_does_nothing(self):
        now = time.time()
        rows = [_acc(1, paid=_ago(now, 30), imported=False)]
        out, meta, mock_enq = self._run(rows, now=now, overrides={SETUP_KEY: False})
        self.assertIsNone(out["account_id"])
        mock_enq.assert_not_called()
        self.assertIsNone(meta.get(sched._SETUP_2FA_KEY))

    def test_state_from_storage_is_honoured_and_stale_entries_pruned(self):
        """上次失败记在 storage_meta 里，换个进程也认得上次的退避；不用补的号顺手清掉。"""
        now = time.time()
        rows = [_acc(1, paid=_ago(now, 30), imported=False)]
        meta = _Meta()
        meta.set(sched._SETUP_2FA_KEY, json.dumps({"1": {"n": 1, "last": now - 60},
                                                   "9": {"n": 3, "last": now - 60, "error": "x"}}))
        out, meta, mock_enq = self._run(rows, now=now, meta=meta)
        self.assertIsNone(out["account_id"])
        mock_enq.assert_not_called()
        self.assertEqual(self._state(meta), {"1": {"n": 1, "last": now - 60}})   # 9 号已经不用补
        out, _, mock_enq = self._run(rows, now=now + 15 * 60 + 61, meta=meta)
        self.assertEqual((out["account_id"], out["attempt"]), (1, 2))

    def test_stale_callback_does_not_touch_newer_record(self):
        now = time.time()
        rows = [_acc(1, paid=_ago(now, 30), imported=False)]

        def finish(future, meta):
            with sched._SETUP_2FA_LOCK:
                state = sched._setup_2fa_state()
                state["1"] = {"n": 2, "last": now, "error": "second"}
                sched._save_setup_2fa_state(state)
            future.set_result({"ok": True})            # 第 1 次的结果晚到

        _, meta, _ = self._run(rows, now=now, finish=finish)
        self.assertEqual(self._state(meta)["1"]["n"], 2)

    POOL = ["http://u:pw@a.example:1", "http://u:pw@b.example:2", "http://u:pw@c.example:3"]

    def test_retry_after_403_switches_pool_exit_and_rotates(self):
        """上次被出口拦（403）：重试换一个池子出口，账号自己保存的出口不动，按次数轮换。"""
        now = time.time()
        rows = [_acc(1, paid=_ago(now, 30), imported=False)]
        rows[0]["proxy_used"] = self.POOL[0]
        meta = _Meta()
        fail = self._result({"ok": False, "status": "failed", "error": "HTTPError: HTTP Error 403:"})
        from config import proxy as proxy_cfg
        with patch.object(proxy_cfg, "PROXY_POOL", self.POOL):
            _, meta, mock_enq = self._run(rows, now=now, meta=meta, finish=fail)
            self.assertEqual(mock_enq.call_args.kwargs["proxy"], self.POOL[0])      # 第一次用账号自己的出口
            _, meta, mock_enq = self._run(rows, now=now + 16 * 60, meta=meta, finish=fail)
            self.assertEqual(mock_enq.call_args.kwargs["proxy"], self.POOL[1])      # 不再撞被拦的那个
            _, meta, mock_enq = self._run(rows, now=now + 32 * 60, meta=meta, finish=fail)
            self.assertEqual(mock_enq.call_args.kwargs["proxy"], self.POOL[2])      # 再换一个
            _, _, mock_enq = self._run(rows, now=now + 48 * 60, meta=meta)
            self.assertEqual(mock_enq.call_args.kwargs["proxy"], self.POOL[1])      # 池子就这些，回头轮

    def test_retry_keeps_own_exit_when_previous_failure_was_not_403(self):
        now = time.time()
        rows = [_acc(1, paid=_ago(now, 30), imported=False)]
        rows[0]["proxy_used"] = self.POOL[0]
        meta = _Meta()
        meta.set(sched._SETUP_2FA_KEY, json.dumps({"1": {"n": 1, "last": now - 3600, "error": "x"}}))
        from config import proxy as proxy_cfg
        with patch.object(proxy_cfg, "PROXY_POOL", self.POOL):
            _, _, mock_enq = self._run(rows, now=now, meta=meta)
        self.assertEqual(mock_enq.call_args.kwargs["proxy"], self.POOL[0])

    def test_retry_without_alternative_exit_keeps_own_exit(self):
        now = time.time()
        rows = [_acc(1, paid=_ago(now, 30), imported=False)]
        rows[0]["proxy_used"] = self.POOL[0]
        meta = _Meta()
        meta.set(sched._SETUP_2FA_KEY, json.dumps({"1": {"n": 1, "last": now - 3600, "error": "HTTP Error 403"}}))
        from config import proxy as proxy_cfg
        with patch.object(proxy_cfg, "PROXY_POOL", [self.POOL[0]]):
            _, _, mock_enq = self._run(rows, now=now, meta=meta)
        self.assertEqual(mock_enq.call_args.kwargs["proxy"], self.POOL[0])


class TickAndStatusTest(unittest.TestCase):
    def tearDown(self):
        sched._ROTATE_THREAD = None
        sched._LAST_ROTATE = {}
        sched._LAST_SETUP_2FA = {}

    def test_tick_starts_one_thread_and_does_not_overlap(self):
        release = threading.Event()

        def slow():
            release.wait(5)

        with patch.object(sched, "rotate_imported_2fa_once", side_effect=slow), \
             patch.object(sched, "setup_missing_2fa_once") as mock_setup:
            sched.start_rotate_2fa_tick()
            first = sched._ROTATE_THREAD
            self.assertIsNotNone(first)
            self.assertTrue(first.is_alive())
            sched.start_rotate_2fa_tick()
            self.assertIs(sched._ROTATE_THREAD, first)        # 上一拍没结束，不重起
            release.set()
            first.join(5)
            sched.start_rotate_2fa_tick()
            self.assertIsNot(sched._ROTATE_THREAD, first)     # 结束后下一拍可以再起
            for thread in (first, sched._ROTATE_THREAD):
                thread.join(5)
        self.assertEqual(mock_setup.call_count, 2)

    def test_tick_does_not_start_when_disabled(self):
        with patch.object(sched, "_rotate_2fa_enabled", return_value=False), \
             patch.object(sched, "_setup_2fa_enabled", return_value=False), \
             patch.object(sched, "rotate_imported_2fa_once") as mock_once:
            sched.start_rotate_2fa_tick()
            self.assertIsNone(sched._ROTATE_THREAD)            # 都关着就连线程都不起
            mock_once.assert_not_called()

    def test_tick_starts_when_only_setup_enabled(self):
        with patch.object(sched, "_rotate_2fa_enabled", return_value=False), \
             patch.object(sched, "rotate_imported_2fa_once") as mock_rot, \
             patch.object(sched, "setup_missing_2fa_once") as mock_setup:
            sched.start_rotate_2fa_tick()
            thread = sched._ROTATE_THREAD
            self.assertIsNotNone(thread)
            thread.join(5)
        mock_rot.assert_called_once_with()
        mock_setup.assert_called_once_with()                   # 换绑关着也照样查补开

    def test_worker_swallows_exceptions(self):
        with patch.object(sched, "rotate_imported_2fa_once", side_effect=RuntimeError("boom")), \
             patch.object(sched, "setup_missing_2fa_once", side_effect=RuntimeError("boom")):
            sched._rotate_2fa_worker()        # 不抛

    def test_worker_checks_setup_even_if_rotate_raises(self):
        with patch.object(sched, "rotate_imported_2fa_once", side_effect=RuntimeError("boom")), \
             patch.object(sched, "setup_missing_2fa_once") as mock_setup:
            sched._rotate_2fa_worker()
        mock_setup.assert_called_once_with()

    def test_loop_ticks_after_run_once(self):
        src = inspect.getsource(sched._loop)
        self.assertIn("start_rotate_2fa_tick()", src)
        self.assertLess(src.index("run_once()"), src.index("start_rotate_2fa_tick()"))

    def test_status_section_lists_pending_and_backoff(self):
        now = time.time()
        rows = [_acc(1, paid=_ago(now, 30)), _acc(2, paid=_ago(now, 1)), _acc(3, paid=_ago(now, 30), rotated=True)]
        meta = _Meta()
        meta.set(sched._ROTATE_2FA_KEY, json.dumps({"1": {"n": 2, "last": now}}))
        sched._LAST_ROTATE = {"ok": True, "account_id": 7}
        with patch("core.db.list_accounts", return_value=rows), \
             patch.object(sched, "_cfg", _cfg({})), _patch_meta(meta):
            st = sched._rotate_2fa_status()
        self.assertEqual(st["pending"], [1])
        self.assertEqual(st["backoff"], {"1": 2})
        self.assertTrue(st["enabled"])
        self.assertEqual(st["delay_min"], 10.0)
        self.assertEqual(st["max_attempts"], 6)
        self.assertEqual(st["skip_ids"], [])
        self.assertFalse(st["running"])
        self.assertEqual(st["last"], {"ok": True, "account_id": 7})

    def test_status_section_lists_setup_pending_and_backoff(self):
        now = time.time()
        rows = [_acc(1, paid=_ago(now, 30), imported=False),            # 待补开
                _acc(2, paid=_ago(now, 1), imported=False),             # 刚付费
                _acc(3, paid=_ago(now, 30), secret="ABCDEFGHIJKLMNOPQRSTUVWXYZ234567")]
        meta = _Meta()
        meta.set(sched._SETUP_2FA_KEY, json.dumps({"1": {"n": 2, "last": now}, "junk": "x"}))
        sched._LAST_SETUP_2FA = {"ok": False, "account_id": 1}
        with patch("core.db.list_accounts", return_value=rows), \
             patch.object(sched, "_cfg", _cfg({})), _patch_meta(meta):
            st = sched._rotate_2fa_status()
        self.assertTrue(st["setup_enabled"])
        self.assertEqual(st["setup_pending"], [1])
        self.assertEqual(st["setup_backoff"], {"1": 2})
        self.assertEqual(st["setup_last"], {"ok": False, "account_id": 1})

    def test_running_accounts_snapshot(self):
        with totp_rotate_service._lock:
            before = set(totp_rotate_service._running)
            totp_rotate_service._running.add(4242)
        try:
            got = totp_rotate_service.running_accounts()
            self.assertIn(4242, got)
            got.clear()
            self.assertTrue(totp_rotate_service.is_running(4242))   # 改返回值不影响内部状态
        finally:
            with totp_rotate_service._lock:
                totp_rotate_service._running.clear()
                totp_rotate_service._running |= before


class ConfigDefaultTest(unittest.TestCase):
    def test_defaults(self):
        from config import auto_subscribe as cfg
        self.assertIs(cfg.AUTO_SUBSCRIBE_ROTATE_2FA_AFTER_SUB, True)
        self.assertEqual(cfg.AUTO_SUBSCRIBE_ROTATE_2FA_DELAY_MIN, 10)
        self.assertEqual(cfg.AUTO_SUBSCRIBE_ROTATE_2FA_MAX_ATTEMPTS, 6)
        self.assertEqual(cfg.AUTO_SUBSCRIBE_ROTATE_2FA_SKIP_IDS, "")
        self.assertIs(cfg.AUTO_SUBSCRIBE_SETUP_2FA_AFTER_SUB, True)


if __name__ == "__main__":
    unittest.main()
