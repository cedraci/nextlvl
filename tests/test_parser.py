from datetime import date
from pathlib import Path

import pytest

from nextlvl.parser import HoldingRow, ParserValidationError, parse_holdings_file

FIXTURES = Path(__file__).parent / "fixtures"


def test_parse_valid_csv_returns_holding_rows():
    rows = parse_holdings_file(FIXTURES / "sample_holdings.csv")
    assert len(rows) == 2
    assert rows[0] == HoldingRow(
        account_id="ACC001",
        account_name="Jane Doe",
        currency="USD",
        instrument_id="US0378331005",
        instrument_name="Apple Inc",
        quantity=100.0,
        price=190.5,
        market_value=19050.0,
        as_of_date=date(2026, 7, 6),
    )


def test_parse_missing_column_raises():
    with pytest.raises(ParserValidationError, match="Missing required columns"):
        parse_holdings_file(FIXTURES / "malformed_missing_column.csv")


def test_parse_non_numeric_quantity_raises():
    with pytest.raises(ParserValidationError, match="non-numeric"):
        parse_holdings_file(FIXTURES / "malformed_bad_quantity.csv")


def test_parse_empty_file_raises():
    with pytest.raises(ParserValidationError, match="no data rows"):
        parse_holdings_file(FIXTURES / "malformed_empty.csv")


def test_parse_unsupported_extension_raises(tmp_path):
    bad_file = tmp_path / "data.txt"
    bad_file.write_text("account_id\n1")
    with pytest.raises(ParserValidationError, match="Unsupported file extension"):
        parse_holdings_file(bad_file)


def test_parse_preserves_leading_zeros_in_account_id():
    rows = parse_holdings_file(FIXTURES / "leading_zero_account_id.csv")
    assert len(rows) == 1
    assert rows[0].account_id == "00123"
