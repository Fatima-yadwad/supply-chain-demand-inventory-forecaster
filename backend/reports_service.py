import uuid
from pathlib import Path

import pandas as pd
from openpyxl import Workbook
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas
from sqlalchemy import text

from backend.database import engine


OUTPUT_DIR = Path(__file__).resolve().parent.parent / "outputs" / "reports"
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)


def generate_report_files(dataset_id, name, frame, ai_summary=None):
    ai_summary = ai_summary or {}
    report_id = uuid.uuid4().hex
    excel_path = OUTPUT_DIR / f"{dataset_id}_{report_id}.xlsx"
    pdf_path = OUTPUT_DIR / f"{dataset_id}_{report_id}.pdf"

    workbook = Workbook()
    overview = workbook.active
    overview.title = "Overview"
    overview.append(["SupplyIQ Dataset Report"])
    overview.append(["Dataset", name])
    overview.append(["Dataset ID", dataset_id])
    overview.append(["Sales records", len(frame)])
    overview.append(["Stores", int(frame["store_id"].nunique())])
    overview.append(["Product families", int(frame["product_family"].nunique())])
    overview.append(["Date start", frame["date"].min().strftime("%Y-%m-%d")])
    overview.append(["Date end", frame["date"].max().strftime("%Y-%m-%d")])
    overview.append(["Inventory analysis", "Unavailable - Kaggle dataset has no inventory quantities"])

    sales = workbook.create_sheet("Sales Summary")
    sales.append(["Date", "Store", "Product family", "Demand", "Transactions", "Oil price"])
    for _, row in frame[
        ["date", "store_id", "product_family", "demand", "transactions", "oil_price"]
    ].head(50000).iterrows():
        sales.append([
            pd.Timestamp(row["date"]).strftime("%Y-%m-%d"),
            str(row["store_id"]),
            str(row["product_family"]),
            float(row["demand"]),
            None if pd.isna(row["transactions"]) else float(row["transactions"]),
            None if pd.isna(row["oil_price"]) else float(row["oil_price"]),
        ])
    workbook.save(excel_path)

    pdf = canvas.Canvas(str(pdf_path), pagesize=letter)
    width, height = letter
    y = height - 50
    pdf.setFont("Helvetica-Bold", 16)
    pdf.drawString(50, y, "SupplyIQ Kaggle Dataset Report")
    y -= 35
    pdf.setFont("Helvetica", 10)
    lines = [
        f"Dataset: {name}",
        f"Dataset ID: {dataset_id}",
        f"Sales records: {len(frame)}",
        f"Stores: {frame['store_id'].nunique()}",
        f"Product families: {frame['product_family'].nunique()}",
        f"Date range: {frame['date'].min().strftime('%Y-%m-%d')} to {frame['date'].max().strftime('%Y-%m-%d')}",
        f"Inventory analysis: unavailable - no stock quantities are present.",
        "Forecast target: sales-based demand.",
        f"AI summary: {ai_summary.get('summary', 'No AI run summary recorded.')}",
    ]
    for line in lines:
        pdf.drawString(50, y, line[:110])
        y -= 20
        if y < 50:
            pdf.showPage()
            y = height - 50
    pdf.save()

    if engine is not None:
        with engine.begin() as connection:
            for report_format, path in (("pdf", pdf_path), ("xlsx", excel_path)):
                connection.execute(text("""
                    insert into public.reports (
                      report_id, dataset_id, report_type, file_name, storage_path, file_format
                    ) values (
                      :id, :dataset_id, 'dataset_ai_report', :file_name, :path, :format
                    )
                """), {
                    "id": uuid.uuid4().hex,
                    "dataset_id": dataset_id,
                    "format": report_format,
                    "path": str(path),
                    "file_name": path.name,
                    "metadata": '{"storage":"Supabase Storage not configured; local report file available"}',
                })

    return {
        "report_id": report_id,
        "pdf": str(pdf_path),
        "xlsx": str(excel_path),
    }
