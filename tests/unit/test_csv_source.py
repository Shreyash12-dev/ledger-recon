"""Record framing: line numbers, raw text, and damage that must stay local."""

import pytest

from recon.adapters.csv_source import CsvError, read_csv


def test_every_column_is_a_string() -> None:
    content = read_csv(b"id,amount,empty\n007,1.50,\n12345678901234567890,2,\n")
    assert content.header == ("id", "amount", "empty")
    assert [r.values for r in content.records] == [
        {"id": "007", "amount": "1.50", "empty": ""},
        {"id": "12345678901234567890", "amount": "2", "empty": ""},
    ]
    assert content.bad == ()


def test_line_numbers_count_physical_lines_across_quoted_newlines() -> None:
    content = read_csv(b'a,b\n1,"two\nlines, and a ""quote"""\n\n2,x\n')
    assert [(r.line_no, r.values["a"]) for r in content.records] == [(2, "1"), (5, "2")]
    assert content.records[0].values["b"] == 'two\nlines, and a "quote"'
    assert content.records[0].raw == '1,"two\nlines, and a ""quote"""'


def test_a_ragged_row_is_set_aside_and_the_rest_read() -> None:
    content = read_csv(b"a,b\n1,2\n3\n4,5,6\n7,8\n")
    assert [r.values["a"] for r in content.records] == ["1", "7"]
    assert [(b.line_no, b.raw) for b in content.bad] == [(3, "3"), (4, "4,5,6")]


@pytest.mark.parametrize("damaged", ['3,"never closed', '"3,x'])
def test_a_stray_quote_does_not_swallow_the_rest_of_the_file(damaged: str) -> None:
    content = read_csv(f"a,b\n1,2\n{damaged}\n5,6\n7,8\n".encode())
    assert [r.values["a"] for r in content.records] == ["1", "5", "7"]
    assert [(b.line_no, b.raw) for b in content.bad] == [(3, damaged)]


def test_bom_and_crlf() -> None:
    content = read_csv(b"\xef\xbb\xbfa,b\r\n1,2\r\n")
    assert content.header == ("a", "b")
    assert content.records[0].values == {"a": "1", "b": "2"}
    assert content.records[0].raw == "1,2"


def test_invalid_utf8_and_nul_are_quarantined_in_storable_form() -> None:
    content = read_csv(b"a,b\n1,\xff\n2,\x00\n3,ok\n")
    assert [r.values["a"] for r in content.records] == ["3"]
    assert [b.reason for b in content.bad] == ["not valid UTF-8", "contains a NUL byte"]
    for bad in content.bad:
        bad.raw.encode("utf-8")
        assert "\x00" not in bad.raw


def test_header_only_file_has_no_records() -> None:
    assert read_csv(b"a,b\n").records == ()


@pytest.mark.parametrize(
    ("data", "match"), [(b"", "empty"), (b"a,b,a\n1,2,3\n", "repeats"), (b'a,"b\n', "header")]
)
def test_unreadable_files_are_refused(data: bytes, match: str) -> None:
    with pytest.raises(CsvError, match=match):
        read_csv(data)
