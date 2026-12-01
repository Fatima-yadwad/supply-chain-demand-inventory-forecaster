import hashlib
import io
import time

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from src.ai.forecasting_service import forecast_demand
import backend.main as backend_main
from backend.main import DATA_FILE, app


@pytest.mark.parametrize("horizon", [7, 15, 30])
def test_forecast_separates_historical_actuals_from_predictions(horizon):
    dates = pd.date_range("2024-01-01", periods=28, freq="D")
    data = pd.DataFrame({
        "date": dates,
        "demand": [10 + (index % 7) for index in range(len(dates))],
    })

    result = forecast_demand(data, horizon)

    assert len(result["historical"]) == 28
    assert len(result["forecast"]) == horizon
    assert result["historical"][-1]["date"] == "2024-01-28"
    assert result["forecast"][0]["date"] == "2024-01-29"
    assert "actual_demand" in result["historical"][0]
    assert "predicted_demand" in result["forecast"][0]
    assert result["selected_model"] in result["validation_metrics"]


def test_forecast_rejects_unsupported_horizon():
    data = pd.DataFrame({
        "date": pd.date_range("2024-01-01", periods=14, freq="D"),
        "demand": [10] * 14,
    })

    with pytest.raises(ValueError, match="horizon must be 7, 15 or 30"):
        forecast_demand(data, 10)


def test_forecast_compares_lagged_features_with_recursive_validation():
    dates = pd.date_range("2023-01-01", periods=210, freq="D")
    data = pd.DataFrame({
        "date": dates,
        "demand": [
            80 + date.dayofweek * 8 + date.month * 2 + index * 0.1
            for index, date in enumerate(dates)
        ],
        "promotion": [int(index % 9 == 0) for index in range(len(dates))],
        "is_holiday": [int(index % 31 == 0) for index in range(len(dates))],
    })

    result = forecast_demand(data, horizon=15)

    assert "HistGradientBoosting" in result["validation_metrics"]
    assert result["validation_method"].startswith("Chronological holdout")
    assert len(result["forecast"]) == 15
    assert result["forecast_trend"] in {
        "increasing",
        "decreasing",
        "stable",
    }


def _csv_content(days=35, include_inventory=True):
    rows = []
    for date in pd.date_range("2024-01-01", periods=days, freq="D"):
        row = {
            "Date": date.strftime("%Y-%m-%d"),
            "Store ID": "Store-1",
            "Product ID": "Product-1",
            "Category": "Food",
            "Region": "North",
            "Units Sold": 10 + date.day % 5,
        }
        if include_inventory:
            row["Inventory Level"] = 100
        rows.append(row)
    return pd.DataFrame(rows).to_csv(index=False).encode("utf-8")


def _upload(client, content, filename="session-data.csv"):
    return client.post(
        "/api/datasets/upload",
        files={"file": (filename, content, "text/csv")},
    )


def test_large_csv_upload_uses_background_job_without_truncation():
    client = TestClient(app)
    padding = b"x" * (20 * 1024 * 1024 + 1)
    content = (
        b"Date,Store ID,Product ID,Demand,Description\n"
        b"2024-01-01,Store-1,Product-1,10,"
        + padding
        + b"\n"
    )

    response = _upload(client, content, "large-session-data.csv")

    assert response.status_code == 202
    initial_job = response.json()
    assert initial_job["job_id"]

    deadline = time.monotonic() + 30
    job = initial_job
    while job["status"] in {"queued", "processing"}:
        assert time.monotonic() < deadline, "Large CSV job did not finish in time."
        time.sleep(0.05)
        job_response = client.get(
            f"/api/datasets/upload-jobs/{initial_job['job_id']}"
        )
        assert job_response.status_code == 200
        job = job_response.json()

    assert job["status"] == "completed", job.get("error")
    dataset_id = job["dataset"]["dataset_id"]
    dataset = backend_main.load_data(dataset_id)
    assert len(dataset) == 1
    assert len(dataset.loc[0, "description"]) == len(padding)


