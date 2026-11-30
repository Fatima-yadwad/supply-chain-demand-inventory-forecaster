import io
from pathlib import Path

import pandas as pd


REQUIRED_TRAIN_COLUMNS = {"date", "store_nbr", "family", "sales"}
REQUIRED_STORE_COLUMNS = {"store_nbr", "city", "state", "type", "cluster"}
REQUIRED_TRANSACTION_COLUMNS = {"date", "store_nbr", "transactions"}


def _read_csv(source, filename):
    if hasattr(source, "read"):
        raw = source.read()
        if isinstance(raw, str):
            raw = raw.encode("utf-8")
        return pd.read_csv(io.BytesIO(raw), encoding="utf-8-sig")
    path = Path(source)
    if not path.exists():
        raise ValueError(f"Required file not found: {filename}")
    return pd.read_csv(path)


def validate_kaggle_files(files):
    """Validate required Kaggle filenames and schemas."""
    normalized = {}
    for name, source in files.items():
        base = Path(str(name).replace("\\", "/")).name.lower()
        normalized[base] = source

    missing = [
        name for name in ("train.csv", "stores.csv", "transactions.csv")
        if name not in normalized
    ]
    if missing:
        raise ValueError("Missing required CSV files: " + ", ".join(missing))

    schemas = {
        "train.csv": (REQUIRED_TRAIN_COLUMNS, normalized["train.csv"]),
        "stores.csv": (REQUIRED_STORE_COLUMNS, normalized["stores.csv"]),
        "transactions.csv": (
            REQUIRED_TRANSACTION_COLUMNS,
            normalized["transactions.csv"],
        ),
    }
    frames = {}
    for filename, (required, source) in schemas.items():
        frame = _read_csv(source, filename)
        frame.columns = [str(column).strip() for column in frame.columns]
        missing_columns = sorted(required - set(frame.columns))
        if missing_columns:
            raise ValueError(
                f"{filename} is missing required columns: "
                + ", ".join(missing_columns)
            )
        frames[filename] = frame

    if "oil.csv" in normalized:
        oil = _read_csv(normalized["oil.csv"], "oil.csv")
        oil.columns = [str(column).strip() for column in oil.columns]
        if not {"date", "dcoilwtico"}.issubset(oil.columns):
            raise ValueError("oil.csv must contain date and dcoilwtico.")
        frames["oil.csv"] = oil

    if "holidays_events.csv" in normalized:
        holidays = _read_csv(
            normalized["holidays_events.csv"],
            "holidays_events.csv",
        )
        holidays.columns = [str(column).strip() for column in holidays.columns]
        required = {"date", "type", "locale", "locale_name", "description", "transferred"}
        if not required.issubset(holidays.columns):
            raise ValueError(
                "holidays_events.csv is missing required columns: "
                + ", ".join(sorted(required - set(holidays.columns)))
            )
        frames["holidays_events.csv"] = holidays

    return frames


