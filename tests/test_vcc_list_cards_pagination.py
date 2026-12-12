# -*- coding: utf-8 -*-
"""VccClient.list_cards 翻页测试。

背景（2026-12-11 实测）：账户攒到 53 张卡后，/cards/query 的第 1 页（50 条）
不再包含最早的那几张，换绑指定卡报「VCC 里找不到卡」，选卡也看不见页外的
活跃卡。list_cards 要按响应里的 total 把后续页取完。
"""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.vcc_client import VccClient  # noqa: E402


def _cards(start, count):
    return [{"cardId": "c%d" % i, "last4": "%04d" % (i % 10000), "cardStatus": "ACTIVE"}
            for i in range(start, start + count)]


class ListCardsPaginationTest(unittest.TestCase):
    def _run(self, pages, **kwargs):
        """pages: 每次请求按 pageNum 返回的内容（dict：rows/total/缺省）。"""
        client = VccClient("k", "s")
        calls = []

        def post(path, payload=None):
            calls.append(dict(payload or {}))
            page = pages[(payload or {})["pageNum"] - 1]
            data = {"list": _cards(0, page["rows"])}
            if "total" in page:
                data["total"] = page["total"]
            return data

        with patch.object(client, "post", side_effect=post):
            rows = client.list_cards(**kwargs)
        return rows, calls

    def test_follows_pages_until_total(self):
        """53 张卡、一页 50：要翻到第 2 页才拿得全。"""
        rows, calls = self._run([{"rows": 50, "total": 53}, {"rows": 3, "total": 53}])
        self.assertEqual(len(rows), 53)
        self.assertEqual([c["pageNum"] for c in calls], [1, 2])
        self.assertTrue(all(c["pageSize"] == 50 for c in calls))

    def test_short_first_page_is_one_request(self):
        rows, calls = self._run([{"rows": 48, "total": 48}])
        self.assertEqual(len(rows), 48)
        self.assertEqual(len(calls), 1)

    def test_page_size_covers_all_is_one_request(self):
        """订阅侧传 page_size=100：一页装得下就只发一次请求。"""
        rows, calls = self._run([{"rows": 53, "total": 53}], page_size=100)
        self.assertEqual(len(rows), 53)
        self.assertEqual(len(calls), 1)

    def test_stops_on_short_page_without_total(self):
        """响应没有 total 时，靠「不满一页」判断最后一页。"""
        rows, calls = self._run([{"rows": 50}, {"rows": 50}, {"rows": 10}])
        self.assertEqual(len(rows), 110)
        self.assertEqual(len(calls), 3)

    def test_empty_list(self):
        rows, calls = self._run([{"rows": 0, "total": 0}])
        self.assertEqual(rows, [])
        self.assertEqual(len(calls), 1)

    def test_card_id_kept_on_every_page(self):
        rows, calls = self._run([{"rows": 2, "total": 2}], card_id="abc")
        self.assertEqual(len(rows), 2)
        self.assertEqual(calls, [{"pageNum": 1, "pageSize": 50, "cardId": "abc"}])


if __name__ == "__main__":
    unittest.main()
