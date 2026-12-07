# -*- coding: utf-8 -*-
"""Team 席位列 + 首月免费（结账价格为 0）检测测试。

需求：
  1. 席位探测时同时检查 checkout 支付价格是不是 0，为 0 则标识为首月免费
     （首月最多 5 席免费体验资格）；读不到价格时不能误标为 0。
  2. 账号表格新增独立「Team席位」列，把「1席/2席」和「首月免费」统一放进该列。
"""
from __future__ import annotations

import json
import re
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core import db, seat_warmup_service, single_seat  # noqa: E402

HTML = (ROOT / "webui" / "templates" / "index.html").read_text(encoding="utf-8")
APP = (ROOT / "webui" / "app.py").read_text(encoding="utf-8")
DB_SRC = (ROOT / "core" / "db.py").read_text(encoding="utf-8")


class PriceParserTest(unittest.TestCase):
    def test_minor_units_zero_marks_free_trial(self):
        detail = {
            "business_minimum_seats": 2,
            "billing_details": {"country": "US", "currency": "USD"},
            "checkout_state": {
                "currency": "usd",
                "total": {
                    "subtotal": {"minorUnitsAmount": 5000, "amount": None},
                    "discount": {"minorUnitsAmount": 5000, "amount": None},
                    "total": {"minorUnitsAmount": 0, "amount": None},
                },
            },
        }
        got = single_seat.parse_checkout_pricing(detail)
        self.assertTrue(got["free_trial"])
        self.assertEqual(got["checkout_total_minor"], 0)
        self.assertEqual(got["checkout_total_amount"], 0.0)
        self.assertEqual(got["checkout_subtotal_minor"], 5000)
        self.assertEqual(got["checkout_subtotal_amount"], 50.0)
        self.assertEqual(got["checkout_discount_minor"], 5000)
        self.assertEqual(got["checkout_discount_amount"], 50.0)
        self.assertEqual(got["checkout_discount_pct"], 100.0)
        self.assertEqual(got["checkout_currency"], "USD")

    def test_minor_units_positive_is_not_free(self):
        detail = {
            "business_minimum_seats": 1,
            "checkout_state": {
                "currency": "sgd",
                "total": {
                    "subtotal": {"minorUnitsAmount": 6976, "amount": None},
                    "discount": {"minorUnitsAmount": 0, "amount": None},
                    "total": {"minorUnitsAmount": 6976, "amount": None},
                },
            },
        }
        got = single_seat.parse_checkout_pricing(detail)
        self.assertFalse(got["free_trial"])
        self.assertEqual(got["checkout_total_minor"], 6976)
        self.assertEqual(got["checkout_total_amount"], 69.76)
        self.assertEqual(got["checkout_subtotal_minor"], 6976)
        self.assertEqual(got["checkout_discount_minor"], 0)
        self.assertEqual(got["checkout_discount_pct"], 0.0)
        self.assertEqual(got["checkout_currency"], "SGD")

    def test_partial_discount_calculated_from_subtotal_and_discount(self):
        detail_pos = {
            "business_minimum_seats": 2,
            "checkout_state": {
                "currency": "usd",
                "total": {
                    "subtotal": {"minorUnitsAmount": 6400, "amount": None},
                    "discount": {"minorUnitsAmount": 3200, "amount": None},
                    "total": {"minorUnitsAmount": 3200, "amount": None},
                },
            },
        }
        got = single_seat.parse_checkout_pricing(detail_pos)
        self.assertFalse(got["free_trial"])
        self.assertEqual(got["checkout_subtotal_amount"], 64.0)
        self.assertEqual(got["checkout_discount_amount"], 32.0)
        self.assertEqual(got["checkout_total_amount"], 32.0)
        self.assertEqual(got["checkout_discount_pct"], 50.0)

        # 负数 discount 也应按绝对值计算
        detail_neg = {
            "checkout_state": {
                "currency": "usd",
                "total": {
                    "subtotal": {"minorUnitsAmount": 6400, "amount": None},
                    "discount": {"minorUnitsAmount": -1280, "amount": None},
                    "total": {"minorUnitsAmount": 5120, "amount": None},
                },
            },
        }
        got2 = single_seat.parse_checkout_pricing(detail_neg)
        self.assertFalse(got2["free_trial"])
        self.assertEqual(got2["checkout_discount_minor"], 1280)
        self.assertEqual(got2["checkout_discount_pct"], 20.0)

    def test_explicit_percent_off_and_label_from_discount_meta(self):
        detail = {
            "business_minimum_seats": 1,
            "promo_campaign": {
                "id": "cmp_raw_id",
                "displayName": "Team 50% First Month",
                "discount_percentage": 50,
            },
            "checkout_state": {
                "currency": "usd",
                "total": {
                    "subtotal": {"minorUnitsAmount": 3000, "amount": None},
                    "discount": {"minorUnitsAmount": 1500, "amount": None},
                    "total": {"minorUnitsAmount": 1500, "amount": None},
                },
            },
        }
        got = single_seat.parse_checkout_pricing(detail)
        self.assertFalse(got["free_trial"])
        self.assertEqual(got["checkout_discount_pct"], 50.0)
        self.assertEqual(got["checkout_discount_label"], "Team 50% First Month")

    def test_line_item_subtotal_and_nested_discount_amount_fallback(self):
        detail = {
            "checkout_state": {
                "currency": "usd",
                "total": {
                    "total": {"minorUnitsAmount": 3500, "amount": None},
                },
                "discountAmounts": [
                    {
                        "id": "di_999",
                        "amount": {"minorUnitsAmount": 1500, "amount": None},
                        "discount": {"coupon": {"name": "30% Off Promo"}},
                    }
                ],
                "lineItems": [
                    {"subtotal": {"minorUnitsAmount": 5000, "amount": None}},
                ],
            }
        }
        got = single_seat.parse_checkout_pricing(detail)
        self.assertFalse(got["free_trial"])
        self.assertEqual(got["checkout_subtotal_minor"], 5000)
        self.assertEqual(got["checkout_discount_minor"], 1500)
        self.assertEqual(got["checkout_discount_pct"], 30.0)
        self.assertEqual(got["checkout_discount_label"], "30% Off Promo")

    def test_zero_total_always_100_pct_even_with_scheduled_preview(self):
        detail = {
            "scheduled_discount_preview": {"percent_off": 25, "name": "Next Month 25%"},
            "checkout_state": {
                "currency": "usd",
                "total": {
                    "subtotal": {"minorUnitsAmount": 5000, "amount": None},
                    "total": {"minorUnitsAmount": 0, "amount": None},
                },
            },
        }
        got = single_seat.parse_checkout_pricing(detail)
        self.assertTrue(got["free_trial"])
        self.assertEqual(got["checkout_discount_pct"], 100.0)
        self.assertEqual(got["checkout_discount_minor"], 5000)

    def test_amount_string_fallback_zero_and_nonzero(self):
        zero_detail = {
            "checkout_state": {
                "currency": "usd",
                "total": {"total": {"minorUnitsAmount": None, "amount": "$0.00"}},
            }
        }
        got0 = single_seat.parse_checkout_pricing(zero_detail)
        self.assertTrue(got0["free_trial"])
        self.assertEqual(got0["checkout_total_minor"], 0)

        eu_zero = {
            "checkout_state": {
                "currency": "eur",
                "total": {"total": {"minorUnitsAmount": None, "amount": "€0,00"}},
            }
        }
        self.assertTrue(single_seat.parse_checkout_pricing(eu_zero)["free_trial"])

        thousands = {
            "checkout_state": {
                "currency": "egp",
                "total": {"total": {"minorUnitsAmount": None, "amount": "EGP 1,150.00"}},
            }
        }
        got_egp = single_seat.parse_checkout_pricing(thousands)
        self.assertFalse(got_egp["free_trial"])
        self.assertEqual(got_egp["checkout_total_amount"], 1150.0)

    def test_zero_decimal_currency(self):
        jpy_detail = {
            "checkout_state": {
                "currency": "jpy",
                "total": {"total": {"minorUnitsAmount": 4500, "amount": None}},
            }
        }
        got = single_seat.parse_checkout_pricing(jpy_detail)
        self.assertFalse(got["free_trial"])
        self.assertEqual(got["checkout_total_amount"], 4500.0)

    def test_missing_price_returns_none_never_false_positive_free(self):
        """读不到支付价格时 free_trial 必须为 None，绝不能误判成 0 元免费。"""
        for bad in (
            {},
            {"checkout_state": {}},
            {"checkout_state": {"total": {"total": {"minorUnitsAmount": None, "amount": None}}}},
            {"checkout_state": {"total": {"total": {"minorUnitsAmount": None, "amount": ""}}}},
        ):
            got = single_seat.parse_checkout_pricing(bad)
            self.assertIsNone(got["free_trial"], bad)
            self.assertIsNone(got["checkout_total_minor"], bad)
            self.assertIsNone(got["checkout_discount_pct"], bad)

    def test_falls_back_to_create_response_pricing(self):
        detail = {"business_minimum_seats": 1}
        created = {
            "checkout_state": {
                "currency": "usd",
                "total": {"total": {"minorUnitsAmount": 0, "amount": None}},
            }
        }
        got = single_seat.parse_checkout_pricing(detail, fallback=created)
        self.assertTrue(got["free_trial"])
        self.assertEqual(got["checkout_total_minor"], 0)
        self.assertEqual(got["checkout_currency"], "USD")


