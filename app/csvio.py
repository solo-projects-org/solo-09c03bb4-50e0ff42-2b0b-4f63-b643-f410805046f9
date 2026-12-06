"""基准对照 CSV 的解析与严格校验。

表头支持中文主列名及若干英文别名。口径见 ``app.datumcore``：
毫米差 = H(基准2) - H(基准1)，带正负号；生效止不含当日。

解析阶段只产出数据行与逐行错误，不触碰数据库；
只有整表全部合法时，仓储层才在一个事务内整表换报。
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Optional

# 标准列名 -> 可接受的表头别名（归一化后比较：去空白、转小写）
HEADER_ALIASES: dict[str, tuple[str, ...]] = {
    "datum_a": (
        "基准1", "基准一", "基准a", "基准a ", "基准名称1", "起点基准", "源基准",
        "旧基准", "旧站基准", "老基准", "datum_a", "datum1", "old_datum",
        "from_datum", "from", "source_datum", "source", "old",
    ),
    "datum_b": (
        "基准2", "基准二", "基准b", "基准名称2", "目标基准", "统一基准",
        "统一高程基准", "新基准", "datum_b", "datum2", "new_datum",
        "to_datum", "to", "target_datum", "target", "new",
    ),
    "delta_mm": (
        "毫米差", "毫米差(mm)", "毫米差（mm）", "毫米差值", "差值毫米", "差值",
        "差(mm)", "差（mm）", "差值(mm)", "差值（mm）", "高差(mm)", "高差",
        "差mm", "换算差", "毫米", "delta_mm", "delta(mm)", "delta",
        "delta_mm_mm", "difference_mm", "offset_mm", "offset", "diff_mm",
    ),
    "valid_from": (
        "生效起", "生效起始", "生效开始", "生效开始日", "生效日期起", "起始日",
        "起始日期", "开始日期", "开始时间", "开始日", "valid_from",
        "start_date", "start", "effective_from", "valid_start", "date_from",
    ),
    "valid_to": (
        "生效止", "生效截止", "生效截止日", "生效日期止", "截止日", "截止日期",
        "结束日期", "结束时间", "结束日", "valid_to", "end_date", "end",
        "effective_to", "valid_until", "valid_end", "date_to",
    ),
}

REQUIRED_FIELDS = ("datum_a", "datum_b", "delta_mm", "valid_from", "valid_to")

_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_NUMBER_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")
_MAX_NAME_LEN = 100
_MAX_DELTA_ABS = Decimal("100000000")  # 1 亿毫米 = 100 km，远超实际高程差


@dataclass(frozen=True)
class DatumRow:
    """一条待入库的对照（尚无数据库 id）。"""

    datum_a: str
    datum_b: str
    delta_mm: Decimal
    valid_from: date
    valid_to: date


@dataclass
class CsvError:
    line: Optional[int]  # CSV 物理行号；文件级错误为 None
    message: str

    def to_dict(self) -> dict[str, object]:
        return {"line": self.line, "message": self.message}


@dataclass
class ParseResult:
    rows: list[DatumRow] = field(default_factory=list)
    errors: list[CsvError] = field(default_factory=list)
    data_lines: int = 0
    skipped_blank: int = 0

    @property
    def ok(self) -> bool:
        return not self.errors and bool(self.rows)


def _norm_header(text: str) -> str:
    return re.sub(r"\s+", "", text).lower()


_HEADER_LOOKUP: dict[str, str] = {}
for _field, _aliases in HEADER_ALIASES.items():
    for _alias in _aliases:
        _HEADER_LOOKUP[_norm_header(_alias)] = _field


def decode_csv_bytes(raw: bytes) -> str:
    """把上传的 CSV 字节解码为文本：优先 UTF-8（含 BOM），再试 GB18030。"""
    for encoding in ("utf-8-sig", "utf-8", "gb18030", "gbk"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _detect_delimiter(first_line: str) -> str:
    candidates = [",", ";", "\t", "|"]
    counts = {d: first_line.count(d) for d in candidates}
    best = max(counts, key=counts.get)
    return best if counts[best] > 0 else ","


def _parse_date(value: str) -> date:
    m = _DATE_RE.match(value.strip())
    if not m:
        raise ValueError("日期必须是 YYYY-MM-DD 格式，例如 2005-01-01")
    y, mo, d = (int(m.group(i)) for i in range(1, 4))
    return date(y, mo, d)


def parse_csv_text(text: str) -> ParseResult:
    """解析 CSV 文本，返回行与错误（错误带物理行号）。"""
    result = ParseResult()
    if text is None:
        result.errors.append(CsvError(None, "CSV 内容为空"))
        return result

    # 去掉可能的 UTF-8 BOM（utf-8-sig 解码已处理，这里兜底）
    if text.startswith("﻿"):
        text = text[1:]
    if not text.strip():
        result.errors.append(CsvError(None, "CSV 内容为空"))
        return result

    first_line = text.splitlines()[0] if text.splitlines() else ""
    delimiter = _detect_delimiter(first_line)
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)

    try:
        header = next(reader)
    except StopIteration:
        result.errors.append(CsvError(None, "缺少表头行"))
        return result

    # 表头 -> 字段名 的列索引
    column_index: dict[str, int] = {}
    for idx, cell in enumerate(header):
        field_name = _HEADER_LOOKUP.get(_norm_header(cell or ""))
        if field_name and field_name not in column_index:
            column_index[field_name] = idx

    missing = [f for f in REQUIRED_FIELDS if f not in column_index]
    if missing:
        friendly = {
            "datum_a": "基准1（两个基准之一）",
            "datum_b": "基准2（两个基准之二）",
            "delta_mm": "毫米差（带正负号）",
            "valid_from": "生效起（含）",
            "valid_to": "生效止（不含）",
        }
        result.errors.append(
            CsvError(
                reader.line_num,
                "表头缺少必需列：" + "、".join(friendly[m] for m in missing)
                + "。请使用列名：基准1,基准2,毫米差,生效起,生效止",
            )
        )
        return result

    for raw_row in reader:
        line_no = reader.line_num
        # 整行空白（csv 对空行返回 []，或只有空字符串）
        if not raw_row or all((c is None or str(c).strip() == "") for c in raw_row):
            result.skipped_blank += 1
            continue

        result.data_lines += 1

        def cell(field_name: str) -> str:
            idx = column_index[field_name]
            return raw_row[idx].strip() if idx < len(raw_row) and raw_row[idx] is not None else ""

        row_errors: list[str] = []

        name_a = cell("datum_a")
        name_b = cell("datum_b")
        if not name_a:
            row_errors.append("基准1 为空")
        elif len(name_a) > _MAX_NAME_LEN:
            row_errors.append(f"基准1 名称超过 {_MAX_NAME_LEN} 字")
        if not name_b:
            row_errors.append("基准2 为空")
        elif len(name_b) > _MAX_NAME_LEN:
            row_errors.append(f"基准2 名称超过 {_MAX_NAME_LEN} 字")
        if name_a and name_b and name_a == name_b:
            row_errors.append("基准1 与基准2 不能是同一个基准")

        delta_text = cell("delta_mm").replace(" ", "").replace("　", "")
        delta: Optional[Decimal] = None
        if not delta_text:
            row_errors.append("毫米差为空")
        elif not _NUMBER_RE.match(delta_text):
            row_errors.append(f"毫米差「{delta_text}」不是合法的带符号数值（单位毫米）")
        else:
            try:
                delta = Decimal(delta_text)
                if not delta.is_finite():
                    row_errors.append("毫米差必须是有限数值")
                elif abs(delta) > _MAX_DELTA_ABS:
                    row_errors.append("毫米差绝对值超出合理范围（|δ| ≤ 100000000 mm）")
            except InvalidOperation:
                row_errors.append(f"毫米差「{delta_text}」无法解析")

        valid_from: Optional[date] = None
        valid_to: Optional[date] = None
        try:
            valid_from = _parse_date(cell("valid_from"))
        except ValueError as exc:
            row_errors.append(f"生效起无效：{exc}")
        try:
            valid_to = _parse_date(cell("valid_to"))
        except ValueError as exc:
            row_errors.append(f"生效止无效：{exc}")
        if valid_from and valid_to and valid_from >= valid_to:
            row_errors.append(
                f"生效区间为空或倒置：生效起 {valid_from.isoformat()} "
                f"必须早于生效止 {valid_to.isoformat()}（含起不含止）"
            )

        if row_errors:
            result.errors.append(CsvError(line_no, "；".join(row_errors)))
            continue

        assert delta is not None and valid_from and valid_to
        result.rows.append(
            DatumRow(
                datum_a=name_a,
                datum_b=name_b,
                delta_mm=delta,
                valid_from=valid_from,
                valid_to=valid_to,
            )
        )

    if not result.rows and not result.errors:
        result.errors.append(CsvError(None, "CSV 只有表头，没有数据行"))

    return result


def parse_csv_file(path: str | Path) -> ParseResult:
    raw = Path(path).read_bytes()
    return parse_csv_text(decode_csv_bytes(raw))


def rows_to_csv(rows: list[DatumRow]) -> str:
    """把现行对照导出为标准 CSV（带 UTF-8 BOM，方便 Excel 打开中文）。"""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(["基准1", "基准2", "毫米差", "生效起", "生效止"])
    for r in rows:
        writer.writerow(
            [
                r.datum_a,
                r.datum_b,
                format(r.delta_mm.normalize(), "f") if r.delta_mm != 0 else "0",
                r.valid_from.isoformat(),
                r.valid_to.isoformat(),
            ]
        )
    return "﻿" + buf.getvalue()
