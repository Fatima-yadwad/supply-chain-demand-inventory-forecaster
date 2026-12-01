# SupplyIQ – Supply Chain Demand & Inventory Forecaster

## Project Overview

SupplyIQ is an AI-powered supply chain analytics and inventory forecasting platform designed to analyze historical demand, predict future demand, identify inventory risks, and generate replenishment recommendations.

The platform supports historical dataset analysis and uploaded CSV datasets.

## Key Features

### 1. Supply Chain Dashboard

- Overall supply chain performance.
- Product, category, store, and regional analysis.
- Interactive dashboard filters.
- Historical sales and demand visualization.

### 2. AI Demand Forecasting

- 7-day, 15-day, and 30-day demand forecasting.
- Lag-feature gradient boosting, SARIMAX, and seasonal-naive forecasting.
- Demand lags (7, 14, and 28 days), rolling statistics, and calendar seasonality.
- Recursive chronological holdout validation without using validation-period demand as a feature.
- Model comparison using MAE, RMSE, and WAPE.
- Automatic selection of the best-performing forecasting approach.
- Forecast uncertainty intervals where the selected model supports them.

### AI, Machine Learning & Supply Chain Optimization

**Time-Series Forecasting Models**

- **SARIMAX:** Seasonal time-series forecasting to capture demand trends and seasonality.
- **Lag-feature gradient boosting:** A shared daily-demand model using recent lags, rolling statistics, calendar seasonality, and available lagged promotion/holiday signals.
- **Seasonal Naive:** Baseline forecasting model using historical seasonal demand patterns.
- **Model Evaluation:** Recursive chronological validation and model comparison; forecasts aggregate the rows selected by the active product, category, store, and region filters.

**Inventory Optimization**

- Safety Stock Calculation
- Reorder Point Calculation
- Inventory Coverage Analysis
- Replenishment Quantity Recommendations
- Stockout Risk Identification

**Supply Chain Analytics**

- **Bullwhip Effect Analysis:** Evaluates demand variability and amplification across the supply chain.
- Demand Variability Analysis
- Demand Anomaly Detection
- Demand Spike Identification

**Model Performance Metrics**

- MAE – Mean Absolute Error
- RMSE – Root Mean Squared Error
- WAPE – Weighted Absolute Percentage Error

The project includes dedicated Python modules and Jupyter notebooks for forecasting experiments, inventory optimization, and supply chain analytics.

### 3. Inventory Risk Detection

- Estimated inventory levels.
- Average daily demand.
- Stock coverage calculation.
- Critical, High, Medium, Low, and Overstock classifications.
- Stockout risk identification.

### 4. AI Replenishment Recommendations

- Recommended reorder quantities.
- Demand-based replenishment planning.
- Product and store-level recommendations.

### 5. Anomaly Detection and AI Insights

- Unusual demand spike detection.
- Demand trend analysis.
- Inventory warnings.
- Actionable supply chain insights.

### 6. CSV Dataset Upload

- Upload and validate new CSV datasets.
- Upload limits default to 256 MiB and can be configured with `SUPPLYIQ_MAX_UPLOAD_MB` and `SUPPLYIQ_MAX_KAGGLE_UPLOAD_MB` (1–2048 MiB).
- CSV sets larger than 20 MiB are processed as background jobs; the interface displays transfer progress and polls processing status.
- Generic CSV uploads retain a 250,000-row validation limit. Kaggle Store Sales files must be uploaded as a validated Kaggle CSV set.
- Data preprocessing and schema validation.
- Analysis using uploaded datasets.
- Dataset switching between original and uploaded data.
- Forecast generation using suitable uploaded historical data.

### 7. Weekly and Monthly Reports

- Historical demand summaries.
- Forecast summaries.
- Product and category performance.
- Regional and store-level comparisons.
- Inventory risk and replenishment summaries.

## Technology Stack

### Frontend

- React
- Vite
- JavaScript
- Recharts
- CSS

### Backend

- Python
- FastAPI
- Pandas

### Machine Learning and Analytics

- Scikit-learn HistGradientBoosting
- SARIMAX
- Seasonal Naive Forecasting
- Statistical Model Evaluation
- Anomaly Detection

## Dataset

The original historical dataset contains approximately 76,000 records covering January 2022 to January 2024.

It includes information about:

- Products
- Stores
- Categories
- Regions
- Dates
- Demand
- Inventory

## Forecasting Workflow

1. Load the selected dataset.
2. Validate and preprocess the data.
3. Apply the selected product, category, store, and region filters.
4. Prepare historical demand time series.
5. Train and evaluate available forecasting approaches.
6. Select the best-performing model.
7. Generate future demand predictions.
8. Calculate inventory risks and replenishment recommendations.
9. Visualize results through interactive charts and reports.

## Running the Project

### Backend

```powershell
.venv\Scripts\activate
uvicorn backend.main:app --reload
```

Backend URL: http://localhost:8000

API documentation: http://localhost:8000/docs

### Frontend

```powershell
cd frontend
npm install
npm run dev
```

Frontend URL: http://localhost:5173

## Important Notes

- Forecasts are estimates based on historical data.
- Inventory calculations based on historical records are estimates, not live warehouse stock.
- Forecast accuracy depends on the quality and amount of uploaded historical data.
- Uploaded datasets must satisfy the application's validation requirements.
