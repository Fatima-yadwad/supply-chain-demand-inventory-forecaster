from __future__ import annotations

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingRegressor
from statsmodels.tsa.statespace.sarimax import SARIMAX


_DEMAND_LAGS = (1, 7, 14, 28)
_ROLLING_WINDOWS = (7, 14, 28)


def _metrics(actual, predicted):
    actual = np.asarray(actual, dtype=float)
    predicted = np.asarray(predicted, dtype=float)

    errors = predicted - actual
    total = np.abs(actual).sum()

    return {
        "mae": round(float(np.mean(np.abs(errors))), 2),
        "rmse": round(float(np.sqrt(np.mean(errors ** 2))), 2),
        "wape": round(
            float(np.abs(errors).sum() / total * 100), 2
        ) if total else None,
    }


def _prepare_daily_data(data):
    required = {"date", "demand"}

    if not required.issubset(data.columns):
        raise ValueError("Dataset must contain date and demand columns.")

    columns = ["date", "demand"]
    optional_features = []
    if "promotion" in data.columns:
        columns.append("promotion")
        optional_features.append("promotion")
    if "is_holiday" in data.columns:
        columns.append("is_holiday")
        optional_features.append("is_holiday")
    elif "holiday_type" in data.columns:
        columns.append("holiday_type")
        optional_features.append("is_holiday")

    frame = data[columns].copy()
    frame["date"] = pd.to_datetime(
        frame["date"], errors="coerce"
    ).dt.normalize()
    frame["demand"] = pd.to_numeric(frame["demand"], errors="coerce")
    frame = frame.dropna(subset=["date", "demand"])

    if (frame["demand"] < 0).any():
        raise ValueError("Demand cannot contain negative values.")

    daily = frame.groupby("date")["demand"].sum().sort_index()
    if len(daily) < 14:
        raise ValueError(
            "At least 14 distinct historical dates are required."
        )
    series = daily.asfreq("D", fill_value=0)

    auxiliary = pd.DataFrame(index=frame["date"].drop_duplicates().sort_values())
    for column in optional_features:
        if column == "promotion":
            values = pd.to_numeric(frame[column], errors="coerce")
            bool_values = (
                frame[column]
                .astype("string")
                .str.strip()
                .str.lower()
                .isin({"true", "yes", "y"})
                .astype(float)
            )
            frame["_promotion_feature"] = values.fillna(bool_values).fillna(0)
            daily_feature = frame.groupby("date")["_promotion_feature"].sum()
        else:
            if column == "is_holiday":
                source_column = (
                    "is_holiday" if "is_holiday" in frame.columns
                    else "holiday_type"
                )
                if source_column == "holiday_type":
                    holiday_values = frame[source_column].notna().astype(float)
                else:
                    holiday_values = (
                        frame[source_column]
                        .astype("string")
                        .str.strip()
                        .str.lower()
                        .isin({"true", "yes", "y", "1"})
                        .astype(float)
                    )
                frame["_holiday_feature"] = holiday_values
            daily_feature = frame.groupby("date")["_holiday_feature"].max()
        auxiliary[column] = daily_feature

    auxiliary = auxiliary.reindex(series.index).fillna(0)
    return series, auxiliary


def _calendar_features(date):
    day_of_week = date.dayofweek
    day_of_year = date.dayofyear
    month = date.month
    return {
        "day_of_week_sin": float(np.sin(2 * np.pi * day_of_week / 7)),
        "day_of_week_cos": float(np.cos(2 * np.pi * day_of_week / 7)),
        "month_sin": float(np.sin(2 * np.pi * month / 12)),
        "month_cos": float(np.cos(2 * np.pi * month / 12)),
        "day_of_year_sin": float(np.sin(2 * np.pi * day_of_year / 365.25)),
        "day_of_year_cos": float(np.cos(2 * np.pi * day_of_year / 365.25)),
        "is_weekend": float(day_of_week >= 5),
    }


