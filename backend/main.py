
import logging
import os
import tempfile
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import RLock
from typing import List

import numpy as np
import pandas as pd
from fastapi import FastAPI, File, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse

from src.data.preprocessing import (
    NUMERIC_COLUMNS,
    prepare_dataset,
    standardize_columns,
)
from backend.upload_processing import process_kaggle_frames, validate_kaggle_files
from backend.database import (
    apply_migration,
    database_available,
    get_sales_records,
    list_ai_runs,
    list_datasets,
    list_table,
    persist_dataset,
    load_dataset_frame,
    save_ai_run,
    save_forecast_run,
)
from backend.reports_service import generate_report_files

ROOT = Path(__file__).resolve().parent.parent
DATA_FILE = ROOT / "data" / "raw" / "sales_data.csv"
MIB = 1024 * 1024


def _upload_limit_bytes(environment_variable, default_mb):
    try:
        limit_mb = int(os.getenv(environment_variable, str(default_mb)))
    except ValueError as error:
        raise RuntimeError(
            f"{environment_variable} must be a whole number of megabytes."
        ) from error
    if not 1 <= limit_mb <= 2048:
        raise RuntimeError(
            f"{environment_variable} must be between 1 and 2048 MB."
        )
    return limit_mb * MIB


MAX_UPLOAD_BYTES = _upload_limit_bytes("SUPPLYIQ_MAX_UPLOAD_MB", 256)
MAX_KAGGLE_UPLOAD_BYTES = _upload_limit_bytes(
    "SUPPLYIQ_MAX_KAGGLE_UPLOAD_MB", 256
)
MAX_UPLOAD_ROWS = 250_000
SYNCHRONOUS_UPLOAD_BYTES = 20 * MIB
UPLOAD_TTL_SECONDS = 60 * 60
MAX_UPLOADED_DATASETS = 8
UPLOAD_JOB_TTL_SECONDS = 24 * 60 * 60
MAX_ACTIVE_UPLOAD_JOBS = 4
uploaded_datasets = {}
dataset_lock = RLock()
default_dataset = None
default_dataset_metadata = None
upload_jobs = {}
upload_jobs_lock = RLock()
upload_executor = ThreadPoolExecutor(
    max_workers=1,
    thread_name_prefix="supplyiq-upload",
)
logger = logging.getLogger(__name__)