class ProbeSingleSeatPriceIntegrationTest(unittest.TestCase):
    def _run_probe(self, create_json: dict, detail_json: dict):
        class FakeResp:
            def __init__(self, payload, status_code=200):
                self._p = payload
                self.status_code = status_code
                self.text = json.dumps(payload)

            def json(self):
                return self._p

        class FakeEnv:
            exit_geo = {"country": "US"}
            blocked_until = 0.0
            blocked_reason = ""

            def __init__(self, **_kw):
                pass

            def get_chatgpt_navigate_headers(self, **_kw):
                return {}

            def get_chatgpt_headers(self, **_kw):
                return {}

            def get(self, url, **_kw):
                if "payments/checkout/openai_llc" in url:
                    return FakeResp(detail_json)
                return FakeResp({})

            def post(self, url, **_kw):
                return FakeResp(create_json)

            def close(self):
                pass

        acc = {"id": 42, "email": "a@e.test", "access_token": "tok"}
        with patch("core.chatgpt_plan.normalize_token", return_value="tok"), \
             patch("core.chatgpt_plan.token_claims", return_value={"token_expired": False}), \
             patch("core.region_proxy.adopt_pool_exit", return_value=("", "")), \
             patch("core.session.BrowserSession", FakeEnv):
            return single_seat.probe_single_seat(acc)

    def test_probe_detects_single_seat_and_zero_price_free_trial(self):
        res = self._run_probe(
            {"checkout_session_id": "oaics_1"},
            {
                "business_minimum_seats": 1,
                "checkout_state": {
                    "currency": "usd",
                    "total": {"total": {"minorUnitsAmount": 0, "amount": None}},
                },
            },
        )
        self.assertTrue(res["ok"])
        self.assertTrue(res["supported"])
        self.assertEqual(res["minimum_seats"], 1)
        self.assertTrue(res["free_trial"])
        self.assertEqual(res["checkout_total_minor"], 0)
        self.assertEqual(res["checkout_total_amount"], 0.0)
        self.assertEqual(res["checkout_currency"], "USD")

    def test_probe_detects_two_seat_with_zero_price_free_trial(self):
        res = self._run_probe(
            {"checkout_session_id": "oaics_2"},
            {
                "business_minimum_seats": 2,
                "checkout_state": {
                    "currency": "usd",
                    "total": {"total": {"minorUnitsAmount": 0, "amount": None}},
                },
            },
        )
        self.assertTrue(res["ok"])
        self.assertFalse(res["supported"])
        self.assertEqual(res["minimum_seats"], 2)
        self.assertTrue(res["free_trial"])

    def test_probe_detects_paid_price_not_free(self):
        res = self._run_probe(
            {"checkout_session_id": "oaics_3"},
            {
                "business_minimum_seats": 1,
                "checkout_state": {
                    "currency": "usd",
                    "total": {"total": {"minorUnitsAmount": 5000, "amount": None}},
                },
            },
        )
        self.assertTrue(res["ok"])
        self.assertTrue(res["supported"])
        self.assertFalse(res["free_trial"])
        self.assertEqual(res["checkout_total_minor"], 5000)
        self.assertEqual(res["checkout_total_amount"], 50.0)
        self.assertEqual(res["checkout_discount_pct"], 0.0)

    def test_probe_detects_partial_discount_details(self):
        res = self._run_probe(
            {"checkout_session_id": "oaics_4"},
            {
                "business_minimum_seats": 2,
                "immediate_discount_settings": {"percent_off": 50, "displayName": "Team 50% Off"},
                "checkout_state": {
                    "currency": "usd",
                    "total": {
                        "subtotal": {"minorUnitsAmount": 5000, "amount": None},
                        "discount": {"minorUnitsAmount": 2500, "amount": None},
                        "total": {"minorUnitsAmount": 2500, "amount": None},
                    },
                },
            },
        )
        self.assertTrue(res["ok"])
        self.assertFalse(res["supported"])
        self.assertFalse(res["free_trial"])
        self.assertEqual(res["checkout_subtotal_amount"], 50.0)
        self.assertEqual(res["checkout_discount_amount"], 25.0)
        self.assertEqual(res["checkout_total_amount"], 25.0)
        self.assertEqual(res["checkout_discount_pct"], 50.0)
        self.assertEqual(res["checkout_discount_label"], "Team 50% Off")