def _feature_row(date, demand_history, auxiliary_history):
    row = _calendar_features(date)
    values = demand_history.to_numpy(dtype=float)

    for lag in _DEMAND_LAGS:
        row[f"demand_lag_{lag}"] = (
            float(values[-lag]) if len(values) >= lag
            else float(np.mean(values))
        )

    for window in _ROLLING_WINDOWS:
        recent = values[-window:]
        row[f"demand_rolling_mean_{window}"] = float(np.mean(recent))
        row[f"demand_rolling_std_{window}"] = float(np.std(recent))

    for column in auxiliary_history.columns:
        recent = auxiliary_history[column].tail(28)
        row[f"{column}_lag_7"] = (
            float(recent.iloc[-7]) if len(recent) >= 7
            else float(recent.mean()) if len(recent)
            else 0.0
        )
        row[f"{column}_rolling_mean_28"] = (
            float(recent.mean()) if len(recent) else 0.0
        )

    return row


def _training_features(series, auxiliary):
    rows = []
    targets = []

    for index in range(max(_DEMAND_LAGS), len(series)):
        rows.append(
            _feature_row(
                series.index[index],
                series.iloc[:index],
                auxiliary.iloc[:index],
            )
        )
        targets.append(float(series.iloc[index]))

    return pd.DataFrame(rows), np.asarray(targets, dtype=float)


def _next_auxiliary_values(auxiliary, date):
    values = {}
    for column in auxiliary.columns:
        history = auxiliary[column].tail(56)
        same_weekday = history[history.index.dayofweek == date.dayofweek]
        values[column] = float(
            same_weekday.mean() if len(same_weekday) else history.mean()
        ) if len(history) else 0.0
    return values


def _recursive_model_forecast(model, history, auxiliary, dates):
    demand_history = history.copy()
    auxiliary_history = auxiliary.copy()
    predictions = []

    for date in dates:
        features = pd.DataFrame([
            _feature_row(date, demand_history, auxiliary_history)
        ])
        prediction = max(0.0, float(model.predict(features)[0]))
        predictions.append(prediction)
        demand_history.loc[date] = prediction
        if len(auxiliary_history.columns):
            auxiliary_history.loc[date] = _next_auxiliary_values(
                auxiliary_history, date
            )

    return np.asarray(predictions, dtype=float)


def _forecast_trend(values):
    if len(values) < 2:
        return "stable"
    slope = float(np.polyfit(np.arange(len(values)), values, 1)[0])
    scale = max(float(np.mean(np.abs(values))), 1.0)
    if slope > scale * 0.01:
        return "increasing"
    if slope < -scale * 0.01:
        return "decreasing"
    return "stable"


