"""CSV 解析与校验测试。"""

from datetime import date
from decimal import Decimal

from app.csvio import decode_csv_bytes, parse_csv_text, rows_to_csv
from conftest import BAD_CSV, MINIMAL_CSV, SAMPLE_CSV


def test_sample_csv_parses_seven_rows():
    result = parse_csv_text(SAMPLE_CSV.read_text(encoding="utf-8"))
    assert result.ok, [f"{e.line}: {e.message}" for e in result.errors]
    assert len(result.rows) == 7
    assert result.rows[0].datum_a == "1985国家高程基准"
    assert result.rows[0].delta_mm == Decimal("+300")  # Decimal 保留符号文本语义
    assert result.rows[0].valid_from == date(2000, 1, 1)
    assert result.rows[0].valid_to == date(2003, 1, 1)


def test_bad_sample_reports_each_violation_with_line_numbers():
    result = parse_csv_text(BAD_CSV.read_text(encoding="utf-8"))
    assert not result.ok
    messages = " | ".join(e.message for e in result.errors)
    lines = {e.line for e in result.errors}
    assert 2 in lines  # 日期倒置
    assert 3 in lines  # 毫米差非数字
    assert 4 in lines  # 基准1 为空
    assert 6 in lines  # 两个基准相同
    assert any("早于" in e.message or "倒置" in e.message for e in result.errors)
    assert any("毫米差" in e.message for e in result.errors)
    # 虽然有一行合法，整表仍判定不通过（全量校验、整表换报）
    assert len(result.rows) == 1


def test_missing_header_column_is_file_error():
    result = parse_csv_text("foo,bar,baz\nX,Y,+1\n")
    assert not result.ok
    assert "缺少必需列" in result.errors[0].message
    # 表头级错误定位在第 1 行（表头行）
    assert result.errors[0].line == 1


def test_english_headers_and_semicolon_delimiter():
    text = (
        "datum_a;datum_b;delta_mm;valid_from;valid_to\n"
        "U;X;-12.5;2020-01-01;2021-01-01\n"
    )
    result = parse_csv_text(text)
    assert result.ok, [e.message for e in result.errors]
    assert result.rows[0].delta_mm == Decimal("-12.5")


def test_alternative_chinese_headers():
    text = (
        "旧基准,新基准,高差,开始日期,截止日期\n"
        "旧站,统一,+8,2022-02-03,2023-02-03\n"
    )
    result = parse_csv_text(text)
    assert result.ok, [e.message for e in result.errors]
    row = result.rows[0]
    assert (row.datum_a, row.datum_b, row.delta_mm) == ("旧站", "统一", Decimal("8"))
    assert row.valid_from == date(2022, 2, 3) and row.valid_to == date(2023, 2, 3)


def test_bom_and_gbk_decoding():
    utf8_bom_text = "﻿" + "基准1,基准2,毫米差,生效起,生效止\nU,X,+1,2020-01-01,2021-01-01\n"
    result = parse_csv_text(decode_csv_bytes(utf8_bom_text.encode("utf-8")))
    assert result.ok

    gbk_text = "基准1,基准2,毫米差,生效起,生效止\n黄海高程,旧站基面,+5,2020-01-01,2021-01-01\n"
    decoded = decode_csv_bytes(gbk_text.encode("gbk"))
    result2 = parse_csv_text(decoded)
    assert result2.ok, [e.message for e in result2.errors]
    assert result2.rows[0].datum_a == "黄海高程"


def test_blank_lines_skipped():
    text = (
        "基准1,基准2,毫米差,生效起,生效止\n"
        "\n"
        "U,X,+1,2020-01-01,2021-01-01\n"
        "   \n"
    )
    result = parse_csv_text(text)
    assert result.ok
    assert result.rows and result.skipped_blank == 2


def test_export_roundtrip_preserves_rows():
    result = parse_csv_text(MINIMAL_CSV.read_text(encoding="utf-8"))
    exported = rows_to_csv(result.rows)
    reparsed = parse_csv_text(exported)
    assert reparsed.ok
    assert [(r.datum_a, r.datum_b, r.delta_mm, r.valid_from, r.valid_to)
            for r in reparsed.rows] == [
        (r.datum_a, r.datum_b, r.delta_mm, r.valid_from, r.valid_to) for r in result.rows
    ]