def test_uploaded_dataset_drives_filtered_forecasts_inventory_and_reports():
    client = TestClient(app)
    original_hash = hashlib.sha256(DATA_FILE.read_bytes()).hexdigest()

    upload = _upload(client, _csv_content())
    assert upload.status_code == 201
    metadata = upload.json()
    dataset_id = metadata["dataset_id"]
    assert metadata["forecast_ready"] is True
    assert metadata["inventory_available"] is True

    filters = client.get(
        "/api/filters", params={"dataset_id": dataset_id}
    )
    assert filters.status_code == 200
    assert filters.json()["products"] == ["Product-1"]

    for horizon in [7, 15, 30]:
        response = client.get(
            "/api/ai/forecast",
            params={"dataset_id": dataset_id, "horizon": horizon},
        )
        assert response.status_code == 200
        result = response.json()
        assert len(result["forecast"]) == horizon
        assert result["data_source"] == "Uploaded dataset"
        assert result["selected_model"] in result["validation_metrics"]

    weekly = client.get(
        "/api/ai/reports/weekly",
        params={"dataset_id": dataset_id, "region": "North"},
    )
    assert weekly.status_code == 200
    assert weekly.json()["period"]["complete"] is True
    assert len(weekly.json()["forecast"]["predictions"]) == 7
    assert weekly.json()["inventory_risk"]["available"] is True

    monthly = client.get(
        "/api/ai/reports/monthly",
        params={"dataset_id": dataset_id, "store": "Store-1"},
    )
    assert monthly.status_code == 200
    assert monthly.json()["latest_actual_month"]["complete"] is False
    assert len(monthly.json()["forecast_30_days"]["predictions"]) == 30

    replenishment = client.get(
        "/api/ai/replenishment",
        params={"dataset_id": dataset_id, "product": "Product-1"},
    )
    assert replenishment.status_code == 200
    assert replenishment.json()["forecast_model"]
    assert hashlib.sha256(DATA_FILE.read_bytes()).hexdigest() == original_hash


def test_upload_rejects_invalid_data_and_marks_short_history():
    client = TestClient(app)

    missing_columns = _upload(
        client,
        b"Date,Store ID,Product ID\n2024-01-01,S1,P1\n",
    )
    assert missing_columns.status_code == 422
    assert "Demand (or Units Sold)" in missing_columns.json()["detail"]

    invalid_dates = _upload(
        client,
        b"Date,Store ID,Product ID,Demand\nnot-a-date,S1,P1,5\n",
    )
    assert invalid_dates.status_code == 422
    assert "invalid date" in invalid_dates.json()["detail"]

    negative_demand = _upload(
        client,
        b"Date,Store ID,Product ID,Demand\n2024-01-01,S1,P1,-1\n",
    )
    assert negative_demand.status_code == 422
    assert "negative demand" in negative_demand.json()["detail"]

    short_upload = _upload(client, _csv_content(days=7))
    assert short_upload.status_code == 201
    metadata = short_upload.json()
    assert metadata["forecast_ready"] is False
    forecast = client.get(
        "/api/ai/forecast",
        params={"dataset_id": metadata["dataset_id"], "horizon": 7},
    )
    assert forecast.status_code == 400
    assert "14 distinct historical dates" in forecast.json()["detail"]

    invalid_numeric = _upload(
        client,
        b"Date,Store ID,Product ID,Demand\n2024-01-01,S1,P1,not-a-number\n",
    )
    assert invalid_numeric.status_code == 422
    assert "invalid numeric" in invalid_numeric.json()["detail"]