def forecast_demand(data, horizon=7):
    """
    Compare recursive lag-feature, SARIMAX, and seasonal-naive forecasts
    on a chronological holdout, then forecast the requested horizon.
    """
    if horizon not in [7, 15, 30]:
        raise ValueError("Forecast horizon must be 7, 15 or 30 days.")

    series, auxiliary = _prepare_daily_data(data)
    validation_size = min(
        max(7, int(len(series) * 0.2)),
        len(series) // 3,
    )
    split = len(series) - validation_size
    train = series.iloc[:split]
    actual = series.iloc[split:]
    train_auxiliary = auxiliary.iloc[:split]
    validation_dates = actual.index

    baseline = np.resize(
        train.iloc[-min(7, len(train)):].to_numpy(),
        validation_size,
    )
    model_scores = {"SeasonalNaive": _metrics(actual, baseline)}
    validation_predictions = {"SeasonalNaive": baseline}
    model_errors = {}

    if len(train) >= 60:
        try:
            sarimax = SARIMAX(
                train,
                order=(1, 1, 1),
                seasonal_order=(1, 1, 1, 7),
                enforce_stationarity=False,
                enforce_invertibility=False,
            ).fit(disp=False, maxiter=100)
            sarimax_predictions = np.maximum(
                sarimax.get_forecast(steps=validation_size)
                .predicted_mean.to_numpy(),
                0,
            )
            model_scores["SARIMAX"] = _metrics(
                actual, sarimax_predictions
            )
            validation_predictions["SARIMAX"] = sarimax_predictions
        except Exception as error:
            model_errors["SARIMAX"] = f"{type(error).__name__}: {error}"

        try:
            features, targets = _training_features(train, train_auxiliary)
            if len(features) >= 30:
                feature_model = HistGradientBoostingRegressor(
                    max_iter=200,
                    learning_rate=0.06,
                    max_leaf_nodes=15,
                    min_samples_leaf=min(20, max(2, len(features) // 10)),
                    l2_regularization=1.0,
                    random_state=0,
                )
                feature_model.fit(features, targets)
                feature_predictions = _recursive_model_forecast(
                    feature_model,
                    train,
                    train_auxiliary,
                    validation_dates,
                )
                model_scores["HistGradientBoosting"] = _metrics(
                    actual, feature_predictions
                )
                validation_predictions[
                    "HistGradientBoosting"
                ] = feature_predictions
            else:
                model_errors["HistGradientBoosting"] = (
                    "Not enough training examples after building 28-day lags."
                )
        except Exception as error:
            model_errors["HistGradientBoosting"] = (
                f"{type(error).__name__}: {error}"
            )

    best_model = min(
        model_scores,
        key=lambda name: (
            model_scores[name]["wape"]
            if model_scores[name]["wape"] is not None
            else float("inf"),
            model_scores[name]["rmse"],
            model_scores[name]["mae"],
        ),
    )

    future_dates = pd.date_range(
        start=series.index.max() + pd.Timedelta(days=1),
        periods=horizon,
        freq="D",
    )
    lower = upper = None

    if best_model == "SARIMAX":
        final_model = SARIMAX(
            series,
            order=(1, 1, 1),
            seasonal_order=(1, 1, 1, 7),
            enforce_stationarity=False,
            enforce_invertibility=False,
        ).fit(disp=False, maxiter=100)
        future = final_model.get_forecast(steps=horizon)
        forecast_values = np.maximum(future.predicted_mean.to_numpy(), 0)
        confidence = future.conf_int()
        lower = np.maximum(confidence.iloc[:, 0].to_numpy(), 0)
        upper = np.maximum(confidence.iloc[:, 1].to_numpy(), 0)
    elif best_model == "HistGradientBoosting":
        features, targets = _training_features(series, auxiliary)
        final_model = HistGradientBoostingRegressor(
            max_iter=200,
            learning_rate=0.06,
            max_leaf_nodes=15,
            min_samples_leaf=min(20, max(2, len(features) // 10)),
            l2_regularization=1.0,
            random_state=0,
        )
        final_model.fit(features, targets)
        forecast_values = _recursive_model_forecast(
            final_model, series, auxiliary, future_dates
        )
        residuals = (
            actual.to_numpy()
            - validation_predictions["HistGradientBoosting"]
        )
        lower_adjustment, upper_adjustment = np.quantile(
            residuals, [0.05, 0.95]
        )
        lower = np.maximum(forecast_values + lower_adjustment, 0)
        upper = np.maximum(forecast_values + upper_adjustment, lower)
    else:
        last_values = series.iloc[-min(7, len(series)):].to_numpy()
        forecast_values = np.maximum(np.resize(last_values, horizon), 0)

    predictions = []
    for index, date in enumerate(future_dates):
        item = {
            "date": date.strftime("%Y-%m-%d"),
            "predicted_demand": round(float(forecast_values[index]), 2),
        }
        if lower is not None:
            item["lower_bound"] = round(float(lower[index]), 2)
            item["upper_bound"] = round(float(upper[index]), 2)
        predictions.append(item)

    historical = [
        {
            "date": date.strftime("%Y-%m-%d"),
            "actual_demand": round(float(value), 2),
        }
        for date, value in series.tail(30).items()
    ]

    return {
        "selected_model": best_model,
        "forecast_horizon": horizon,
        "historical_days": int(len(series)),
        "validation_method": "Chronological holdout with recursive validation predictions",
        "validation_metrics": model_scores,
        "model_errors": model_errors,
        "historical": historical,
        "forecast": predictions,
        "forecast_trend": _forecast_trend(forecast_values),
        "total_predicted_demand": round(float(forecast_values.sum()), 2),
        "average_daily_forecast": round(float(forecast_values.mean()), 2),
        "historical_average_daily_demand": round(float(series.mean()), 2),
        "last_historical_date": series.index.max().strftime("%Y-%m-%d"),
        "data_source": "Historical dataset",
    }