class DbAndWarmupPersistenceTest(unittest.TestCase):
    def test_update_writes_free_trial_and_discount_details_on_ok(self):
        rows = [{"id": 7}]
        with patch.object(db, "_load_accounts", return_value=rows), \
             patch.object(db, "_save_accounts") as save:
            ok = db.update_account_single_seat(7, {
                "ok": True,
                "supported": True,
                "minimum_seats": 1,
                "free_trial": False,
                "checkout_total_minor": 2500,
                "checkout_total_amount": 25.0,
                "checkout_subtotal_minor": 5000,
                "checkout_subtotal_amount": 50.0,
                "checkout_discount_minor": 2500,
                "checkout_discount_amount": 25.0,
                "checkout_discount_pct": 50.0,
                "checkout_discount_label": "Team 50% Off",
                "checkout_currency": "USD",
            })
        self.assertTrue(ok)
        self.assertFalse(rows[0]["team_free_trial"])
        self.assertEqual(rows[0]["team_checkout_total_minor"], 2500)
        self.assertEqual(rows[0]["team_checkout_total_amount"], 25.0)
        self.assertEqual(rows[0]["team_checkout_subtotal_minor"], 5000)
        self.assertEqual(rows[0]["team_checkout_subtotal_amount"], 50.0)
        self.assertEqual(rows[0]["team_checkout_discount_minor"], 2500)
        self.assertEqual(rows[0]["team_checkout_discount_amount"], 25.0)
        self.assertEqual(rows[0]["team_checkout_discount_pct"], 50.0)
        self.assertEqual(rows[0]["team_checkout_discount_label"], "Team 50% Off")
        self.assertEqual(rows[0]["team_checkout_currency"], "USD")
        save.assert_called_once()

    def test_update_clears_stale_discount_fields_when_reprobed_without_discount(self):
        rows = [{
            "id": 8,
            "team_checkout_discount_pct": 50.0,
            "team_checkout_discount_label": "Old Promo",
            "team_checkout_discount_minor": 2500,
            "team_checkout_discount_amount": 25.0,
        }]
        with patch.object(db, "_load_accounts", return_value=rows), \
             patch.object(db, "_save_accounts"):
            db.update_account_single_seat(8, {
                "ok": True,
                "supported": True,
                "minimum_seats": 1,
                "free_trial": False,
                "checkout_total_minor": 5000,
                "checkout_total_amount": 50.0,
                "checkout_discount_pct": 0.0,
                "checkout_discount_label": "",
                "checkout_currency": "USD",
            })
        self.assertEqual(rows[0]["team_checkout_discount_pct"], 0.0)
        self.assertNotIn("team_checkout_discount_label", rows[0])
        self.assertNotIn("team_checkout_discount_minor", rows[0])
        self.assertNotIn("team_checkout_discount_amount", rows[0])

    def test_update_failure_does_not_touch_free_trial_or_discount(self):
        rows = [{"id": 7, "team_free_trial": True, "team_checkout_discount_pct": 50.0}]
        with patch.object(db, "_load_accounts", return_value=rows), \
             patch.object(db, "_save_accounts"):
            db.update_account_single_seat(7, {"ok": False, "error": "timeout"})
        self.assertTrue(rows[0]["team_free_trial"])
        self.assertEqual(rows[0]["team_checkout_discount_pct"], 50.0)

    def test_fields_exposed_in_db_and_app(self):
        for field in (
            "team_free_trial",
            "team_checkout_total_minor",
            "team_checkout_total_amount",
            "team_checkout_subtotal_minor",
            "team_checkout_subtotal_amount",
            "team_checkout_discount_minor",
            "team_checkout_discount_amount",
            "team_checkout_discount_pct",
            "team_checkout_discount_label",
            "team_checkout_currency",
        ):
            self.assertIn(field, DB_SRC, f"db.py 缺 {field}")
            self.assertIn(field, APP, f"app.py 缺 {field}")

    def test_seat_filter_supports_free_trial_and_discount(self):
        self.assertTrue(db._matches_seat_filter({"id": 1, "team_free_trial": True}, "free_trial"))
        self.assertFalse(db._matches_seat_filter({"id": 2, "team_free_trial": False}, "free_trial"))
        self.assertFalse(db._matches_seat_filter({"id": 3}, "free_trial"))
        where, _ = db._account_filter_sql(seat_filter="free_trial")
        self.assertTrue(any("team_free_trial" in w for w in where))

        self.assertTrue(db._matches_seat_filter({"id": 4, "team_free_trial": True}, "discount"))
        self.assertTrue(db._matches_seat_filter({"id": 5, "team_checkout_discount_pct": 50.0}, "discount"))
        self.assertTrue(db._matches_seat_filter({"id": 6, "team_checkout_discount_minor": 1000}, "has_discount"))
        self.assertFalse(db._matches_seat_filter({"id": 7, "team_checkout_discount_pct": 0.0}, "discount"))
        where_d, _ = db._account_filter_sql(seat_filter="discount")
        self.assertTrue(any("team_checkout_discount_pct" in w for w in where_d))

    def test_warmup_rotates_2fa_for_free_trial_and_discount_accounts_too(self):
        self.assertTrue(seat_warmup_service._probe_ok({"ok": True, "supported": False, "free_trial": True}))
        self.assertTrue(seat_warmup_service._probe_ok({"ok": True, "supported": True, "free_trial": False}))
        self.assertTrue(seat_warmup_service._probe_ok({"ok": True, "supported": False, "checkout_discount_pct": 50.0}))
        self.assertTrue(seat_warmup_service._probe_ok({"ok": True, "supported": False, "checkout_discount_minor": 1500}))
        self.assertFalse(seat_warmup_service._probe_ok({"ok": True, "supported": False, "free_trial": False, "checkout_discount_pct": 0.0}))