def test_upload_removes_exact_duplicates_and_applies_all_filter_dimensions():
    client = TestClient(app)
    rows = []
    for date in pd.date_range("2024-01-01", periods=21, freq="D"):
        rows.extend([
            {
                "Date": date.strftime("%Y-%m-%d"),
                "Store ID": "Store-1",
                "Product ID": "Product-1",
                "Category": "Food",
                "Region": "North",
                "Demand": 5,
            },
            {
                "Date": date.strftime("%Y-%m-%d"),
                "Store ID": "Store-2",
                "Product ID": "Product-2",
                "Category": "Home",
                "Region": "South",
                "Demand": 20,
            },
        ])
    data = pd.DataFrame(rows)
    data = pd.concat([data, data.iloc[[0]]], ignore_index=True)
    content = data.to_csv(index=False).encode("utf-8")

    upload = _upload(client, content)
    assert upload.status_code == 201
    metadata = upload.json()
    assert metadata["duplicate_rows_removed"] == 1
    assert metadata["records"] == 42

    response = client.get(
        "/api/demand",
        params={
            "dataset_id": metadata["dataset_id"],
            "product": "Product-1",
            "category": "Food",
            "store": "Store-1",
            "region": "North",
        },
    )
    assert response.status_code == 200
    assert len(response.json()) == 21
    assert all(item["demand"] == 5 for item in response.json())

    no_match = client.get(
        "/api/overview",
        params={
            "dataset_id": metadata["dataset_id"],
            "product": "Product-1",
            "category": "Home",
            "store": "Store-1",
            "region": "North",
        },
    )
    assert no_match.status_code == 200
    assert no_match.json()["total_records"] == 0


def test_inventory_absence_is_reported_without_blocking_demand_insights():
    client = TestClient(app)
    upload = _upload(
        client, _csv_content(days=21, include_inventory=False)
    )
    assert upload.status_code == 201
    dataset_id = upload.json()["dataset_id"]

    overview = client.get(
        "/api/overview", params={"dataset_id": dataset_id}
    )
    assert overview.status_code == 200
    assert overview.json()["average_inventory"] is None
    assert overview.json()["inventory_available"] is False

    insights = client.get(
        "/api/ai/insights", params={"dataset_id": dataset_id}
    )
    assert insights.status_code == 200
    assert insights.json()["inventory_available"] is False
    assert any(
        item["type"] == "Inventory analysis unavailable"
        for item in insights.json()["insights"]
    )

    risk = client.get(
        "/api/ai/inventory-risk", params={"dataset_id": dataset_id}
    )
    assert risk.status_code == 422
    assert "Inventory Level" in risk.json()["detail"]


def test_missing_inventory_values_disable_inventory_recommendations():
    client = TestClient(app)
    data = pd.read_csv(io.BytesIO(_csv_content(days=21)))
    data.loc[0, "Inventory Level"] = None
    upload = _upload(
        client, data.to_csv(index=False).encode("utf-8")
    )
    assert upload.status_code == 201
    metadata = upload.json()
    assert metadata["inventory_available"] is False
    assert "missing in 1 row" in metadata["inventory_issue"]

    replenishment = client.get(
        "/api/ai/replenishment",
        params={"dataset_id": metadata["dataset_id"]},
    )
    assert replenishment.status_code == 422
    assert "missing or invalid" in replenishment.json()["detail"]


