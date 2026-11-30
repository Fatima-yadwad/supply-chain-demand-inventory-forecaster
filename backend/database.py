import os
import json
import uuid
from pathlib import Path

import pandas as pd
from dotenv import load_dotenv
from sqlalchemy import create_engine, text


load_dotenv(Path(__file__).resolve().parent / ".env")
load_dotenv(Path(__file__).resolve().parent.parent / ".env")

DATABASE_URL = os.getenv("DATABASE_URL")
SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_SERVICE_ROLE_KEY = os.getenv("SUPABASE_SERVICE_ROLE_KEY")

engine = None
if DATABASE_URL:
    engine = create_engine(DATABASE_URL, pool_pre_ping=True)


def database_available():
    return engine is not None


def get_connection():
    if engine is None:
        raise RuntimeError(
            "DATABASE_URL is not configured. Set it in backend/.env "
            "before database persistence can be used."
        )
    return engine.begin()


def persist_dataset(dataset_id, name, source_type, frame, summary):
    if engine is None:
        return {"persisted": False, "reason": "DATABASE_URL is not configured."}
    try:
        with engine.begin() as connection:
            connection.execute(
                text("select pg_advisory_xact_lock(hashtext(:dataset_id))"),
                {"dataset_id": dataset_id},
            )
            existing = connection.execute(
                text(
                    "select record_count from public.datasets "
                    "where dataset_id = :dataset_id"
                ),
                {"dataset_id": dataset_id},
            ).first()
            if existing:
                persisted_count = connection.execute(
                    text(
                        "select count(*) from public.sales_history "
                        "where dataset_id = :dataset_id"
                    ),
                    {"dataset_id": dataset_id},
                ).scalar_one()
                if persisted_count != summary["records"]:
                    raise RuntimeError(
                        "Dataset ID already exists with "
                        f"{persisted_count} sales rows; expected "
                        f"{summary['records']}. No rows were changed."
                    )
                return {
                    "persisted": True,
                    "duplicate": True,
                    "records": persisted_count,
                    "reason": "Dataset already exists; no duplicate rows were inserted.",
                }

            connection.execute(text("""
                insert into public.datasets (
                  dataset_id, name, source_type, record_count,
                  date_start, date_end, target_column, inventory_available,
                  forecast_ready, upload_metadata
                ) values (
                  :dataset_id, :name, :source_type, :records,
                  :date_start, :date_end, :target_column, false, true,
                  CAST(:metadata AS jsonb)
                )
            """), {
                "dataset_id": dataset_id,
                "name": name,
                "source_type": source_type,
                "records": summary["records"],
                "date_start": summary["date_start"],
                "date_end": summary["date_end"],
                "target_column": "sales",
                "metadata": json.dumps(summary, default=str),
            })

            stores = frame[["store_id", "region"]].drop_duplicates("store_id")
            store_rows = [
                {
                    "store_id": str(row.store_id),
                    "region": None if pd.isna(row.region) else str(row.region),
                }
                for row in stores.itertuples(index=False)
            ]
            if store_rows:
                connection.execute(text("""
                    insert into public.stores (store_id, region)
                    values (:store_id, :region)
                    on conflict (store_id) do nothing
                """), store_rows)

            products = frame[["product_id"]].drop_duplicates("product_id")
            product_rows = [
                {"product_id": str(product_id)}
                for product_id in products["product_id"]
            ]
            if product_rows:
                connection.execute(text("""
                    insert into public.products (product_id)
                    values (:product_id)
                    on conflict (product_id) do nothing
                """), product_rows)

            source_columns = {
                "sales_date": "sales_date",
                "store_id": "store_id",
                "product_id": "product_id",
                "category": "category",
                "region": "region",
                "units_sold": "units_sold",
                "promotion": "promotion",
                "demand": "demand",
                "transactions": "transactions",
                "oil_price": "oil_price",
                "store_city": "city",
                "store_type": "store_type",
                "store_cluster": "store_cluster",
            }
            insert_sql = text("""
                insert into public.sales_history (
                  dataset_id, sales_date, store_id, product_id, category, region,
                  inventory_level, units_sold, units_ordered, price, discount,
                  weather_condition, promotion, competitor_pricing, seasonality,
                  epidemic, demand, transactions, oil_price, is_holiday,
                  store_city, store_type, store_cluster
                ) values (
                  :dataset_id, :sales_date, :store_id, :product_id, :category,
                  :region, :inventory_level, :units_sold, :units_ordered, :price,
                  :discount, :weather_condition, :promotion, :competitor_pricing,
                  :seasonality, :epidemic, :demand, :transactions, :oil_price,
                  :is_holiday, :store_city, :store_type, :store_cluster
                )
                on conflict do nothing
            """)

            for start in range(0, len(frame), 1000):
                batch = frame.iloc[start:start + 1000]
                records = []
                for row in batch.itertuples(index=False):
                    source = row._asdict()
                    record = {
                        "dataset_id": dataset_id,
                        "inventory_level": None,
                        "units_ordered": None,
                        "price": None,
                        "discount": None,
                        "weather_condition": None,
                        "competitor_pricing": None,
                        "seasonality": None,
                        "epidemic": None,
                        "is_holiday": bool(
                            pd.notna(source.get("holiday_type"))
                        ),
                    }
                    for target, source_column in source_columns.items():
                        value = source.get(source_column)
                        if pd.isna(value):
                            value = None
                        elif hasattr(value, "item"):
                            value = value.item()
                        if target == "sales_date" and value is not None:
                            value = pd.Timestamp(value).date()
                        elif target in {"store_id", "product_id", "category", "region", "store_city", "store_type"} and value is not None:
                            value = str(value)
                        record[target] = value
                    records.append(record)
                connection.execute(insert_sql, records)

            actual_count = connection.execute(
                text(
                    "select count(*) from public.sales_history "
                    "where dataset_id = :dataset_id"
                ),
                {"dataset_id": dataset_id},
            ).scalar_one()
            if actual_count != summary["records"]:
                raise RuntimeError(
                    f"Inserted {actual_count} of {summary['records']} sales rows. "
                    "Transaction rolled back."
                )
    except Exception as error:
        return {
            "persisted": False,
            "reason": f"Database persistence failed: {type(error).__name__}: {error}",
        }
    return {
        "persisted": True,
        "duplicate": False,
        "records": actual_count,
        "reason": None,
    }