class TeamSeatColumnUiTest(unittest.TestCase):
    def _table_head(self):
        i = HTML.index('id="accountsSelectAllV2"')
        return HTML[HTML.rindex("<colgroup", 0, i):HTML.index("</thead>", i)]

    def _row(self):
        i = HTML.index("const rowHtmlV2 = (r) =>")
        return HTML[i:HTML.index("`;", i)]

    def test_team_seat_column_exists_in_header_and_colgroup(self):
        head = self._table_head()
        self.assertIn('<col class="col-seat">', head)
        self.assertIn(">Team席位</th>", head)

    def test_team_seat_column_rendered_in_row(self):
        row = self._row()
        self.assertIn('<td class="col-seat">${_teamSeatCellV2(r)}</td>', row)

    def test_free_trial_and_discount_badges_and_styles_present(self):
        self.assertIn("function _teamFreeTrialTag", HTML)
        self.assertIn("首月免费", HTML)
        self.assertIn("%折扣", HTML)
        self.assertIn("无折扣", HTML)
        self.assertIn(".accounts-table-v2 .pill.status-free-trial", HTML)
        self.assertIn(".accounts-table-v2 .pill.status-discount", HTML)
        self.assertIn(".accounts-table-v2 .col-seat { width:", HTML)

    def test_column_counts_and_colspan_match(self):
        head = self._table_head()
        cols = len(re.findall(r"<col ", head))
        ths = len(re.findall(r"<th ", head))
        tds = len(re.findall(r"^\s*<td ", self._row(), re.M))
        i = HTML.index("暂无账号")
        m = re.search(r'colspan="(\d+)"', HTML[max(0, i - 200):i])
        self.assertEqual(cols, ths)
        self.assertEqual(ths, tds)
        self.assertIsNotNone(m)
        self.assertEqual(int(m.group(1)), cols)