def test_historical_ai_endpoints_use_real_data_and_selected_filters():
    client = TestClient(app)
    filters = {
        "product": "P0001",
        "category": "Electronics",
        "store": "S001",
        "region": "North",
    }

    filter_response = client.get("/api/filters")
    assert filter_response.status_code == 200
    assert "P0001" in filter_response.json()["products"]

    for horizon in [7, 15, 30]:
        response = client.get(
            "/api/ai/forecast",
            params={**filters, "horizon": horizon},
        )
        assert response.status_code == 200
        result = response.json()
        assert result["data_source"] == "Historical dataset"
        assert result["forecast_horizon"] == horizon
        assert len(result["forecast"]) == horizon
        assert len(result["historical"]) > 0
        assert result["forecast"][0]["date"] > result["historical"][-1]["date"]
        assert result["selected_model"] in result["validation_metrics"]

    inventory = client.get("/api/ai/inventory-risk", params=filters)
    assert inventory.status_code == 200
    assert inventory.json()["count"] == 1
    risk = inventory.json()["results"][0]
    assert risk["current_stock_estimate"] >= 0
    assert risk["average_daily_demand"] > 0
    assert risk["stock_coverage_days"] is not None
    assert risk["risk_level"] in {"Critical", "High", "Medium", "Low", "Overstock"}

    replenishment = client.get("/api/ai/replenishment", params=filters)
    assert replenishment.status_code == 200
    assert replenishment.json()["count"] > 0
    recommendation = replenishment.json()["recommendations"][0]
    assert recommendation["recommended_reorder_quantity"] > 0
    assert recommendation["stock_coverage_days"] is not None

    anomalies = client.get("/api/ai/anomalies", params=filters)
    assert anomalies.status_code == 200
    assert anomalies.json()["count"] > 0
    anomaly = anomalies.json()["anomalies"][0]
    assert anomaly["product_id"] == "P0001"
    assert anomaly["store_id"] == "S001"
    assert anomaly["actual_demand"] > anomaly["expected_demand"]
    assert anomaly["explanation"]

    insights = client.get("/api/ai/insights", params=filters)
    assert insights.status_code == 200
    assert "760 historical records" in insights.json()["summary"]
    assert insights.json()["insights"]

    weekly = client.get("/api/ai/reports/weekly", params=filters)
    assert weekly.status_code == 200
    assert len(weekly.json()["forecast"]["predictions"]) == 7

    monthly = client.get("/api/ai/reports/monthly", params=filters)
    assert monthly.status_code == 200
    assert len(monthly.json()["forecast_30_days"]["predictions"]) == 30


def test_ai_filters_accept_multiple_selected_values():
    client = TestClient(app)
    response = client.get(
        "/api/ai/inventory-risk",
        params={
            "product": "P0001,P0002",
            "category": "Electronics,Clothing",
            "store": "S001",
            "region": "North",
        },
    )

    assert response.status_code == 200
    results = response.json()["results"]
    assert len(results) == 2
    assert {item["product_id"] for item in results} == {"P0001", "P0002"}


def test_uploaded_dataset_activity_refreshes_ttl_and_expiration_is_reported(
    monkeypatch,
):
    monkeypatch.setattr(backend_main, "uploaded_datasets", {})
    monkeypatch.setattr(
        backend_main, "load_dataset_frame", lambda _dataset_id: pd.DataFrame()
    )
    client = TestClient(app)

    upload = _upload(client, _csv_content())
    assert upload.status_code == 201
    dataset_id = upload.json()["dataset_id"]
    entry = backend_main.uploaded_datasets[dataset_id]
    original_expiry = entry["expires_at"]

    active_response = client.get(
        "/api/filters", params={"dataset_id": dataset_id}
    )
    assert active_response.status_code == 200
    assert entry["expires_at"] > original_expiry

    entry["expires_at"] = time.monotonic() - 1
    expired_response = client.get(
        "/api/filters", params={"dataset_id": dataset_id}
    )
    assert expired_response.status_code == 404
    assert "session has expired" in expired_response.json()["detail"]
    assert dataset_id not in backend_main.uploaded_datasets


def test_dataset_history_includes_memory_uploads_when_database_has_rows(
    monkeypatch,
):
    monkeypatch.setattr(backend_main, "uploaded_datasets", {})
    monkeypatch.setattr(
        backend_main,
        "list_datasets",
        lambda: [{"id": "database-dataset", "name": "Persisted dataset"}],
    )
    client = TestClient(app)

    upload = _upload(client, _csv_content())
    assert upload.status_code == 201
    uploaded_id = upload.json()["dataset_id"]

    history = client.get("/api/datasets")
    assert history.status_code == 200
    history_ids = {dataset["id"] for dataset in history.json()}
    assert history_ids == {"database-dataset", uploaded_id}