def apply_migration():
    if engine is None:
        return {"applied": False, "reason": "DATABASE_URL is not configured."}
    migration = Path(__file__).resolve().parent.parent / "migrations" / "001_supabase_supplyiq.sql"
    if not migration.exists():
        return {"applied": False, "reason": "Migration file not found."}
    try:
        with engine.begin() as connection:
            sql = migration.read_text(encoding="utf-8")
            for statement in (item.strip() for item in sql.split(";")):
                if statement:
                    connection.execute(text(statement))
        return {"applied": True, "reason": None}
    except Exception as error:
        return {"applied": False, "reason": str(error)}


def list_datasets():
    if engine is None:
        return []
    with engine.connect() as connection:
        rows = connection.execute(text("""
            select dataset_id as id, name, source_type,
                   'completed' as status, record_count,
                   null::integer as store_count,
                   null::integer as product_family_count,
                   date_start, date_end, upload_metadata as metadata, created_at
            from public.datasets
            order by created_at desc
        """)).mappings()
        return [dict(row) for row in rows]


def get_sales_records(dataset_id, limit=100, offset=0):
    if engine is None:
        return []
    with engine.connect() as connection:
        rows = connection.execute(text("""
            select id, sales_date, store_id, product_id, category, region,
                   demand, units_sold, promotion, transactions, oil_price,
                   store_city as city, store_type, store_cluster, is_holiday
            from public.sales_history
            where dataset_id = :dataset_id
            order by sales_date, store_id, product_id
            limit :limit offset :offset
        """), {
            "dataset_id": dataset_id,
            "limit": min(max(limit, 1), 1000),
            "offset": max(offset, 0),
        }).mappings()
        return [dict(row) for row in rows]


def load_dataset_frame(dataset_id, max_rows=250000):
    if engine is None:
        return pd.DataFrame()
    with engine.connect() as connection:
        rows = connection.execute(text("""
            select sales_date as date, store_id, product_id, category, region,
                   demand, units_sold, promotion, transactions, oil_price,
                   store_city as city, store_type, store_cluster, is_holiday
            from public.sales_history
            where dataset_id = :dataset_id
            order by sales_date, store_id, product_id
            limit :limit
        """), {"dataset_id": dataset_id, "limit": max_rows}).mappings()
        return pd.DataFrame([dict(row) for row in rows])


