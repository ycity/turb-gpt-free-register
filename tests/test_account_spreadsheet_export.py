# -*- coding: utf-8 -*-
"""账号表格导出（Excel .xlsx & CSV）单元测试与接口测试。"""
import csv
import io
import json
import sys
import unittest
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.spreadsheet_export import (
    EXPORT_HEADERS,
    build_account_export_row,
    build_account_export_rows,
    format_account_code,
    format_next_billing,
    render_accounts_csv,
    render_accounts_xlsx,
)
from webui.app import create_app

ROOT = Path(__file__).resolve().parents[1]
HTML = (ROOT / "webui" / "templates" / "index.html").read_text(encoding="utf-8")

_NS = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}


def _parse_xlsx_rows(xlsx_bytes: bytes) -> tuple[list[list[str]], ET.Element]:
    """用标准库 zipfile + ElementTree 校验并解析生成的 .xlsx 内容。"""
    with zipfile.ZipFile(io.BytesIO(xlsx_bytes), "r") as zf:
        names = set(zf.namelist())
        for required in (
            "[Content_Types].xml",
            "_rels/.rels",
            "xl/_rels/workbook.xml.rels",
            "xl/workbook.xml",
            "xl/styles.xml",
            "xl/sharedStrings.xml",
            "xl/worksheets/sheet1.xml",
        ):
            assert required in names, f"缺少必需部件: {required}"
            # 每个 XML 文件都必须可严格解析
            ET.fromstring(zf.read(required))

        sst_root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
        strings = [
            "".join(si.itertext())
            for si in sst_root.findall("s:si", _NS)
        ]

        sheet_root = ET.fromstring(zf.read("xl/worksheets/sheet1.xml"))
        rows: list[list[str]] = []
        for row_el in sheet_root.findall(".//s:sheetData/s:row", _NS):
            cells: list[str] = []
            for cell_el in row_el.findall("s:c", _NS):
                t = cell_el.attrib.get("t", "")
                v_el = cell_el.find("s:v", _NS)
                if t == "s" and v_el is not None and v_el.text is not None:
                    cells.append(strings[int(v_el.text)])
                elif v_el is not None and v_el.text is not None:
                    cells.append(v_el.text)
                else:
                    cells.append("")
            rows.append(cells)
        return rows, sheet_root


class ExportFormattingTests(unittest.TestCase):
    def test_headers_match_target_format(self):
        self.assertEqual(
            EXPORT_HEADERS,
            ("邮箱", "密码", "2FA", "下个账单", "注册代理", "编号"),
        )

    def test_next_billing_converts_utc_to_sgt_with_dots(self):
        # 2026-12-17T05:32:00+00:00 -> UTC+8 = 2026.12.17 13:32
        self.assertEqual(format_next_billing("2026-12-17T05:32:00+00:00"), "2026.12.17 13:32")
        self.assertEqual(format_next_billing("2026-12-17T05:32:00Z"), "2026.12.17 13:32")
        self.assertEqual(format_next_billing("2026-12-17T05:32:00"), "2026.12.17 13:32")
        self.assertEqual(format_next_billing("2026-12-17 05:32:00"), "2026.12.17 13:32")
        self.assertEqual(format_next_billing("2026-12-17T13:32:00+08:00"), "2026.12.17 13:32")
        self.assertEqual(format_next_billing(""), "")
        self.assertEqual(format_next_billing(None), "")
        self.assertEqual(format_next_billing("invalid-date"), "invalid-date")

    def test_account_code_formats_5h_and_weekly(self):
        self.assertEqual(format_account_code({"subscription_no": 80, "subscription_kind": "5h"}), "AG80-Team1")
        self.assertEqual(format_account_code({"subscription_no": 8, "subscription_kind": "weekly"}), "AGZ8-Team1")
        # 旧记录没写 subscription_kind 时从 plan_limit_windows 推断
        self.assertEqual(format_account_code({"subscription_no": 9, "plan_limit_windows": ["weekly"]}), "AGZ9-Team1")
        self.assertEqual(format_account_code({"subscription_no": 50}), "AG50-Team1")
        self.assertEqual(format_account_code({"subscription_no": None}), "")
        self.assertEqual(format_account_code({}), "")

    def test_build_row_matches_screenshot_sample(self):
        sample = {
            "id": 100,
            "email": "DemoAccount00000001@hotmail.com",
            "extra_json": json.dumps({"registration_password": "demo&Passw0rd=X7"}),
            "totp_secret": "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP",
            "plan_renews_at": "2026-12-17T05:32:00+00:00",
            "proxy_used": "socks5h://u:p@1.2.3.4:1080",
            "subscription_no": 80,
            "subscription_kind": "5h",
        }
        row = build_account_export_row(sample, proxy_name_fn=lambda _r: "Aaitr-Frontier")
        self.assertEqual(
            row,
            (
                "DemoAccount00000001@hotmail.com",
                "demo&Passw0rd=X7",
                "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP",
                "2026.12.17 13:32",
                "Aaitr-Frontier",
                "AG80-Team1",
            ),
        )

    def test_missing_optional_fields_render_empty_not_placeholder(self):
        row = build_account_export_row({"email": "plain@example.com"}, proxy_name_fn=lambda _r: "")
        self.assertEqual(row, ("plain@example.com", "", "", "", "", ""))