def test_startup_loads_default_dataset_and_exposes_metadata_without_database(
    monkeypatch,
):
    monkeypatch.setattr(
        backend_main,
        "apply_migration",
        lambda: {"applied": False, "reason": "DATABASE_URL is not configured."},
    )
    monkeypatch.setattr(backend_main, "default_dataset", None)
    monkeypatch.setattr(backend_main, "default_dataset_metadata", None)

    with TestClient(app) as client:
        health = client.get("/api/health")
        dataset = client.get("/api/datasets/default")
        filters = client.get("/api/filters")
        overview = client.get("/api/overview")

    assert health.status_code == 200
    assert health.json()["dataset_available"] is True
    metadata = health.json()["default_dataset"]
    assert metadata["records"] == 76_000
    assert metadata["stores"] == 5
    assert metadata["product_families"] == 20
    assert metadata["categories"] == 5
    assert metadata["date_start"] == "2022-01-01"
    assert metadata["date_end"] == "2024-01-30"
    assert metadata["inventory_available"] is True
    assert dataset.status_code == 200
    assert dataset.json() == metadata
    assert filters.json()["products"] == [
        f"P{index:04}" for index in range(1, 21)
    ]
    assert overview.json()["total_records"] == 76_000
    assert overview.json()["inventory_available"] is True


def test_unfiltered_default_dataset_returns_actual_ai_and_report_results():
    client = TestClient(app)

    forecast = client.get("/api/ai/forecast", params={"horizon": 7})
    assert forecast.status_code == 200
    assert len(forecast.json()["forecast"]) == 7
    assert forecast.json()["selected_model"] in forecast.json()["validation_metrics"]

    performance = client.get("/api/ai/model-performance")
    assert performance.status_code == 200
    assert performance.json()["selected_metrics"]["mae"] > 0

    inventory = client.get("/api/ai/inventory-risk")
    assert inventory.status_code == 200
    assert inventory.json()["count"] == len(inventory.json()["results"]) > 0

    replenishment = client.get("/api/ai/replenishment")
    assert replenishment.status_code == 200
    assert replenishment.json()["count"] == len(
        replenishment.json()["recommendations"]
    ) > 0

    anomalies = client.get("/api/ai/anomalies")
    assert anomalies.status_code == 200
    assert anomalies.json()["count"] == len(anomalies.json()["anomalies"]) > 0

    insights = client.get("/api/ai/insights")
    assert insights.status_code == 200
    assert insights.json()["insights"]
    assert "76000 historical records" in insights.json()["summary"]

    weekly = client.get("/api/ai/reports/weekly")
    assert weekly.status_code == 200
    assert weekly.json()["period"]["actual_demand_total"] > 0
    assert len(weekly.json()["forecast"]["predictions"]) == 7

    monthly = client.get("/api/ai/reports/monthly")
    assert monthly.status_code == 200
    assert monthly.json()["monthly_summary"]
    assert len(monthly.json()["forecast_30_days"]["predictions"]) == 30


def test_failed_upload_and_expired_upload_leave_default_dataset_available():
    client = TestClient(app)
    original_hash = hashlib.sha256(DATA_FILE.read_bytes()).hexdigest()

    failed_upload = _upload(
        client,
        b"Date,Store ID,Product ID\n2024-01-01,S1,P1\n",
    )
    assert failed_upload.status_code == 422
    assert client.get("/api/overview").json()["total_records"] == 76_000
    assert hashlib.sha256(DATA_FILE.read_bytes()).hexdigest() == original_hash

    valid_upload = _upload(client, _csv_content())
    assert valid_upload.status_code == 201
    dataset_id = valid_upload.json()["dataset_id"]
    assert client.get(
        "/api/overview", params={"dataset_id": dataset_id}
    ).json()["total_records"] == 35
    assert client.get("/api/overview").json()["total_records"] == 76_000

    backend_main.uploaded_datasets[dataset_id]["expires_at"] = (
        time.monotonic() - 1
    )
    assert client.get(
        f"/api/datasets/{dataset_id}"
    ).status_code == 404
    fallback = client.get("/api/datasets/default")
    assert fallback.status_code == 200
    assert fallback.json()["records"] == 76_000
    assert client.get("/api/overview").json()["total_records"] == 76_000
    assert hashlib.sha256(DATA_FILE.read_bytes()).hexdigest() == original_hash
