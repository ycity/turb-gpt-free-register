# -*- coding: utf-8 -*-
"""账号表格导出（Excel .xlsx 与 CSV）。

导出列顺序和展示格式固定为：
    邮箱 | 密码 | 2FA | 下个账单 | 注册代理 | 编号

样例：
    DemoAccount00000001@hotmail.com | demo&Passw0rd=X7 | JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP | 2026.12.17 13:32 | Aaitr-Frontier | AG80-Team1

设计要点：
  - 纯 Python 标准库生成标准 OOXML `.xlsx` 和 UTF-8 BOM `.csv`，不引入 openpyxl 等额外依赖，
    本地环境与现有 Docker 镜像均可直接使用。
  - `.xlsx` 所有单元格一律写入字符串（t="s" + 文本格式 @），避免以 =/+/-/@ 开头的密码
    被 Excel 当作公式执行，也避免长密钥或日期文本被自动改写。
  - 时间统一换算为新加坡时间（UTC+8），格式为 YYYY.MM.DD HH:MM，与前端账号表保持一致。
"""
from __future__ import annotations

import csv
import io
import re
import unicodedata
import zipfile
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterable, Sequence
from xml.sax.saxutils import escape as _xml_escape

from core import db
from core.sub2api_import import build_account_name

EXPORT_HEADERS: tuple[str, ...] = (
    "邮箱",
    "密码",
    "2FA",
    "下个账单",
    "注册代理",
    "编号",
)

_SGT = timezone(timedelta(hours=8))
_ILLEGAL_XML_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")
_MIN_COL_WIDTHS: tuple[float, ...] = (34.0, 20.0, 38.0, 20.0, 20.0, 16.0)
_MAX_COL_WIDTH = 64.0


def _sanitize_xml_text(value: object) -> str:
    text = str(value if value is not None else "")
    return _ILLEGAL_XML_RE.sub("", text)


def _display_width(text: str) -> float:
    width = 0.0
    for ch in text:
        width += 2.0 if unicodedata.east_asian_width(ch) in ("W", "F") else 1.0
    return width


def _col_letter(index: int) -> str:
    """0-based 列索引转 Excel 列字母（0 -> A, 5 -> F, 26 -> AA）。"""
    n = index + 1
    letters: list[str] = []
    while n > 0:
        n, rem = divmod(n - 1, 26)
        letters.append(chr(ord("A") + rem))
    return "".join(reversed(letters))


def format_next_billing(raw: object) -> str:
    """把下个账单时间格式化为新加坡时间（UTC+8）`YYYY.MM.DD HH:MM`。

    与前端 `_toSgt` 规则一致：不带时区后缀的时间按 UTC 解析，带时区后缀的按原时区转换。
    空值返回空串；无法解析的非空字符串保留去空格后的原文，不抛异常。
    """
    if raw is None:
        return ""
    if isinstance(raw, (int, float)):
        ts = float(raw)
        if ts > 1e12:
            ts /= 1000.0
        try:
            dt = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(_SGT)
            return dt.strftime("%Y.%m.%d %H:%M")
        except (OSError, OverflowError, ValueError):
            return str(raw)

    text = str(raw).strip()
    if not text:
        return ""

    if re.fullmatch(r"\d{10,13}", text):
        ts = float(text)
        if len(text) >= 13:
            ts /= 1000.0
        try:
            dt = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(_SGT)
            return dt.strftime("%Y.%m.%d %H:%M")
        except (OSError, OverflowError, ValueError):
            return text

    iso = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        return text
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(_SGT).strftime("%Y.%m.%d %H:%M")


def format_account_code(row: dict) -> str:
    """生成导出表「编号」列（AG80-Team1 / AGZ8-Team1）。无订阅编号返回空串。"""
    sub_no = row.get("subscription_no")
    if sub_no is None or sub_no == "":
        return ""
    try:
        no_int = int(sub_no)
    except (TypeError, ValueError):
        return ""
    if no_int <= 0:
        return ""
    kind = str(row.get("subscription_kind") or "").strip() or db._limit_kind(row)
    return build_account_name(no_int, kind)