def save_ai_run(dataset_id, run_type, parameters, response):
    if engine is None:
        return None
    import uuid
    run_id = str(uuid.uuid4())
    import json
    try:
        with engine.begin() as connection:
            connection.execute(text("""
            insert into public.ai_runs (
              run_id, dataset_id, run_type, status, filters, result_json
            ) values (
              CAST(:id AS uuid), :dataset_id, :run_type, 'completed',
              CAST(:parameters AS jsonb), CAST(:response AS jsonb)
            )
            """), {
            "id": run_id,
            "dataset_id": dataset_id,
            "run_type": run_type,
            "parameters": json.dumps(parameters, default=str),
            "response": json.dumps(response, default=str),
            })
            for anomaly in response.get("anomalies", []):
                connection.execute(text("""
                insert into public.ai_anomalies (
                  run_id, anomaly_date, store_id, product_id,
                  actual_demand, rolling_average, spike_score, severity
                ) values (
                  CAST(:run_id AS uuid), :anomaly_date, :store_id, :product_id,
                  :actual_demand, :rolling_average, :spike_score, :severity
                )
                """), {
                "run_id": run_id,
                "anomaly_date": anomaly.get("date"),
                "store_id": anomaly.get("store_id"),
                "product_id": anomaly.get("product_id"),
                "actual_demand": anomaly.get("actual_demand"),
                "rolling_average": anomaly.get("rolling_average"),
                "spike_score": anomaly.get("spike_score"),
                "severity": anomaly.get("severity"),
                })
            for insight in response.get("insights", []):
                connection.execute(text("""
                insert into public.ai_insights (
                  run_id, insight_type, severity, message
                ) values (CAST(:run_id AS uuid), :type, :severity, :message)
                """), {
                "run_id": run_id,
                "type": insight.get("type"),
                "severity": insight.get("severity"),
                "message": insight.get("message"),
                })
    except Exception as error:
        print(f"AI run persistence skipped: {type(error).__name__}: {error}")
        return None
    return run_id


def save_forecast_run(dataset_id, run_type, parameters, response):
    run_id = save_ai_run(dataset_id, run_type, parameters, response)
    if not run_id:
        return None
    forecast = response.get("forecast", [])
    selected_model = response.get("selected_model")
    horizon = int(response.get("forecast_horizon", len(forecast)))
    metrics = response.get("validation_metrics", {})
    try:
        with engine.begin() as connection:
            for item in forecast:
                connection.execute(text("""
                    insert into public.forecast_results (
                      run_id, forecast_date,
                      predicted_demand, lower_bound, upper_bound
                    ) values (
                      CAST(:run_id AS uuid), :forecast_date,
                      :predicted_demand, :lower_bound, :upper_bound
                    )
                """), {
                    "run_id": run_id,
                    "forecast_date": item["date"],
                    "predicted_demand": item["predicted_demand"],
                    "lower_bound": item.get("lower_bound"),
                    "upper_bound": item.get("upper_bound"),
                })
            for model_name, values in metrics.items():
                connection.execute(text("""
                    insert into public.model_metrics (
                      run_id, model_name, mae, rmse, wape
                    ) values (
                      CAST(:run_id AS uuid), :model_name, :mae, :rmse, :wape
                    )
                """), {
                    "run_id": run_id,
                    "model_name": model_name,
                    "mae": values.get("mae"),
                    "rmse": values.get("rmse"),
                    "wape": values.get("wape"),
                })
    except Exception as error:
        print(f"Forecast persistence skipped: {type(error).__name__}: {error}")
        return None
    return run_id


def list_ai_runs(dataset_id):
    if engine is None:
        return []
    with engine.connect() as connection:
        rows = connection.execute(text("""
            select run_id as id, dataset_id, run_type, filters as parameters,
                   result_json as response, status, created_at
            from public.ai_runs
            where (:dataset_id = '' or dataset_id = :dataset_id)
            order by created_at desc
        """), {"dataset_id": dataset_id or ""}).mappings()
        return [dict(row) for row in rows]


def list_table(dataset_id, table, limit=500):
    allowed = {
        "forecast-results": ("public.forecast_results", "forecast_date"),
        "model-metrics": ("public.model_metrics", "id"),
        "insights": ("public.ai_insights", "id"),
        "anomalies": ("public.ai_anomalies", "id"),
        "reports": ("public.reports", "created_at"),
    }
    if table not in allowed:
        raise ValueError("Unknown result table.")
    table_name, order_column = allowed[table]
    if engine is None:
        return []
    if table == "forecast-results":
        sql = text("""
            select fr.* from public.forecast_results fr
            join public.ai_runs ar on ar.run_id = fr.run_id
            where ar.dataset_id = :dataset_id
            order by fr.id desc limit :limit
        """)
    elif table == "reports":
        sql = text("""
            select * from public.reports
            where dataset_id = :dataset_id
            order by created_at desc limit :limit
        """)
    else:
        sql = text(
            f"select * from {table_name} "
            "where run_id in "
            "(select run_id from public.ai_runs where dataset_id = :dataset_id) "
            f"order by {order_column} desc limit :limit"
        )
    with engine.connect() as connection:
        rows = connection.execute(sql, {
            "dataset_id": dataset_id,
            "limit": min(max(limit, 1), 1000),
        }).mappings()
        return [dict(row) for row in rows]