class RenderFormatTests(unittest.TestCase):
    def test_csv_uses_utf8_bom_and_preserves_special_characters(self):
        rows = [
            (
                "DemoAccount00000001@hotmail.com",
                '=demo&"Passw0rd,X7',
                "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP",
                "2026.12.17 13:32",
                "Aaitr-Frontier",
                "AG80-Team1",
            ),
        ]
        raw = render_accounts_csv(rows)
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"), "CSV 应带 UTF-8 BOM 避免 Windows Excel 乱码")
        parsed = list(csv.reader(io.StringIO(raw.decode("utf-8-sig"))))
        self.assertEqual(parsed[0], list(EXPORT_HEADERS))
        self.assertEqual(parsed[1], list(rows[0]))

    def test_xlsx_structure_special_chars_and_autofilter(self):
        rows = [
            (
                "DemoAccount00000001@hotmail.com",
                "demo&Passw0rd<X7>=Y",
                "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP",
                "2026.12.17 13:32",
                "Aaitr-Frontier",
                "AG80-Team1",
            ),
            (
                "empty@example.com",
                "=SUM(1,2)",
                "",
                "",
                "",
                "",
            ),
        ]
        raw = render_accounts_xlsx(rows)
        self.assertTrue(raw.startswith(b"PK\x03\x04"), "应为有效 ZIP/XLSX 文件")
        parsed_rows, sheet_root = _parse_xlsx_rows(raw)
        self.assertEqual(parsed_rows[0], list(EXPORT_HEADERS))
        self.assertEqual(parsed_rows[1], list(rows[0]))
        self.assertEqual(parsed_rows[2], list(rows[1]))

        # 确认启用自动筛选和冻结表头
        af = sheet_root.find("s:autoFilter", _NS)
        self.assertIsNotNone(af)
        self.assertEqual(af.attrib.get("ref"), "A1:F3")

        pane = sheet_root.find(".//s:pane", _NS)
        self.assertIsNotNone(pane)
        self.assertEqual(pane.attrib.get("state"), "frozen")
        self.assertEqual(pane.attrib.get("ySplit"), "1")

        # 以 = 开头的密码必须作为纯文本字符串单元格（t="s"），不能成为公式
        pwd_cell = sheet_root.find(".//s:sheetData/s:row[@r='3']/s:c[@r='B3']", _NS)
        self.assertIsNotNone(pwd_cell)
        self.assertEqual(pwd_cell.attrib.get("t"), "s")
        self.assertIsNone(pwd_cell.find("s:f", _NS))