def process_kaggle_frames(frames):
    """Join Kaggle files into a one-row-per-store-family-sales record."""
    train = frames["train.csv"].copy()
    stores = frames["stores.csv"].copy()
    transactions = frames["transactions.csv"].copy()

    for name, frame in (
        ("train.csv", train),
        ("transactions.csv", transactions),
    ):
        frame["date"] = pd.to_datetime(frame["date"], errors="coerce")
        invalid = int(frame["date"].isna().sum())
        if invalid:
            raise ValueError(f"{name} contains {invalid} invalid date value(s).")

    if "oil.csv" in frames:
        frames["oil.csv"]["date"] = pd.to_datetime(
            frames["oil.csv"]["date"], errors="coerce"
        )
    if "holidays_events.csv" in frames:
        frames["holidays_events.csv"]["date"] = pd.to_datetime(
            frames["holidays_events.csv"]["date"], errors="coerce"
        )

    duplicate_train = int(train.duplicated().sum())
    duplicate_transactions = int(transactions.duplicated().sum())
    train = train.drop_duplicates()
    transactions = transactions.drop_duplicates(
        subset=["date", "store_nbr"], keep="last"
    )

    train["store_nbr"] = pd.to_numeric(train["store_nbr"], errors="coerce")
    stores["store_nbr"] = pd.to_numeric(stores["store_nbr"], errors="coerce")
    transactions["store_nbr"] = pd.to_numeric(
        transactions["store_nbr"], errors="coerce"
    )

    if train[["date", "store_nbr", "family", "sales"]].isna().any().any():
        train = train.dropna(
            subset=["date", "store_nbr", "family", "sales"]
        )

    train["sales"] = pd.to_numeric(train["sales"], errors="coerce")
    train = train.dropna(subset=["sales"])
    train = train[train["sales"] >= 0]

    processed = train.merge(
        stores,
        on="store_nbr",
        how="left",
        validate="many_to_one",
    )
    processed = processed.merge(
        transactions,
        on=["date", "store_nbr"],
        how="left",
        validate="many_to_one",
    )

    if "oil.csv" in frames:
        oil = frames["oil.csv"][
            ["date", "dcoilwtico"]
        ].drop_duplicates(subset=["date"], keep="last")
        oil["dcoilwtico"] = pd.to_numeric(oil["dcoilwtico"], errors="coerce")
        processed = processed.merge(
            oil,
            on="date",
            how="left",
            validate="many_to_one",
        )

    holiday_data = None
    if "holidays_events.csv" in frames:
        holiday_data = frames["holidays_events.csv"].copy()
        holiday_data = holiday_data.dropna(subset=["date"])
        holiday_data["holiday_type"] = holiday_data["type"].astype("string")
        holiday_data["holiday_locale"] = holiday_data["locale"].astype("string")
        holiday_data["holiday_locale_name"] = holiday_data["locale_name"].astype("string")
        holiday_data["holiday_description"] = holiday_data["description"].astype("string")
        holiday_data["holiday_transferred"] = holiday_data["transferred"].astype("string")
        holiday_data = holiday_data[
            [
                "date",
                "holiday_type",
                "holiday_locale",
                "holiday_locale_name",
                "holiday_description",
                "holiday_transferred",
            ]
        ]
        holiday_data = (
            holiday_data.groupby("date", as_index=False)
            .agg(lambda values: " | ".join(sorted(set(v for v in values if pd.notna(v)))))
        )
        processed = processed.merge(
            holiday_data,
            on="date",
            how="left",
            validate="many_to_one",
        )

    processed = processed.rename(columns={
        "date": "sales_date",
        "store_nbr": "store_id",
        "family": "product_family",
        "sales": "demand",
        "onpromotion": "promotion",
        "state": "region",
        "dcoilwtico": "oil_price",
        "type": "store_type",
        "cluster": "store_cluster",
    })
    processed["units_sold"] = processed["demand"]
    processed["product_id"] = processed["product_family"]
    processed["category"] = processed["product_family"]
    processed["product_family_label"] = processed["product_family"]

    processed["sales_date"] = pd.to_datetime(processed["sales_date"], errors="coerce")
    processed["date"] = processed["sales_date"]
    processed = processed.dropna(subset=["sales_date", "store_id", "product_id"])
    pre_join_duplicates = int(processed.duplicated().sum())
    processed = processed.drop_duplicates().reset_index(drop=True)

    missing_values = {
        str(column): int(count)
        for column, count in processed.isna().sum().items()
        if count
    }

    summary = {
        "records": int(len(processed)),
        "stores": int(processed["store_id"].nunique()),
        "product_families": int(processed["product_family"].nunique()),
        "date_start": processed["sales_date"].min().strftime("%Y-%m-%d"),
        "date_end": processed["sales_date"].max().strftime("%Y-%m-%d"),
        "duplicate_rows_removed": duplicate_train + duplicate_transactions + pre_join_duplicates,
        "missing_values": missing_values,
        "inventory_available": False,
        "inventory_issue": (
            "Inventory quantities are not present in the Kaggle Store Sales dataset; "
            "stockout risk, reorder quantities and inventory coverage are unavailable."
        ),
        "target_label": "Sales-based demand",
    }
    return processed, summary

