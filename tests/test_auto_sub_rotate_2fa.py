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
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core import auto_subscribe_scheduler as sched  # noqa: E402
from core import totp_rotate_service  # noqa: E402

ROTATE_KEY = "AUTO_SUBSCRIBE_ROTATE_2FA_AFTER_SUB"
DELAY_KEY = "AUTO_SUBSCRIBE_ROTATE_2FA_DELAY_MIN"
MAX_KEY = "AUTO_SUBSCRIBE_ROTATE_2FA_MAX_ATTEMPTS"
SKIP_KEY = "AUTO_SUBSCRIBE_ROTATE_2FA_SKIP_IDS"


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
         setup_status: str | None = None, extra_is_str: bool = True) -> dict:
    extra = {"imported_seat": True} if imported else {}
    return {
        "id": aid,
        "email": "user%d@example.com" % aid,
        "extra_json": json.dumps(extra) if extra_is_str else extra,
        "paid_at": paid,
        "totp_setup_ok": rotated,
        "totp_setup_status": setup_status if setup_status is not None else ("success" if rotated else None),
        "totp_setup_trigger": trigger if trigger is not None else ("rotate:seat_import" if rotated else None),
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


class TickAndStatusTest(unittest.TestCase):
    def tearDown(self):
        sched._ROTATE_THREAD = None
        sched._LAST_ROTATE = {}

    def test_tick_starts_one_thread_and_does_not_overlap(self):
        release = threading.Event()

        def slow():
            release.wait(5)

        with patch.object(sched, "rotate_imported_2fa_once", side_effect=slow):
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

    def test_tick_does_not_start_when_disabled(self):
        with patch.object(sched, "_rotate_2fa_enabled", return_value=False), \
             patch.object(sched, "rotate_imported_2fa_once") as mock_once:
            sched.start_rotate_2fa_tick()
            self.assertIsNone(sched._ROTATE_THREAD)            # 关着就连线程都不起
            mock_once.assert_not_called()

    def test_worker_swallows_exceptions(self):
        with patch.object(sched, "rotate_imported_2fa_once", side_effect=RuntimeError("boom")):
            sched._rotate_2fa_worker()        # 不抛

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


if __name__ == "__main__":
    unittest.main()