class StripeFallbackAndRegistrationFlowTest(unittest.TestCase):
    def test_parse_stripe_payment_page_paid_discount_and_free_trial(self):
        detail = {
            "business_minimum_seats": 1,
            "checkout_provider": "stripe",
            "checkout_state": None,
            "billing_details": {"country": "JP", "currency": "JPY"},
        }
        stripe_paid = {
            "currency": "jpy",
            "total_summary": {
                "due": 7700,
                "subtotal": 7700,
                "total": 7700,
                "total_discount_amount_aggregate": 0,
                "total_discount_amounts": [],
            },
        }
        got_paid = single_seat.parse_checkout_pricing(detail, stripe_page=stripe_paid)
        self.assertFalse(got_paid["free_trial"])
        self.assertEqual(got_paid["checkout_total_amount"], 7700.0)
        self.assertEqual(got_paid["checkout_subtotal_amount"], 7700.0)
        self.assertEqual(got_paid["checkout_discount_pct"], 0.0)
        self.assertEqual(got_paid["checkout_currency"], "JPY")

        stripe_disc = {
            "currency": "usd",
            "total_summary": {
                "due": 2500,
                "subtotal": 5000,
                "total": 2500,
                "total_discount_amount_aggregate": 2500,
                "total_discount_amounts": [
                    {
                        "amount": 2500,
                        "discount": {
                            "coupon": {"id": "c_1", "name": "Stripe 50% Off", "percent_off": 50}
                        },
                    }
                ],
            },
        }
        got_disc = single_seat.parse_checkout_pricing(
            {"checkout_provider": "stripe", "checkout_state": None},
            stripe_page=stripe_disc,
        )
        self.assertFalse(got_disc["free_trial"])
        self.assertEqual(got_disc["checkout_subtotal_amount"], 50.0)
        self.assertEqual(got_disc["checkout_discount_amount"], 25.0)
        self.assertEqual(got_disc["checkout_total_amount"], 25.0)
        self.assertEqual(got_disc["checkout_discount_pct"], 50.0)
        self.assertEqual(got_disc["checkout_discount_label"], "Stripe 50% Off")

        stripe_free = {
            "currency": "usd",
            "total_summary": {"due": 0, "subtotal": 5000, "total": 0},
            "subscription_data": {"trial_period_days": 30},
        }
        got_free = single_seat.parse_checkout_pricing(
            {"checkout_provider": "stripe", "checkout_state": None},
            stripe_page=stripe_free,
        )
        self.assertTrue(got_free["free_trial"])
        self.assertEqual(got_free["checkout_discount_pct"], 100.0)
        self.assertEqual(got_free["checkout_discount_label"], "Trial 30d")

    def test_probe_uses_stripe_payment_page_when_checkout_state_null(self):
        class FakeResp:
            def __init__(self, payload, status_code=200):
                self._p = payload
                self.status_code = status_code
                self.text = json.dumps(payload)

            def json(self):
                return self._p

        class FakeEnv:
            exit_geo = {"country": "JP"}
            blocked_until = 0.0
            blocked_reason = ""

            def __init__(self, **_kw):
                pass

            def get_chatgpt_navigate_headers(self, **_kw):
                return {}

            def get_chatgpt_headers(self, **_kw):
                return {}

            def get(self, url, **_kw):
                if "payments/checkout/openai_llc" in url:
                    return FakeResp({
                        "business_minimum_seats": 1,
                        "checkout_provider": "stripe",
                        "checkout_state": None,
                        "publishable_key": "pk_live_123",
                        "client_secret": "cs_live_1_secret_abc",
                        "billing_details": {"country": "JP", "currency": "JPY"},
                    })
                return FakeResp({})

            def post(self, url, **_kw):
                if "api.stripe.com/v1/payment_pages/" in url:
                    return FakeResp({
                        "currency": "jpy",
                        "total_summary": {
                            "due": 3850,
                            "subtotal": 7700,
                            "total": 3850,
                            "total_discount_amount_aggregate": 3850,
                        },
                    })
                return FakeResp({"checkout_session_id": "cs_live_1"})

            def close(self):
                pass

        acc = {"id": 176, "email": "s@e.test", "access_token": "tok"}
        with patch("core.chatgpt_plan.normalize_token", return_value="tok"), \
             patch("core.chatgpt_plan.token_claims", return_value={"token_expired": False}), \
             patch("core.region_proxy.adopt_pool_exit", return_value=("", "")), \
             patch("core.session.BrowserSession", FakeEnv):
            res = single_seat.probe_single_seat(acc)
        self.assertTrue(res["ok"])
        self.assertTrue(res["supported"])
        self.assertFalse(res["free_trial"])
        self.assertEqual(res["checkout_total_amount"], 3850.0)
        self.assertEqual(res["checkout_subtotal_amount"], 7700.0)
        self.assertEqual(res["checkout_discount_amount"], 3850.0)
        self.assertEqual(res["checkout_discount_pct"], 50.0)
        self.assertEqual(res["checkout_currency"], "JPY")

    def test_probe_falls_back_to_pool_when_saved_proxy_geo_fails(self):
        created_proxies = []

        class FakeResp:
            def __init__(self, payload, status_code=200):
                self._p = payload
                self.status_code = status_code
                self.text = json.dumps(payload)

            def json(self):
                return self._p

        class FakeEnv:
            blocked_until = 0.0
            blocked_reason = ""

            def __init__(self, proxy=None, **_kw):
                created_proxies.append(proxy)
                self.exit_geo = {} if proxy and "dead" in proxy else {"country": "US"}

            def get_chatgpt_navigate_headers(self, **_kw):
                return {}

            def get_chatgpt_headers(self, **_kw):
                return {}

            def get(self, url, **_kw):
                if "payments/checkout/openai_llc" in url:
                    return FakeResp({
                        "business_minimum_seats": 1,
                        "checkout_state": {
                            "currency": "usd",
                            "total": {"subtotal": {"minorUnitsAmount": 5000}, "discount": {"minorUnitsAmount": 0}, "total": {"minorUnitsAmount": 5000}},
                        },
                    })
                return FakeResp({})

            def post(self, url, **_kw):
                return FakeResp({"checkout_session_id": "oaics_fb"})

            def close(self):
                pass

        acc = {"id": 181, "email": "fb@e.test", "access_token": "tok", "proxy_used": "http://u:p@dead:1234"}
        with patch("core.chatgpt_plan.normalize_token", return_value="tok"), \
             patch("core.chatgpt_plan.token_claims", return_value={"token_expired": False}), \
             patch("core.region_proxy.adopt_pool_exit", return_value=("http://u:p@dead:1234", "")), \
             patch("core.region_proxy.pick_pool_exit", return_value=("http://u:p@good:5678", "回落 US")), \
             patch("core.session.BrowserSession", FakeEnv):
            res = single_seat.probe_single_seat(acc)
        self.assertTrue(res["ok"])
        self.assertFalse(res["free_trial"])
        self.assertEqual(res["checkout_total_amount"], 50.0)
        self.assertEqual(len(created_proxies), 2)

    def test_format_probe_summary(self):
        self.assertIn("首月免费", single_seat.format_probe_summary({
            "ok": True, "supported": True, "minimum_seats": 1, "free_trial": True,
            "checkout_subtotal_amount": 50.0, "checkout_currency": "USD",
        }))
        self.assertIn("50%折扣", single_seat.format_probe_summary({
            "ok": True, "supported": False, "minimum_seats": 2, "free_trial": False,
            "checkout_discount_pct": 50.0, "checkout_discount_amount": 25.0,
            "checkout_total_amount": 25.0, "checkout_currency": "USD",
            "checkout_discount_label": "Half Off",
        }))
        self.assertIn("无折扣", single_seat.format_probe_summary({
            "ok": True, "supported": True, "minimum_seats": 1, "free_trial": False,
            "checkout_discount_pct": 0.0, "checkout_total_amount": 69.76, "checkout_currency": "SGD",
        }))
        self.assertIn("探测失败", single_seat.format_probe_summary({"ok": False, "error": "timeout"}))

    def test_register_probe_retries_if_prior_check_had_error_and_startup_recovers_recent(self):
        from datetime import datetime, timedelta
        from config import register as reg_cfg
        from core import account_export

        probe = MagicMock(return_value={
            "ok": True, "supported": True, "minimum_seats": 1,
            "free_trial": False, "checkout_discount_pct": 50.0,
            "checkout_total_amount": 25.0, "checkout_currency": "USD",
        })
        update = MagicMock()

        def run_now(target=None, args=(), name=None, daemon=None):
            t = MagicMock()
            t.start = lambda: target(*args)
            return t

        # 上次探测报错（single_seat_error 非空）时，注册后路径允许补探
        with patch.object(reg_cfg, "PROBE_SINGLE_SEAT_AFTER_REGISTER", True), \
             patch.object(reg_cfg, "PROBE_SINGLE_SEAT_DELAY", 0.0), \
             patch("core.single_seat.probe_single_seat", probe), \
             patch("core.db.update_account_single_seat", update), \
             patch("core.db.get_account", return_value={
                 "id": 9, "single_seat_checked_at": "2026-11-25T00:00:00",
                 "single_seat_error": "HTTP 400",
             }), \
             patch("threading.Thread", side_effect=run_now):
            account_export._maybe_probe_single_seat(9, "r@e.test", "tok")
        probe.assert_called_once()
        update.assert_called_once()

        # 启动恢复只捞 24h 内、未归档、未订阅、未探过、未排队 2FA 的账号
        now = datetime.now()
        rows = [
            {"id": 101, "email": "new@e.test", "created_at": (now - timedelta(hours=1)).isoformat(timespec="seconds"), "access_token": "tok"},
            {"id": 102, "email": "done@e.test", "created_at": (now - timedelta(hours=1)).isoformat(timespec="seconds"), "access_token": "tok", "single_seat_checked_at": now.isoformat()},
            {"id": 103, "email": "sub@e.test", "created_at": (now - timedelta(hours=1)).isoformat(timespec="seconds"), "access_token": "tok", "paid_at": now.isoformat()},
            {"id": 104, "email": "old@e.test", "created_at": (now - timedelta(hours=48)).isoformat(timespec="seconds"), "access_token": "tok"},
            {"id": 105, "email": "twofa@e.test", "created_at": (now - timedelta(hours=1)).isoformat(timespec="seconds"), "access_token": "tok", "totp_setup_status": "queued"},
            {"id": 106, "email": "arch@e.test", "created_at": (now - timedelta(hours=1)).isoformat(timespec="seconds"), "access_token": "tok", "archived": True},
        ]
        probe2 = MagicMock(return_value={"ok": True, "supported": True, "minimum_seats": 1, "free_trial": False, "checkout_discount_pct": 0.0})
        update2 = MagicMock()
        with patch.object(reg_cfg, "PROBE_SINGLE_SEAT_AFTER_REGISTER", True), \
             patch("core.db.list_accounts", return_value=rows), \
             patch("core.db.get_account", side_effect=lambda i: next((r for r in rows if r["id"] == i), None)), \
             patch("core.chatgpt_plan.normalize_token", side_effect=lambda t: t), \
             patch("core.chatgpt_plan.token_claims", return_value={"token_expired": False}), \
             patch("core.single_seat.probe_single_seat", probe2), \
             patch("core.db.update_account_single_seat", update2), \
             patch("threading.Thread", side_effect=run_now):
            n = account_export.recover_pending_register_seat_probes()
        self.assertEqual(n, 1)
        probe2.assert_called_once()
        self.assertEqual(update2.call_args[0][0], 101)
        self.assertIn("recover_pending_register_seat_probes", APP)

    def test_probe_piggybacks_accounts_check_promos_and_syncs_db(self):
        class FakeResp:
            def __init__(self, payload, status_code=200):
                self._p = payload
                self.status_code = status_code
                self.text = json.dumps(payload)

            def json(self):
                return self._p

        class FakeEnv:
            exit_geo = {"country": "US"}
            blocked_until = 0.0
            blocked_reason = ""

            def __init__(self, **_kw):
                pass

            def js_timezone_offset_min(self):
                return -480

            def get_chatgpt_navigate_headers(self, **_kw):
                return {}

            def get_chatgpt_headers(self, **_kw):
                return {}

            def get(self, url, **_kw):
                if "payments/checkout/openai_llc" in url:
                    return FakeResp({
                        "business_minimum_seats": 1,
                        "checkout_state": {
                            "currency": "usd",
                            "total": {
                                "subtotal": {"minorUnitsAmount": 5000, "amount": None},
                                "discount": {"minorUnitsAmount": 0, "amount": None},
                                "total": {"minorUnitsAmount": 5000, "amount": None},
                            },
                        },
                    })
                if "accounts/check/v4-2023-04-27" in url:
                    return FakeResp({
                        "accounts": {
                            "default": {
                                "account": {"account_id": "acc-1", "plan_type": "free"},
                                "entitlement": {"subscription_plan": "chatgptfreeplan", "has_active_subscription": False},
                                "has_eligible_promotion": True,
                                "eligible_promo_campaigns": {
                                    "plus": {
                                        "id": "plus-1-month-free",
                                        "metadata": {"discount": {"percentage": 100}, "title": "Try Plus free"},
                                    },
                                    "go": {
                                        "id": "go-1-month-50-pct-off",
                                        "metadata": {"discount": {"percentage": 50}},
                                    },
                                },
                                "eligible_offers": {"offers": [{"id": "chatgptplusplan"}]},
                            }
                        }
                    })
                return FakeResp({})

            def post(self, url, **_kw):
                return FakeResp({"checkout_session_id": "oaics_promo1"})

            def close(self):
                pass

        acc = {"id": 55, "email": "promo@e.test", "access_token": "tok"}
        with patch("core.chatgpt_plan.normalize_token", return_value="tok"), \
             patch("core.chatgpt_plan.token_claims", return_value={"token_expired": False}), \
             patch("core.region_proxy.adopt_pool_exit", return_value=("", "")), \
             patch("core.session.BrowserSession", FakeEnv):
            res = single_seat.probe_single_seat(acc)

        self.assertTrue(res["ok"])
        self.assertTrue(res["plus_trial_eligible"])
        self.assertIn("plus", res["eligible_promo_campaigns"])
        self.assertIn("go", res["eligible_promo_campaigns"])
        self.assertTrue(res["plan_check"]["ok"])
        self.assertTrue(res["plan_check"]["has_eligible_promotion"])
        summary = single_seat.format_probe_summary(res)
        self.assertIn("plus(100%)", summary)
        self.assertIn("go(50%)", summary)

        # update_account_single_seat 应自动同步调用 update_account_plan_check
        rows = [{"id": 55}]
        with patch.object(db, "_load_accounts", return_value=rows), \
             patch.object(db, "_save_accounts"), \
             patch.object(db, "update_account_plan_check") as mock_plan_upd:
            db.update_account_single_seat(55, res)
        mock_plan_upd.assert_called_once_with(acc_id=55, result=res["plan_check"])

        # 若该账号正在手动查套餐（running），不应抢写覆盖
        busy_rows = [{"id": 56, "plan_check_status": "running"}]
        with patch.object(db, "_load_accounts", return_value=busy_rows), \
             patch.object(db, "_save_accounts"), \
             patch.object(db, "update_account_plan_check") as mock_plan_upd2:
            db.update_account_single_seat(56, res)
        mock_plan_upd2.assert_not_called()

    def test_extract_team_promo_campaign_and_payload_builder(self):
        self.assertEqual(single_seat.extract_team_promo_campaign(None), ("", ""))
        self.assertEqual(single_seat.extract_team_promo_campaign({}), ("", ""))
        # Plus / Go 活动绝不误用于 Team
        self.assertEqual(
            single_seat.extract_team_promo_campaign({
                "plus": {"id": "plus-1-month-free", "metadata": {"plan_name": "chatgptplusplan"}},
                "go": {"id": "go-1-month-50-pct-off", "metadata": {"plan_name": "chatgptgoplan"}},
            }),
            ("", ""),
        )
        # 显式标了非 team plan_name 也要过滤
        self.assertEqual(
            single_seat.extract_team_promo_campaign({
                "team": {"id": "wrong-plus", "metadata": {"plan_name": "chatgptplusplan"}},
            }),
            ("", ""),
        )
        # 命中 team-1-month-free
        self.assertEqual(
            single_seat.extract_team_promo_campaign({
                "team": {
                    "id": "team-1-month-free",
                    "metadata": {
                        "plan_name": "chatgptteamplan",
                        "title": "Try Business free for 1 month",
                    },
                }
            }),
            ("team-1-month-free", "Try Business free for 1 month"),
        )
        # 自定义键但 metadata.plan_name == chatgptteamplan
        self.assertEqual(
            single_seat.extract_team_promo_campaign({
                "biz_special": {
                    "id": "team-50-off",
                    "metadata": {
                        "plan_name": "chatgptteamplan",
                        "promotion_type_label": "1-month 50% off",
                    },
                }
            }),
            ("team-50-off", "1-month 50% off"),
        )

        # build_create_payload：campaign 与 promo_code 互斥
        p_camp = single_seat.build_create_payload("w", 2, "US", "USD", campaign="team-1-month-free")
        self.assertEqual(
            p_camp.get("promo_campaign"),
            {"promo_campaign_id": "team-1-month-free", "is_coupon_from_query_param": False},
        )
        self.assertNotIn("promo_code", p_camp)

        p_both = single_seat.build_create_payload("w", 2, "US", "USD", promo="CODE123", campaign="team-1-month-free")
        self.assertEqual(p_both.get("promo_code"), "CODE123")
        self.assertNotIn("promo_campaign", p_both)

    def test_probe_runs_accounts_check_before_checkout_and_passes_team_campaign(self):
        call_order = []
        posted_payloads = []

        class FakeResp:
            def __init__(self, payload, status_code=200):
                self._p = payload
                self.status_code = status_code
                self.text = json.dumps(payload)

            def json(self):
                return self._p

        class FakeEnv:
            exit_geo = {"country": "US"}
            blocked_until = 0.0
            blocked_reason = ""

            def __init__(self, **_kw):
                pass

            def js_timezone_offset_min(self):
                return -480

            def get_chatgpt_navigate_headers(self, **_kw):
                return {}

            def get_chatgpt_headers(self, **_kw):
                return {}

            def get(self, url, **_kw):
                if "accounts/check/v4-2023-04-27" in url:
                    call_order.append("accounts_check")
                    return FakeResp({
                        "accounts": {
                            "default": {
                                "account": {"account_id": "acc-t", "plan_type": "free"},
                                "entitlement": {"subscription_plan": "chatgptfreeplan", "has_active_subscription": False},
                                "has_eligible_promotion": True,
                                "eligible_promo_campaigns": {
                                    "team": {
                                        "id": "team-1-month-free",
                                        "metadata": {
                                            "plan_name": "chatgptteamplan",
                                            "title": "Try Business free for 1 month",
                                            "discount": {"percentage": 100},
                                        },
                                    },
                                },
                                "eligible_offers": {"offers": [{"id": "chatgptteamplan"}]},
                            }
                        }
                    })
                if "payments/checkout/openai_llc" in url:
                    call_order.append("checkout_detail")
                    return FakeResp({
                        "business_minimum_seats": 1,
                        "checkout_state": {
                            "currency": "usd",
                            "total": {
                                "subtotal": {"minorUnitsAmount": 5000, "amount": None},
                                "discount": {"minorUnitsAmount": 5000, "amount": None},
                                "total": {"minorUnitsAmount": 0, "amount": None},
                            },
                        },
                    })
                return FakeResp({})

            def post(self, url, data=None, **_kw):
                call_order.append("checkout_create")
                posted_payloads.append(json.loads(data or "{}"))
                return FakeResp({"checkout_session_id": "oaics_team_free"})

            def close(self):
                pass

        acc = {"id": 88, "email": "teamfree@e.test", "access_token": "tok"}
        with patch("core.chatgpt_plan.normalize_token", return_value="tok"), \
             patch("core.chatgpt_plan.token_claims", return_value={"token_expired": False}), \
             patch("core.region_proxy.adopt_pool_exit", return_value=("", "")), \
             patch("core.session.BrowserSession", FakeEnv):
            res = single_seat.probe_single_seat(acc)

        self.assertEqual(call_order, ["accounts_check", "checkout_create", "checkout_detail"])
        self.assertEqual(len(posted_payloads), 1)
        self.assertEqual(
            posted_payloads[0].get("promo_campaign"),
            {"promo_campaign_id": "team-1-month-free", "is_coupon_from_query_param": False},
        )
        self.assertNotIn("promo_code", posted_payloads[0])
        self.assertTrue(res["ok"])
        self.assertTrue(res["supported"])
        self.assertTrue(res["free_trial"])
        self.assertEqual(res["checkout_discount_pct"], 100.0)
        self.assertEqual(res["checkout_campaign"], "team-1-month-free")
        self.assertEqual(res["checkout_discount_label"], "Try Business free for 1 month")

    def test_probe_falls_back_when_team_campaign_checkout_rejected_or_missing_min(self):
        posted_payloads = []

        class FakeResp:
            def __init__(self, payload, status_code=200):
                self._p = payload
                self.status_code = status_code
                self.text = json.dumps(payload)

            def json(self):
                return self._p

        class FakeEnvReject:
            exit_geo = {"country": "US"}
            blocked_until = 0.0
            blocked_reason = ""

            def __init__(self, **_kw):
                pass

            def js_timezone_offset_min(self):
                return -480

            def get_chatgpt_navigate_headers(self, **_kw):
                return {}

            def get_chatgpt_headers(self, **_kw):
                return {}

            def get(self, url, **_kw):
                if "accounts/check/v4-2023-04-27" in url:
                    return FakeResp({
                        "accounts": {
                            "default": {
                                "account": {"account_id": "acc-r", "plan_type": "free"},
                                "entitlement": {"subscription_plan": "chatgptfreeplan", "has_active_subscription": False},
                                "has_eligible_promotion": True,
                                "eligible_promo_campaigns": {
                                    "team": {"id": "team-1-month-free", "metadata": {"plan_name": "chatgptteamplan"}},
                                },
                            }
                        }
                    })
                if "payments/checkout/openai_llc/oaics_plain" in url:
                    return FakeResp({
                        "business_minimum_seats": 1,
                        "checkout_state": {
                            "currency": "usd",
                            "total": {"subtotal": {"minorUnitsAmount": 5000}, "discount": {"minorUnitsAmount": 0}, "total": {"minorUnitsAmount": 5000}},
                        },
                    })
                return FakeResp({})

            def post(self, url, data=None, **_kw):
                body = json.loads(data or "{}")
                posted_payloads.append(body)
                if body.get("promo_campaign"):
                    self.blocked_until = 9999999999.0
                    return FakeResp({"detail": "campaign not eligible in region"}, status_code=400)
                return FakeResp({"checkout_session_id": "oaics_plain"})

            def close(self):
                pass

        acc = {"id": 89, "email": "fb@e.test", "access_token": "tok"}
        with patch("core.chatgpt_plan.normalize_token", return_value="tok"), \
             patch("core.chatgpt_plan.token_claims", return_value={"token_expired": False}), \
             patch("core.region_proxy.adopt_pool_exit", return_value=("", "")), \
             patch("core.session.BrowserSession", FakeEnvReject):
            res = single_seat.probe_single_seat(acc)

        self.assertEqual(len(posted_payloads), 2)
        self.assertIn("promo_campaign", posted_payloads[0])
        self.assertNotIn("promo_campaign", posted_payloads[1])
        self.assertTrue(res["ok"])
        self.assertTrue(res["supported"])
        self.assertFalse(res["free_trial"])
        self.assertEqual(res["checkout_campaign"], "")
        self.assertIn("team", res["eligible_promo_campaigns"])

        # 场景 2：带活动建出的 session 返回 0 元但缺少 business_minimum_seats，补建普通 session 读席位并保留免费报价
        class FakeEnvMissingMin(FakeEnvReject):
            def get(self, url, **_kw):
                if "payments/checkout/openai_llc/oaics_camp" in url:
                    return FakeResp({
                        "checkout_state": {
                            "currency": "usd",
                            "total": {"subtotal": {"minorUnitsAmount": 5000}, "discount": {"minorUnitsAmount": 5000}, "total": {"minorUnitsAmount": 0}},
                        },
                    })
                return super().get(url, **_kw)

            def post(self, url, data=None, **_kw):
                body = json.loads(data or "{}")
                if body.get("promo_campaign"):
                    return FakeResp({"checkout_session_id": "oaics_camp"})
                return FakeResp({"checkout_session_id": "oaics_plain"})

        with patch("core.chatgpt_plan.normalize_token", return_value="tok"), \
             patch("core.chatgpt_plan.token_claims", return_value={"token_expired": False}), \
             patch("core.region_proxy.adopt_pool_exit", return_value=("", "")), \
             patch("core.session.BrowserSession", FakeEnvMissingMin):
            res2 = single_seat.probe_single_seat(acc)

        self.assertTrue(res2["ok"])
        self.assertTrue(res2["supported"])
        self.assertEqual(res2["minimum_seats"], 1)
        self.assertTrue(res2["free_trial"])
        self.assertEqual(res2["checkout_discount_pct"], 100.0)
        self.assertEqual(res2["checkout_campaign"], "team-1-month-free")

    def test_probe_clears_circuit_breaker_if_accounts_check_fails(self):
        breaker_seen_at_post = []

        class FakeResp:
            def __init__(self, payload, status_code=200):
                self._p = payload
                self.status_code = status_code
                self.text = json.dumps(payload)

            def json(self):
                return self._p

        class FakeEnvBreaker:
            exit_geo = {"country": "US"}
            blocked_until = 0.0
            blocked_reason = ""

            def __init__(self, **_kw):
                pass

            def js_timezone_offset_min(self):
                return -480

            def get_chatgpt_navigate_headers(self, **_kw):
                return {}

            def get_chatgpt_headers(self, **_kw):
                return {}

            def get(self, url, **_kw):
                if "accounts/check/v4-2023-04-27" in url:
                    self.blocked_until = 9999999999.0
                    self.blocked_reason = "HTTP 403"
                    return FakeResp({"detail": "blocked"}, status_code=403)
                if "payments/checkout/openai_llc" in url:
                    return FakeResp({
                        "business_minimum_seats": 1,
                        "checkout_state": {"currency": "usd", "total": {"total": {"minorUnitsAmount": 5000}}},
                    })
                return FakeResp({})

            def post(self, url, **_kw):
                breaker_seen_at_post.append((self.blocked_until, self.blocked_reason))
                return FakeResp({"checkout_session_id": "oaics_ok"})

            def close(self):
                pass

        acc = {"id": 90, "email": "brk@e.test", "access_token": "tok"}
        with patch("core.chatgpt_plan.normalize_token", return_value="tok"), \
             patch("core.chatgpt_plan.token_claims", return_value={"token_expired": False}), \
             patch("core.region_proxy.adopt_pool_exit", return_value=("", "")), \
             patch("core.session.BrowserSession", FakeEnvBreaker):
            res = single_seat.probe_single_seat(acc)

        self.assertTrue(res["ok"])
        self.assertEqual(breaker_seen_at_post, [(0.0, "")])


if __name__ == "__main__":
    unittest.main()
