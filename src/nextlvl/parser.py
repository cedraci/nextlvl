from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from pathlib import Path

import pandas as pd

REQUIRED_COLUMNS = [
    "account_id",
    "account_name",
    "currency",
    "instrument_id",
    "instrument_name",
    "quantity",
    "price",
    "market_value",
    "as_of_date",
]


class ParserValidationError(Exception):
    pass


@dataclass(frozen=True)
class HoldingRow:
    account_id: str
    account_name: str
    currency: str
    instrument_id: str
    instrument_name: str
    quantity: float
    price: float
    market_value: float
    as_of_date: date


def parse_holdings_file(path: Path) -> list[HoldingRow]:
    # Force text columns to be read as strings to preserve leading zeros and prevent silent data corruption
    string_columns = {
        "account_id": str,
        "account_name": str,
        "currency": str,
        "instrument_id": str,
        "instrument_name": str,
    }

    if path.suffix.lower() == ".csv":
        df = pd.read_csv(path, dtype=string_columns)
    elif path.suffix.lower() in (".xlsx", ".xls"):
        df = pd.read_excel(path, dtype=string_columns)
    else:
        raise ParserValidationError(f"Unsupported file extension: {path.suffix}")

    missing = [col for col in REQUIRED_COLUMNS if col not in df.columns]
    if missing:
        raise ParserValidationError(f"Missing required columns: {missing}")

    if df.empty:
        raise ParserValidationError("File contains no data rows")

    for col in ("quantity", "price", "market_value"):
        if not pd.api.types.is_numeric_dtype(df[col]):
            try:
                df[col] = pd.to_numeric(df[col])
            except (ValueError, TypeError) as exc:
                raise ParserValidationError(f"Column '{col}' contains non-numeric values") from exc

    try:
        as_of_dates = pd.to_datetime(df["as_of_date"]).dt.date
    except (ValueError, TypeError) as exc:
        raise ParserValidationError("Column 'as_of_date' contains unparseable dates") from exc

    rows: list[HoldingRow] = []
    for i, record in enumerate(df.to_dict(orient="records")):
        rows.append(
            HoldingRow(
                account_id=str(record["account_id"]),
                account_name=str(record["account_name"]),
                currency=str(record["currency"]),
                instrument_id=str(record["instrument_id"]),
                instrument_name=str(record["instrument_name"]),
                quantity=float(record["quantity"]),
                price=float(record["price"]),
                market_value=float(record["market_value"]),
                as_of_date=as_of_dates.iloc[i],
            )
        )
    return rows