class WebUiExportEndpointTests(unittest.TestCase):
    def setUp(self):
        self.client = create_app(auth_code="test-auth").test_client()
        self.client.environ_base["HTTP_X_AUTH_CODE"] = "test-auth"
        self.sample_acc = {
            "id": 80,
            "email": "DemoAccount00000001@hotmail.com",
            "extra_json": json.dumps({"registration_password": "demo&Passw0rd=X7"}),
            "totp_secret": "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP",
            "plan_renews_at": "2026-12-17T05:32:00+00:00",
            "proxy_used": "socks5h://u:secret@1.2.3.4:1080",
            "subscription_no": 80,
            "subscription_kind": "5h",
        }

    @patch("webui.app._proxy_name_map", return_value={"socks5h://u:secret@1.2.3.4:1080": "Aaitr-Frontier"})
    @patch("webui.app.db.get_account")
    def test_export_selected_xlsx_prepare_and_download(self, mock_get, _mock_proxies):
        mock_get.return_value = self.sample_acc
        resp = self.client.post(
            "/api/accounts/export-table",
            json={"format": "xlsx", "account_ids": [80], "prepare": True},
        )
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["format"], "xlsx")
        self.assertEqual(body["count"], 1)
        self.assertTrue(body["filename"].endswith(".xlsx"))
        self.assertTrue(body["download_url"].startswith("/api/downloads/"))

        dl = self.client.get(body["download_url"])
        self.assertEqual(dl.status_code, 200)
        self.assertIn("spreadsheetml.sheet", dl.mimetype)
        parsed_rows, _ = _parse_xlsx_rows(dl.data)
        self.assertEqual(parsed_rows[0], list(EXPORT_HEADERS))
        self.assertEqual(
            parsed_rows[1],
            [
                "DemoAccount00000001@hotmail.com",
                "demo&Passw0rd=X7",
                "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP",
                "2026.12.17 13:32",
                "Aaitr-Frontier",
                "AG80-Team1",
            ],
        )

    @patch("webui.app._proxy_name_map", return_value={})
    @patch("webui.app.db.list_accounts")
    def test_export_filtered_csv_direct_and_never_leaks_proxy_credentials(self, mock_list, _mock_proxies):
        mock_list.return_value = [
            {
                **self.sample_acc,
                "proxy_region": "1024·US",
            }
        ]
        resp = self.client.post(
            "/api/accounts/export-table",
            json={
                "format": "csv",
                "archived": "0",
                "plan": "subscribed",
                "seat": "not_multi",
                "q": "roberta",
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("text/csv", resp.content_type)
        self.assertIn(".csv", resp.headers.get("Content-Disposition", ""))

        # 验证筛选参数透传给 db.list_accounts
        _, kwargs = mock_list.call_args
        self.assertEqual(kwargs["plan_filter"], "subscribed")
        self.assertEqual(kwargs["seat_filter"], "not_multi")
        self.assertEqual(kwargs["q"], "roberta")

        text = resp.data.decode("utf-8-sig")
        self.assertNotIn("secret", text)
        self.assertNotIn("1.2.3.4", text)
        rows = list(csv.reader(io.StringIO(text)))
        self.assertEqual(rows[0], list(EXPORT_HEADERS))
        self.assertEqual(rows[1][4], "1024·US")
        self.assertEqual(rows[1][5], "AG80-Team1")

    def test_invalid_format_returns_400(self):
        resp = self.client.post("/api/accounts/export-table", json={"format": "pdf"})
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(resp.get_json()["ok"])

    @patch("webui.app.db.list_accounts", return_value=[])
    def test_empty_result_returns_400(self, _mock_list):
        resp = self.client.post("/api/accounts/export-table", json={"format": "xlsx"})
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(resp.get_json()["ok"])


class ExportUiWiringTests(unittest.TestCase):
    def test_toolbar_buttons_and_handlers_present(self):
        self.assertIn('id="btnExportAccountsXlsxV2"', HTML)
        self.assertIn('id="btnExportAccountsCsvV2"', HTML)
        self.assertIn("async function exportAccountsTable(", HTML)
        self.assertIn("'/api/accounts/export-table'", HTML)
        self.assertIn("bind('btnExportAccountsXlsxV2'", HTML)
        self.assertIn("bind('btnExportAccountsCsvV2'", HTML)


if __name__ == "__main__":
    unittest.main(verbosity=2)