def build_account_export_row(
    row: dict,
    *,
    proxy_name_fn: Callable[[dict], str] | None = None,
) -> tuple[str, str, str, str, str, str]:
    """把单条账号记录转换成 6 列导出元组。"""
    email = str(row.get("email") or "").strip()
    password = db._extract_registration_password(row)
    totp_secret = str(row.get("totp_secret") or "").strip()
    next_billing = format_next_billing(row.get("plan_renews_at") or row.get("renews_at"))
    if callable(proxy_name_fn):
        proxy_name = str(proxy_name_fn(row) or "").strip()
    else:
        proxy_name = str(row.get("register_proxy_name") or "").strip()
    code = format_account_code(row)
    return (email, password, totp_secret, next_billing, proxy_name, code)


def build_account_export_rows(
    accounts: Iterable[dict],
    *,
    proxy_name_fn: Callable[[dict], str] | None = None,
) -> list[tuple[str, str, str, str, str, str]]:
    return [build_account_export_row(row, proxy_name_fn=proxy_name_fn) for row in accounts]


def render_accounts_csv(
    rows: Sequence[Sequence[str]],
    *,
    headers: Sequence[str] = EXPORT_HEADERS,
) -> bytes:
    """渲染 UTF-8 BOM CSV，Windows Excel 直接双击打开不会乱码。"""
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow([str(h) for h in headers])
    for row in rows:
        writer.writerow([str(v if v is not None else "") for v in row])
    return buf.getvalue().encode("utf-8-sig")


def _build_content_types_xml() -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        '<Override PartName="/xl/sharedStrings.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/>'
        "</Types>"
    )


def _build_root_rels_xml() -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        "</Relationships>"
    )


def _build_workbook_rels_xml() -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
        '<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/sharedStrings" Target="sharedStrings.xml"/>'
        "</Relationships>"
    )


def _build_workbook_xml(sheet_name: str) -> str:
    safe_name = _xml_escape(_sanitize_xml_text(sheet_name)[:31] or "Sheet1", {'"': "&quot;"})
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f'<sheets><sheet name="{safe_name}" sheetId="1" r:id="rId1"/></sheets>'
        "</workbook>"
    )


def _build_styles_xml() -> str:
    # OOXML 要求 fills[0]=none、fills[1]=gray125 保留给 Excel，自定义填充必须从索引 2 开始。
    # cellXfs[1]=表头（加粗、浅灰底、细边框、居中、文本格式 @），
    # cellXfs[2]=数据行（常规字体、细边框、居中、文本格式 @）。
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<fonts count="2">'
        '<font><sz val="11"/><color rgb="FF1F2937"/><name val="Microsoft YaHei"/></font>'
        '<font><b/><sz val="11"/><color rgb="FF111827"/><name val="Microsoft YaHei"/></font>'
        "</fonts>"
        '<fills count="3">'
        '<fill><patternFill patternType="none"/></fill>'
        '<fill><patternFill patternType="gray125"/></fill>'
        '<fill><patternFill patternType="solid"><fgColor rgb="FFF3F4F6"/><bgColor indexed="64"/></patternFill></fill>'
        "</fills>"
        '<borders count="2">'
        "<border><left/><right/><top/><bottom/><diagonal/></border>"
        "<border>"
        '<left style="thin"><color rgb="FFD1D5DB"/></left>'
        '<right style="thin"><color rgb="FFD1D5DB"/></right>'
        '<top style="thin"><color rgb="FFD1D5DB"/></top>'
        '<bottom style="thin"><color rgb="FFD1D5DB"/></bottom>'
        "<diagonal/>"
        "</border>"
        "</borders>"
        '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
        '<cellXfs count="3">'
        '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
        '<xf numFmtId="49" fontId="1" fillId="2" borderId="1" xfId="0" '
        'applyNumberFormat="1" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1">'
        '<alignment horizontal="center" vertical="center"/>'
        "</xf>"
        '<xf numFmtId="49" fontId="0" fillId="0" borderId="1" xfId="0" '
        'applyNumberFormat="1" applyFont="1" applyBorder="1" applyAlignment="1">'
        '<alignment horizontal="center" vertical="center"/>'
        "</xf>"
        "</cellXfs>"
        '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
        "</styleSheet>"
    )