app = FastAPI(
    title="Supply Chain Demand & Inventory API",
    version="3.0.0"
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "https://supplyiq-ai-dr.vercel.app",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def initialize_default_dataset():
    """Load and validate the original dataset without requiring persistence."""
    global default_dataset, default_dataset_metadata

    with dataset_lock:
        if not DATA_FILE.is_file():
            raise RuntimeError(
                f"Default historical dataset not found: {DATA_FILE}"
            )

        try:
            data = standardize_columns(
                pd.read_csv(DATA_FILE, encoding="utf-8-sig")
            )
        except (
            OSError,
            UnicodeDecodeError,
            pd.errors.ParserError,
            ValueError,
        ) as error:
            raise RuntimeError(
                f"Unable to read default historical dataset {DATA_FILE}: {error}"
            ) from error

        required = {
            "date",
            "store_id",
            "product_id",
            "category",
            "region",
            "demand",
            "inventory_level",
        }
        missing = sorted(required - set(data.columns))
        if missing:
            raise RuntimeError(
                "Default historical dataset is missing required columns: "
                + ", ".join(missing)
            )
        if data.empty:
            raise RuntimeError("Default historical dataset contains no records.")

        dates = pd.to_datetime(data["date"], errors="coerce")
        invalid_dates = int(dates.isna().sum())
        if invalid_dates:
            raise RuntimeError(
                "Default historical dataset contains "
                f"{invalid_dates} missing or invalid date value(s)."
            )
        data["date"] = dates.dt.normalize()

        for column in ("store_id", "product_id", "category", "region"):
            values = data[column].astype("string").str.strip()
            invalid_values = int((values.isna() | values.eq("")).sum())
            if invalid_values:
                raise RuntimeError(
                    "Default historical dataset contains "
                    f"{invalid_values} missing {column} value(s)."
                )
            data[column] = values.astype(str)

        for column in ("demand", "inventory_level"):
            values = pd.to_numeric(data[column], errors="coerce")
            invalid_values = values.isna() | ~np.isfinite(values)
            if invalid_values.any():
                raise RuntimeError(
                    "Default historical dataset contains "
                    f"{int(invalid_values.sum())} invalid {column} value(s)."
                )
            if (values < 0).any():
                raise RuntimeError(
                    f"Default historical dataset contains negative {column} values."
                )
            data[column] = values

        stat = DATA_FILE.stat()
        data.attrs["dataset_version"] = (
            f"historical:{stat.st_mtime_ns}:{stat.st_size}"
        )
        default_dataset = data
        default_dataset_metadata = {
            "dataset_id": None,
            "name": "Original historical sales_data.csv",
            "is_uploaded": False,
            "source_type": "historical",
            "records": int(len(data)),
            "stores": int(data["store_id"].nunique()),
            "product_families": int(data["product_id"].nunique()),
            "products": int(data["product_id"].nunique()),
            "categories": int(data["category"].nunique()),
            "date_start": data["date"].min().strftime("%Y-%m-%d"),
            "date_end": data["date"].max().strftime("%Y-%m-%d"),
            "target_column": "demand",
            "inventory_available": True,
            "inventory_issue": None,
            "forecast_ready": int(data["date"].nunique()) >= 14,
            "forecast_issue": None,
            "columns": [str(column) for column in data.columns],
        }
        return dict(default_dataset_metadata)


@app.on_event("startup")
def startup_database_setup():
    initialize_default_dataset()
    apply_migration()


def get_default_dataset():
    with dataset_lock:
        if default_dataset is None:
            initialize_default_dataset()
        return default_dataset.copy()


def get_default_dataset_metadata():
    with dataset_lock:
        if default_dataset_metadata is None:
            initialize_default_dataset()
        return dict(default_dataset_metadata)


def _prune_uploaded_datasets():
    now = time.monotonic()
    expired = [
        dataset_id
        for dataset_id, entry in uploaded_datasets.items()
        if entry["expires_at"] <= now
    ]
    for dataset_id in expired:
        del uploaded_datasets[dataset_id]


def _uploaded_dataset_entry(dataset_id):
    with dataset_lock:
        _prune_uploaded_datasets()
        entry = uploaded_datasets.get(dataset_id)
        if entry is None:
            raise HTTPException(
                status_code=404,
                detail="Uploaded dataset not found or its session has expired. Upload it again.",
            )
        entry["expires_at"] = time.monotonic() + UPLOAD_TTL_SECONDS
        return entry


def get_dataset_metadata(dataset_id):
    if not dataset_id:
        return get_default_dataset_metadata()

    try:
        entry = _uploaded_dataset_entry(dataset_id)
    except HTTPException:
        rows = list_datasets()
        row = next((item for item in rows if item["id"] == dataset_id), None)
        if not row:
            raise
        entry = {
            "dataset_id": dataset_id,
            "name": row["name"],
            "is_uploaded": True,
            "source_type": row["source_type"],
            "records": row["record_count"],
            "stores": row["store_count"],
            "product_families": row["product_family_count"],
            "date_start": str(row["date_start"]),
            "date_end": str(row["date_end"]),
            "inventory_available": False,
            "inventory_issue": "Inventory quantities are unavailable for this Kaggle dataset.",
            "forecast_ready": True,
        }
    return {
        key: value
        for key, value in entry.items()
        if key not in {"data", "expires_at"}
    }


def load_data(dataset_id=None):
    if dataset_id:
        try:
            entry = _uploaded_dataset_entry(dataset_id)
        except HTTPException as upload_error:
            df = load_dataset_frame(dataset_id)
            if df.empty:
                raise upload_error
        else:
            df = entry["data"].copy()
        df.attrs["dataset_version"] = dataset_id
        return df

    df = get_default_dataset()
    return df


def apply_filters(
    df,
    product="All",
    category="All",
    store="All",
    region="All",
):
    filters = {
        "product_id": product,
        "category": category,
        "store_id": store,
        "region": region,
    }

    for column, selected in filters.items():
        selected_values = [
            value.strip()
            for value in str(selected).split(",")
            if value.strip()
        ]

        if selected_values == ["__NONE__"]:
            return df.iloc[0:0].copy()

        if not selected_values or selected_values == ["All"]:
            continue

        if "All" in selected_values:
            continue

        if column not in df.columns:
            raise HTTPException(
                status_code=422,
                detail=f"Cannot filter by {column}: this dataset does not contain that column.",
            )

        df = df[df[column].astype(str).isin(selected_values)]

    return df


def get_filtered_data(
    product="All",
    category="All",
    store="All",
    region="All",
    dataset_id=None,
):
    df = load_data(dataset_id)
    filtered = apply_filters(df, product, category, store, region)
    filtered.attrs["dataset_version"] = df.attrs.get(
        "dataset_version", dataset_id or "historical"
    )
    return filtered


@app.post("/api/datasets/upload", status_code=201)
async def upload_dataset(file: UploadFile = File(...)):
    filename = (file.filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    if Path(filename).suffix.lower() != ".csv":
        raise HTTPException(
            status_code=415,
            detail="Upload a .csv file.",
        )

    staging_directory = tempfile.TemporaryDirectory(
        prefix="supplyiq-csv-upload-"
    )
    staged_file = Path(staging_directory.name) / filename
    retain_staging = False
    try:
        file_size = await _stage_upload_file(
            file,
            staged_file,
            0,
            MAX_UPLOAD_BYTES,
            filename,
        )
        if file_size > SYNCHRONOUS_UPLOAD_BYTES:
            job = _enqueue_upload_job(
                "csv",
                staging_directory,
                {"filename": filename, "path": staged_file},
            )
            retain_staging = True
            return JSONResponse(status_code=202, content=job)
        return _process_csv_upload(filename, staged_file)
    finally:
        if not retain_staging:
            staging_directory.cleanup()


def _process_csv_upload(filename, csv_path, job_id=None):
    _update_upload_job(
        job_id,
        progress=10,
        message="Reading and validating CSV columns.",
    )
    try:
        raw = pd.read_csv(csv_path, encoding="utf-8-sig")
        raw = standardize_columns(raw)
    except (UnicodeDecodeError, pd.errors.ParserError, ValueError) as error:
        raise HTTPException(
            status_code=422,
            detail=f"Unable to read or normalize the CSV: {error}",
        ) from error

    _update_upload_job(
        job_id,
        progress=25,
        message="Validating row count and required fields.",
    )
    if len(raw) > MAX_UPLOAD_ROWS:
        raise HTTPException(
            status_code=413,
            detail="CSV exceeds the 250,000 row limit.",
        )

    if {"store_nbr", "family", "sales"}.issubset(raw.columns):
        raise HTTPException(
            status_code=422,
            detail=(
                "This is a Kaggle Store Sales train.csv. Upload it with "
                "stores.csv and transactions.csv using the Kaggle CSV set."
            ),
        )

    required = ["date", "store_id", "product_id"]
    missing_columns = [column for column in required if column not in raw]
    target_column = "demand" if "demand" in raw else (
        "units_sold" if "units_sold" in raw else None
    )
    if target_column is None:
        missing_columns.append("Demand (or Units Sold)")
    if missing_columns:
        column_labels = {
            "date": "Date",
            "store_id": "Store ID",
            "product_id": "Product ID",
        }
        raise HTTPException(
            status_code=422,
            detail=(
                "CSV is missing required columns: "
                + ", ".join(
                    column_labels.get(column, column)
                    for column in missing_columns
                )
                + ". Supported headers include Date, Store ID, Product ID, "
                "Category, Region, Demand, Units Sold, and Inventory Level."
            ),
        )

    _update_upload_job(
        job_id,
        progress=40,
        message="Validating dates, identifiers, and demand values.",
    )
    data = raw.copy()
    parsed_dates = pd.to_datetime(data["date"], errors="coerce")
    invalid_dates = int(parsed_dates.isna().sum())
    if invalid_dates:
        raise HTTPException(
            status_code=422,
            detail=f"CSV contains {invalid_dates} missing or invalid date value(s).",
        )
    data["date"] = parsed_dates.dt.normalize()

    for column in ["store_id", "product_id"]:
        values = data[column].astype("string").str.strip()
        invalid_ids = int((values.isna() | values.eq("")).sum())
        if invalid_ids:
            raise HTTPException(
                status_code=422,
                detail=f"CSV contains {invalid_ids} missing {column} value(s).",
            )
        data[column] = values.astype(str)

    for column in ["category", "region"]:
        if column in data:
            values = data[column].astype("string").str.strip()
            data[column] = values.mask(values.isna() | values.eq(""), "Unknown")

    missing_values = {
        str(column): int(count)
        for column, count in data.isna().sum().items()
        if count
    }
    for column in NUMERIC_COLUMNS:
        if column not in data:
            continue
        original = data[column]
        numeric = pd.to_numeric(original, errors="coerce")
        invalid_numeric = original.notna() & numeric.isna()
        non_finite = numeric.notna() & ~np.isfinite(numeric)
        if invalid_numeric.any() or non_finite.any():
            invalid_count = int((invalid_numeric | non_finite).sum())
            raise HTTPException(
                status_code=422,
                detail=f"CSV column {column} contains {invalid_count} invalid numeric value(s).",
            )
        data[column] = numeric

    target = data[target_column]
    if target.isna().any():
        raise HTTPException(
            status_code=422,
            detail=f"CSV column {target_column} contains {int(target.isna().sum())} missing demand value(s).",
        )
    if (target < 0).any():
        raise HTTPException(
            status_code=422,
            detail=f"CSV column {target_column} contains negative demand values.",
        )
    if target_column == "units_sold":
        data["demand"] = target

    if "inventory_level" in data:
        stock = data["inventory_level"]
        if (stock.dropna() < 0).any():
            raise HTTPException(
                status_code=422,
                detail="CSV column inventory_level contains negative stock values.",
            )
        inventory_available = not stock.isna().any()
        inventory_issue = (
            None
            if inventory_available
            else f"Inventory Level is missing in {int(stock.isna().sum())} row(s); inventory calculations are unavailable."
        )
    else:
        inventory_available = False
        inventory_issue = (
            "CSV does not contain Inventory Level; stock estimates and replenishment cannot be calculated."
        )

    duplicate_rows_removed = int(data.duplicated().sum())
    if duplicate_rows_removed:
        data = data.drop_duplicates().reset_index(drop=True)
    if data.empty:
        raise HTTPException(status_code=422, detail="CSV contains no usable records.")

    _update_upload_job(
        job_id,
        progress=65,
        message="Preparing the validated dataset for analysis.",
    )
    try:
        prepared = prepare_dataset(data)
    except ValueError as error:
        raise HTTPException(
            status_code=422,
            detail=f"CSV preprocessing failed: {error}",
        ) from error

    if prepared.empty:
        raise HTTPException(
            status_code=422,
            detail="CSV contains no records after preprocessing.",
        )

    _update_upload_job(
        job_id,
        progress=85,
        message="Registering the processed dataset.",
    )
    unique_days = int(prepared["date"].nunique())
    forecast_ready = unique_days >= 14
    forecast_issue = (
        None
        if forecast_ready
        else f"At least 14 distinct historical dates are required; this CSV has {unique_days}."
    )
    dataset_id = uuid.uuid4().hex
    safe_name = filename or "uploaded.csv"
    now = time.monotonic()
    metadata = {
        "dataset_id": dataset_id,
        "name": safe_name,
        "is_uploaded": True,
        "records": int(len(prepared)),
        "date_start": prepared["date"].min().strftime("%Y-%m-%d"),
        "date_end": prepared["date"].max().strftime("%Y-%m-%d"),
        "target_column": target_column,
        "inventory_available": inventory_available,
        "inventory_issue": inventory_issue,
        "forecast_ready": forecast_ready,
        "forecast_issue": forecast_issue,
        "duplicate_rows_removed": duplicate_rows_removed,
        "missing_values": missing_values,
        "columns": [str(column) for column in prepared.columns],
    }

    with dataset_lock:
        _prune_uploaded_datasets()
        if len(uploaded_datasets) >= MAX_UPLOADED_DATASETS:
            raise HTTPException(
                status_code=429,
                detail="The upload session limit has been reached. Try again after an earlier upload expires.",
            )
        uploaded_datasets[dataset_id] = {
            **metadata,
            "data": prepared,
            "expires_at": now + UPLOAD_TTL_SECONDS,
        }

    return metadata


async def _stage_upload_file(
    upload,
    destination,
    total_before,
    size_limit,
    display_name,
):
    size = 0
    try:
        with destination.open("wb") as output:
            while True:
                chunk = await upload.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if total_before + size > size_limit:
                    raise HTTPException(
                        status_code=413,
                        detail=(
                            f"{display_name} exceeds the configured "
                            f"{size_limit // MIB} MB upload limit."
                        ),
                    )
                output.write(chunk)
    finally:
        await upload.close()
    if size == 0:
        raise HTTPException(
            status_code=400,
            detail=f"{display_name} is empty.",
        )
    return size


def _prune_upload_jobs_locked():
    cutoff = time.monotonic() - UPLOAD_JOB_TTL_SECONDS
    expired = [
        job_id
        for job_id, job in upload_jobs.items()
        if job["status"] in {"completed", "failed"}
        and job["updated_at"] < cutoff
    ]
    for job_id in expired:
        del upload_jobs[job_id]


def _update_upload_job(job_id, **changes):
    if job_id is None:
        return
    with upload_jobs_lock:
        job = upload_jobs.get(job_id)
        if job is None:
            return
        job.update(changes)
        job["updated_at"] = time.monotonic()


def _process_kaggle_upload(named_files, job_id=None):
    _update_upload_job(
        job_id,
        progress=10,
        message="Checking required Kaggle files and columns.",
    )
    try:
        frames = validate_kaggle_files(named_files)
    except ValueError as error:
        raise HTTPException(422, str(error)) from error

    _update_upload_job(
        job_id,
        progress=30,
        message="Joining train, store, transaction, and optional event data.",
    )
    try:
        processed, summary = process_kaggle_frames(frames)
    except (ValueError, pd.errors.ParserError) as error:
        raise HTTPException(422, str(error)) from error

    _update_upload_job(
        job_id,
        progress=80,
        message="Preparing the processed Kaggle dataset.",
    )
    return register_processed_kaggle(
        "kaggle_store_sales_2013_2017",
        "Kaggle Store Sales 2013-2017",
        processed,
        summary,
        "kaggle",
    )


def _run_upload_job(job_id, upload_type, staging_directory, payload):
    _update_upload_job(
        job_id,
        status="processing",
        progress=5,
        message="Upload received; processing in the background.",
    )
    try:
        if upload_type == "csv":
            dataset = _process_csv_upload(
                payload["filename"], payload["path"], job_id
            )
        else:
            dataset = _process_kaggle_upload(payload["files"], job_id)
        _update_upload_job(
            job_id,
            status="completed",
            progress=100,
            message="Dataset processing completed.",
            dataset=dataset,
        )
    except HTTPException as error:
        _update_upload_job(
            job_id,
            status="failed",
            progress=100,
            message="Dataset processing failed.",
            error=str(error.detail),
        )
    except Exception as error:
        logger.exception("Background dataset processing failed for job %s", job_id)
        _update_upload_job(
            job_id,
            status="failed",
            progress=100,
            message="Dataset processing failed.",
            error=f"{type(error).__name__}: {error}",
        )
    finally:
        staging_directory.cleanup()


def _enqueue_upload_job(upload_type, staging_directory, payload):
    with upload_jobs_lock:
        _prune_upload_jobs_locked()
        active = sum(
            job["status"] in {"queued", "processing"}
            for job in upload_jobs.values()
        )
        if active >= MAX_ACTIVE_UPLOAD_JOBS:
            staging_directory.cleanup()
            raise HTTPException(
                status_code=429,
                detail=(
                    "The upload processing queue is full. Wait for an "
                    "existing upload to finish and try again."
                ),
            )

        job_id = uuid.uuid4().hex
        upload_jobs[job_id] = {
            "job_id": job_id,
            "status": "queued",
            "progress": 0,
            "message": "Upload received; waiting for processing.",
            "dataset": None,
            "error": None,
            "updated_at": time.monotonic(),
        }

    try:
        upload_executor.submit(
            _run_upload_job,
            job_id,
            upload_type,
            staging_directory,
            payload,
        )
    except RuntimeError as error:
        with upload_jobs_lock:
            upload_jobs.pop(job_id, None)
        staging_directory.cleanup()
        raise HTTPException(
            status_code=503,
            detail="The background upload processor is unavailable.",
        ) from error

    with upload_jobs_lock:
        return {
            key: value
            for key, value in upload_jobs[job_id].items()
            if key != "updated_at"
        }


@app.get("/api/datasets/upload-jobs/{job_id}")
def upload_job_status(job_id: str):
    with upload_jobs_lock:
        _prune_upload_jobs_locked()
        job = upload_jobs.get(job_id)
        if job is None:
            raise HTTPException(
                status_code=404,
                detail="Upload job not found or its status has expired.",
            )
        return {
            key: value
            for key, value in job.items()
            if key != "updated_at"
        }


def register_processed_kaggle(dataset_id, name, processed, summary, source_type):
    prepared = prepare_dataset(processed.rename(columns={
        "date": "date",
        "store_id": "store_id",
        "product_id": "product_id",
        "demand": "demand",
        "units_sold": "units_sold",
    }))
    if prepared.empty:
        raise HTTPException(422, "Kaggle preprocessing produced no usable records.")

    metadata = {
        "dataset_id": dataset_id,
        "name": name,
        "is_uploaded": True,
        "source_type": source_type,
        "records": summary["records"],
        "stores": summary["stores"],
        "product_families": summary["product_families"],
        "date_start": summary["date_start"],
        "date_end": summary["date_end"],
        "target_column": "sales",
        "target_label": "Sales-based demand",
        "inventory_available": False,
        "inventory_issue": summary["inventory_issue"],
        "forecast_ready": int(prepared["date"].nunique()) >= 14,
        "forecast_issue": (
            None if int(prepared["date"].nunique()) >= 14
            else "At least 14 distinct historical dates are required."
        ),
        "duplicate_rows_removed": summary["duplicate_rows_removed"],
        "missing_values": summary["missing_values"],
        "columns": [str(column) for column in prepared.columns],
    }

    try:
        persistence = persist_dataset(
            dataset_id,
            name,
            source_type,
            processed,
            summary,
        )
    except Exception as error:
        persistence = {
            "persisted": False,
            "reason": f"Database persistence failed: {type(error).__name__}: {error}",
        }
    metadata["database"] = persistence

    with dataset_lock:
        uploaded_datasets[dataset_id] = {
            **metadata,
            "data": prepared,
            "expires_at": time.monotonic() + UPLOAD_TTL_SECONDS,
        }
    return metadata


@app.post("/api/datasets/kaggle-upload", status_code=201)
async def upload_kaggle_dataset(files: List[UploadFile] = File(...)):
    staging_directory = tempfile.TemporaryDirectory(
        prefix="supplyiq-kaggle-upload-"
    )
    named_files = {}
    total_bytes = 0
    retain_staging = False
    try:
        for upload in files:
            filename = (
                (upload.filename or "")
                .replace("\\", "/")
                .rsplit("/", 1)[-1]
                .lower()
            )
            if Path(filename).suffix.lower() != ".csv":
                raise HTTPException(
                    415, f"{filename or 'File'} is not a CSV file."
                )
            if filename in named_files:
                raise HTTPException(
                    422,
                    f"More than one uploaded file is named {filename}.",
                )
            staged_file = Path(staging_directory.name) / filename
            file_bytes = await _stage_upload_file(
                upload,
                staged_file,
                total_bytes,
                MAX_KAGGLE_UPLOAD_BYTES,
                "The Kaggle CSV set",
            )
            total_bytes += file_bytes
            named_files[filename] = staged_file

        if total_bytes > SYNCHRONOUS_UPLOAD_BYTES:
            job = _enqueue_upload_job(
                "kaggle",
                staging_directory,
                {"files": named_files},
            )
            retain_staging = True
            return JSONResponse(status_code=202, content=job)

        return _process_kaggle_upload(named_files)
    finally:
        if not retain_staging:
            staging_directory.cleanup()


@app.post("/api/datasets/load-kaggle-local", status_code=201)
def load_local_kaggle_dataset():
    base = ROOT / "data" / "kaggle_upload"
    local_files = {
        "train.csv": base / "train" / "train.csv",
        "stores.csv": base / "stores.csv",
        "transactions.csv": base / "transactions" / "transactions.csv",
        "oil.csv": base / "oil.csv",
        "holidays_events.csv": base / "holidays_events.csv",
    }
    try:
        frames = validate_kaggle_files(local_files)
        processed, summary = process_kaggle_frames(frames)
    except (ValueError, pd.errors.ParserError) as error:
        raise HTTPException(422, str(error)) from error
    return register_processed_kaggle(
        "kaggle_store_sales_2013_2017",
        "Kaggle Store Sales 2013-2017",
        processed,
        summary,
        "kaggle",
    )


@app.get("/api/datasets")
def dataset_history():
    database_rows = list_datasets()
    with dataset_lock:
        _prune_uploaded_datasets()
        memory_entries = list(uploaded_datasets.items())
    memory_rows = [
        {
            "id": key,
            "name": entry["name"],
            "source_type": entry.get("source_type", "csv"),
            "status": "completed",
            "record_count": entry["records"],
            "store_count": entry.get("stores"),
            "product_family_count": entry.get("product_families"),
            "date_start": entry["date_start"],
            "date_end": entry["date_end"],
            "metadata": {
                key: value
                for key, value in entry.items()
                if key not in {"data", "expires_at"}
            },
        }
        for key, entry in memory_entries
    ]
    memory_ids = {row["id"] for row in memory_rows}
    return memory_rows + [
        row for row in database_rows if row["id"] not in memory_ids
    ]


@app.get("/api/datasets/{dataset_id}/records")
def dataset_records(
    dataset_id: str,
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
):
    return {
        "dataset_id": dataset_id,
        "records": get_sales_records(dataset_id, limit, offset),
        "limit": limit,
        "offset": offset,
    }


@app.get("/api/datasets/{dataset_id}/ai-runs")
def ai_run_history(dataset_id: str):
    return list_ai_runs(dataset_id)


@app.get("/api/datasets/{dataset_id}/ai-results/{result_type}")
def ai_result_history(dataset_id: str, result_type: str):
    try:
        return list_table(dataset_id, result_type)
    except ValueError as error:
        raise HTTPException(404, str(error)) from error


@app.post("/api/datasets/{dataset_id}/reports")
def generate_dataset_reports(dataset_id: str):
    try:
        df = load_data(dataset_id)
    except HTTPException:
        raise
    if df.empty:
        raise HTTPException(404, "Dataset is empty.")
    metadata = get_dataset_metadata(dataset_id)
    result = generate_report_files(
        dataset_id,
        metadata["name"],
        df,
    )
    return {
        "dataset_id": dataset_id,
        "report_id": result["report_id"],
        "pdf_download": f"/api/reports/download/{dataset_id}/pdf",
        "excel_download": f"/api/reports/download/{dataset_id}/xlsx",
        "storage_status": (
            "Supabase Storage not configured; files are available locally "
            "and report metadata was saved when PostgreSQL was available."
        ),
    }


@app.get("/api/reports/download/{dataset_id}/{format}")
def download_report(dataset_id: str, format: str):
    output_dir = ROOT / "outputs" / "reports"
    matches = sorted(output_dir.glob(f"{dataset_id}_*.{format}"), reverse=True)
    if not matches:
        raise HTTPException(404, "Generated report not found. Generate it first.")
    suffix = "pdf" if format == "pdf" else "xlsx"
    media_type = (
        "application/pdf" if suffix == "pdf"
        else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    return FileResponse(matches[0], media_type=media_type, filename=matches[0].name)


@app.get("/api/datasets/default")
def default_dataset_details():
    return get_default_dataset_metadata()


@app.get("/api/datasets/{dataset_id}")
def uploaded_dataset_metadata(dataset_id: str):
    return get_dataset_metadata(dataset_id)


def records_by_group(df, group_column, value_column, output_name):
    if group_column not in df.columns or value_column not in df.columns:
        return []

    result = (
        df.groupby(group_column, as_index=False)[value_column]
        .sum()
        .sort_values(value_column, ascending=False)
    )

    return [
        {
            "name": str(row[group_column]),
            output_name: float(row[value_column]),
        }
        for _, row in result.iterrows()
    ]


@app.get("/")
def home():
    return {
        "message": "Supply Chain API is running",
        "dataset": get_default_dataset_metadata(),
    }


@app.get("/api/health")
def health():
    return {
        "status": "healthy",
        "dataset_available": True,
        "default_dataset": get_default_dataset_metadata(),
        "upload_limits": {
            "csv_bytes": MAX_UPLOAD_BYTES,
            "kaggle_total_bytes": MAX_KAGGLE_UPLOAD_BYTES,
            "max_rows": MAX_UPLOAD_ROWS,
            "asynchronous_threshold_bytes": SYNCHRONOUS_UPLOAD_BYTES,
        },
    }


@app.get("/api/filters")
def filters(dataset_id: str | None = Query(None)):
    df = load_data(dataset_id)

    def options(column):
        if column not in df.columns:
            return []
        return sorted(df[column].dropna().astype(str).unique().tolist())

    return {
        "products": options("product_id"),
        "categories": options("category"),
        "stores": options("store_id"),
        "regions": options("region"),
    }


@app.get("/api/overview")
def overview(
    product: str = Query("All"),
    category: str = Query("All"),
    store: str = Query("All"),
    region: str = Query("All"),
    dataset_id: str | None = Query(None),
):
    df = get_filtered_data(
        product, category, store, region, dataset_id=dataset_id
    )

    if df.empty:
        return {
            "total_records": 0,
            "stores": 0,
            "products": 0,
            "categories": 0,
            "date_start": None,
            "date_end": None,
            "total_units_sold": 0,
            "total_demand": 0,
            "average_inventory": 0,
            "total_units_ordered": 0,
            "inventory_available": False,
            "inventory_issue": "No matching records are available.",
            "data_source": get_dataset_metadata(dataset_id)["name"],
        }

    inventory_available = (
        "inventory_level" in df.columns
        and not df["inventory_level"].isna().any()
    )
    inventory_issue = (
        None
        if inventory_available
        else (
            "Inventory Level is missing or incomplete in the selected data."
        )
    )

    return {
        "total_records": int(len(df)),
        "stores": int(df["store_id"].nunique()),
        "products": int(df["product_id"].nunique()),
        "categories": int(df["category"].nunique())
            if "category" in df.columns else 0,
        "date_start": df["date"].min().strftime("%Y-%m-%d"),
        "date_end": df["date"].max().strftime("%Y-%m-%d"),
        "total_units_sold": float(df["units_sold"].sum())
            if "units_sold" in df.columns else None,
        "total_demand": float(df["demand"].sum())
            if "demand" in df.columns else 0,
        "average_inventory": round(
            float(df["inventory_level"].mean()), 2
        ) if inventory_available else None,
        "total_units_ordered": float(df["units_ordered"].sum())
            if "units_ordered" in df.columns else None,
        "inventory_available": inventory_available,
        "inventory_issue": inventory_issue,
        "data_source": get_dataset_metadata(dataset_id)["name"],
    }


@app.get("/api/demand")
def demand(
    product: str = Query("All"),
    category: str = Query("All"),
    store: str = Query("All"),
    region: str = Query("All"),
    dataset_id: str | None = Query(None),
):
    df = get_filtered_data(
        product, category, store, region, dataset_id=dataset_id
    )

    if "demand" not in df.columns:
        raise HTTPException(400, "Demand column not found")

    result = (
        df.groupby("date", as_index=False)["demand"]
        .sum()
        .sort_values("date")
    )

    return [
        {
            "date": row["date"].strftime("%Y-%m-%d"),
            "demand": float(row["demand"]),
        }
        for _, row in result.iterrows()
    ]


@app.get("/api/sales")
def sales(
    product: str = Query("All"),
    category: str = Query("All"),
    store: str = Query("All"),
    region: str = Query("All"),
    dataset_id: str | None = Query(None),
):
    df = get_filtered_data(
        product, category, store, region, dataset_id=dataset_id
    )

    if "units_sold" not in df.columns:
        raise HTTPException(400, "Units Sold column not found")

    result = (
        df.groupby("date", as_index=False)["units_sold"]
        .sum()
        .sort_values("date")
    )

    return [
        {
            "date": row["date"].strftime("%Y-%m-%d"),
            "units_sold": float(row["units_sold"]),
        }
        for _, row in result.iterrows()
    ]


@app.get("/api/inventory")
def inventory(
    product: str = Query("All"),
    category: str = Query("All"),
    store: str = Query("All"),
    region: str = Query("All"),
    dataset_id: str | None = Query(None),
):
    df = get_filtered_data(
        product, category, store, region, dataset_id=dataset_id
    )

    if "inventory_level" not in df.columns:
        raise HTTPException(
            422,
            "Inventory Level is not present in the selected dataset.",
        )
    if df["inventory_level"].isna().any():
        raise HTTPException(
            422,
            "Inventory Level is missing in the selected data; inventory estimates are unavailable.",
        )

    aggregations = {
        "average_inventory": ("inventory_level", "mean"),
    }

    if "demand" in df.columns:
        aggregations["total_demand"] = ("demand", "sum")

    if "category" in df.columns:
        aggregations["category"] = ("category", "first")

    result = (
        df.groupby("product_id")
        .agg(**aggregations)
        .reset_index()
        .sort_values("product_id")
    )

    return [
        {
            "product_id": str(row["product_id"]),
            "average_inventory": round(float(row["average_inventory"]), 2),
            "total_demand": float(row["total_demand"])
                if "total_demand" in result.columns else 0,
            "category": str(row["category"])
                if "category" in result.columns else "Not provided",
        }
        for _, row in result.iterrows()
    ]


@app.get("/api/analytics")
def analytics(
    product: str = Query("All"),
    category: str = Query("All"),
    store: str = Query("All"),
    region: str = Query("All"),
    dataset_id: str | None = Query(None),
):
    df = get_filtered_data(
        product, category, store, region, dataset_id=dataset_id
    )

    if df.empty:
        return {
            "region_demand": [],
            "region_sales": [],
            "category_sales": [],
            "store_sales": [],
            "product_demand": [],
            "monthly_trend": [],
            "top_products": [],
            "bottom_products": [],
        }

    region_demand = records_by_group(
        df, "region", "demand", "demand"
    )
    region_sales = records_by_group(
        df, "region", "units_sold", "units_sold"
    )
    category_sales = records_by_group(
        df, "category", "units_sold", "units_sold"
    )
    store_sales = records_by_group(
        df, "store_id", "units_sold", "units_sold"
    )
    product_demand = records_by_group(
        df, "product_id", "demand", "demand"
    )

    monthly = df.copy()
    monthly["month"] = monthly["date"].dt.to_period("M").astype(str)

    monthly_columns = [
        col for col in ["demand", "units_sold"]
        if col in monthly.columns
    ]

    if monthly_columns:
        monthly_result = (
            monthly.groupby("month", as_index=False)[monthly_columns]
            .sum()
            .sort_values("month")
        )
        monthly_trend = monthly_result.to_dict(orient="records")
    else:
        monthly_trend = []

    return {
        "region_demand": region_demand,
        "region_sales": region_sales,
        "category_sales": category_sales,
        "store_sales": store_sales,
        "product_demand": product_demand,
        "monthly_trend": monthly_trend,
        "top_products": product_demand[:5],
        "bottom_products": list(reversed(product_demand[-5:])),
    }
from backend.ai_routes import create_ai_router

app.include_router(
    create_ai_router(
        get_filtered_data,
        persist_forecast=save_forecast_run,
        persist_run=save_ai_run,
    )
)