def render_accounts_xlsx(
    rows: Sequence[Sequence[str]],
    *,
    headers: Sequence[str] = EXPORT_HEADERS,
    sheet_name: str = "账号列表",
) -> bytes:
    """生成标准 OOXML `.xlsx` 工作簿字节流（含冻结表头、筛选器、自适应列宽、文本单元格）。"""
    header_vals = [_sanitize_xml_text(h) for h in headers]
    col_count = max(1, len(header_vals))
    col_letters = [_col_letter(i) for i in range(col_count)]

    shared_strings: list[str] = []
    shared_index: dict[str, int] = {}
    total_string_refs = 0

    def intern(text: str) -> int:
        nonlocal total_string_refs
        total_string_refs += 1
        idx = shared_index.get(text)
        if idx is None:
            idx = len(shared_strings)
            shared_index[text] = idx
            shared_strings.append(text)
        return idx

    # 列宽：给表头的筛选下拉箭头留余量，并按内容长度自动扩宽。
    col_widths = [
        max(
            _MIN_COL_WIDTHS[i] if i < len(_MIN_COL_WIDTHS) else 16.0,
            _display_width(header_vals[i]) + 6.0,
        )
        for i in range(col_count)
    ]

    sheet_rows_xml: list[str] = []

    # Row 1: 表头
    hdr_cells: list[str] = []
    for c_idx, val in enumerate(header_vals):
        ref = f"{col_letters[c_idx]}1"
        if val:
            hdr_cells.append(f'<c r="{ref}" s="1" t="s"><v>{intern(val)}</v></c>')
        else:
            hdr_cells.append(f'<c r="{ref}" s="1"/>')
    sheet_rows_xml.append(f'<row r="1" ht="26" customHeight="1">{"".join(hdr_cells)}</row>')

    # Row 2..N: 数据行
    for r_offset, row in enumerate(rows, start=2):
        cells: list[str] = []
        for c_idx in range(col_count):
            raw = row[c_idx] if c_idx < len(row) else ""
            val = _sanitize_xml_text(raw)
            if val:
                w = _display_width(val) + 4.0
                if w > col_widths[c_idx]:
                    col_widths[c_idx] = min(_MAX_COL_WIDTH, w)
                cells.append(f'<c r="{col_letters[c_idx]}{r_offset}" s="2" t="s"><v>{intern(val)}</v></c>')
            else:
                cells.append(f'<c r="{col_letters[c_idx]}{r_offset}" s="2"/>')
        sheet_rows_xml.append(f'<row r="{r_offset}" ht="22" customHeight="1">{"".join(cells)}</row>')

    last_row = max(1, len(rows) + 1)
    last_col = col_letters[-1]
    dim_ref = f"A1:{last_col}{last_row}"

    cols_xml = "".join(
        f'<col min="{i + 1}" max="{i + 1}" width="{col_widths[i]:.2f}" customWidth="1"/>'
        for i in range(col_count)
    )

    # 严格按 ECMA-376 CT_Worksheet 元素顺序输出，避免 Excel 修复提示。
    worksheet_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f'<dimension ref="{dim_ref}"/>'
        "<sheetViews>"
        '<sheetView tabSelected="1" workbookViewId="0">'
        '<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>'
        '<selection pane="bottomLeft" activeCell="A2" sqref="A2"/>'
        "</sheetView>"
        "</sheetViews>"
        '<sheetFormatPr defaultRowHeight="22"/>'
        f"<cols>{cols_xml}</cols>"
        f'<sheetData>{"".join(sheet_rows_xml)}</sheetData>'
        f'<autoFilter ref="{dim_ref}"/>'
        "</worksheet>"
    )

    sst_items = "".join(
        f'<si><t xml:space="preserve">{_xml_escape(s)}</t></si>'
        for s in shared_strings
    )
    shared_strings_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        f'count="{total_string_refs}" uniqueCount="{len(shared_strings)}">'
        f"{sst_items}"
        "</sst>"
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", _build_content_types_xml().encode("utf-8"))
        zf.writestr("_rels/.rels", _build_root_rels_xml().encode("utf-8"))
        zf.writestr("xl/_rels/workbook.xml.rels", _build_workbook_rels_xml().encode("utf-8"))
        zf.writestr("xl/workbook.xml", _build_workbook_xml(sheet_name).encode("utf-8"))
        zf.writestr("xl/styles.xml", _build_styles_xml().encode("utf-8"))
        zf.writestr("xl/sharedStrings.xml", shared_strings_xml.encode("utf-8"))
        zf.writestr("xl/worksheets/sheet1.xml", worksheet_xml.encode("utf-8"))
    return buf.getvalue()
