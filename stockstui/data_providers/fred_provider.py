import requests
import math
from bisect import bisect_left, bisect_right
from copy import deepcopy
from threading import RLock
import logging
import os
import numpy as np
from datetime import datetime, timezone
from dateutil.relativedelta import relativedelta
from typing import Optional, Dict, List, Any, Mapping


def environment_api_key() -> str:
    """Read the process credential without storing it in application settings."""
    return os.environ.get("STOCKSTUI_FRED_API_KEY", "").strip()


def resolve_api_key(settings: Mapping[str, Any]) -> str:
    """Prefer the environment and retain compatibility with saved keys."""
    saved_key = settings.get("api_key")
    return environment_api_key() or (saved_key if isinstance(saved_key, str) else "")


BASE_URL = "https://api.stlouisfed.org/fred"
_series_cache: Dict[str, Any] = {}
_info_cache: Dict[str, Any] = {}
_cache_lock = RLock()
_cache_versions: dict[tuple[str, str], object] = {}


def clear_cache(series=None):
    with _cache_lock:
        keys = {key.upper() for key in series} if series is not None else set(_series_cache) | set(_info_cache) | {key for _, key in _cache_versions}
        for key in keys:
            _series_cache.pop(key, None)
            _info_cache.pop(key, None)
            _cache_versions.pop(("observations", key), None)
            _cache_versions.pop(("info", key), None)

CACHE_DURATION_SECONDS = 300  # 5 minutes
CACHE_MAX_ENTRIES = 128
CACHE_MAX_REQUEST_KEYS = 256


def _bounded_store(cache, key, value, capacity):
    # Called under the cache lock; evict oldest publications first.
    cache.pop(key, None)
    cache[key] = value
    while len(cache) > capacity:
        cache.pop(next(iter(cache)))

# Default for consumers that do not need a full ten-calendar-year window.
OBSERVATION_LIMIT = 3000
FREQUENCY_LIMITS = {"D": 366 * 11, "W": 53 * 11, "BW": 27 * 11,
                    "M": 12 * 11, "Q": 4 * 11, "SA": 2 * 11, "A": 15}
REFERENCE_TOLERANCE_DAYS = {"D": 7, "W": 6, "BW": 10, "M": 15}


def _metadata_frequency(info: dict) -> str | None:
    code = str(info.get("frequency_short") or "").strip().upper()
    if code in FREQUENCY_LIMITS:
        return code
    frequency = str(info.get("frequency") or "").strip().lower().replace("-", "")
    for label, code in (
        ("daily", "D"), ("weekly", "W"), ("biweekly", "BW"),
        ("monthly", "M"), ("quarterly", "Q"), ("semiannual", "SA"),
        ("annual", "A"),
    ):
        if frequency.startswith(label):
            return code
    return None


def _observations(value):
    if not isinstance(value, list):
        raise ValueError("Observations must be a list")
    rows = []
    seen = set()
    for item in value:
        if not isinstance(item, dict) or not isinstance(item.get("date"), str):
            continue
        try:
            datetime.strptime(item["date"], "%Y-%m-%d")
        except ValueError:
            continue
        if item["date"] in seen:
            continue
        row = deepcopy(item)
        try:
            number = float(row.get("value", "."))
            if not math.isfinite(number):
                row["value"] = "."
        except (TypeError, ValueError, OverflowError):
            row["value"] = "."
        seen.add(row["date"])
        rows.append(row)
    if value and not rows:
        raise ValueError("No valid observations")
    return sorted(rows, key=lambda row: row["date"], reverse=True)


def get_series_observations(series_id: str, api_key: str, limit: int = OBSERVATION_LIMIT) -> Optional[List[Dict[str, Any]]]:
    if not api_key:
        logging.error("FRED API key is missing.")
        return None
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
        return None
    series_id = series_id.upper()
    now = datetime.now(timezone.utc)
    with _cache_lock:
        entry = deepcopy(_series_cache.get(series_id))
    fallback = None
    if entry:
        timestamp, cached = entry
        fallback = cached[:limit]
        if (now - timestamp).total_seconds() < CACHE_DURATION_SECONDS and len(cached) >= limit:
            return fallback
    with _cache_lock:
        token = object()
        _bounded_store(_cache_versions, ("observations", series_id), token, CACHE_MAX_REQUEST_KEYS)
    try:
        params: dict[str, Any] = dict(series_id=series_id, api_key=api_key, file_type="json", sort_order="desc", limit=limit)
        response = requests.get(f"{BASE_URL}/series/observations", params=params, timeout=10)
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict):
            raise ValueError("Response must be an object")
        rows = _observations(data.get("observations"))[:limit]
        with _cache_lock:
            if _cache_versions.get(("observations", series_id)) is token:
                _cache_versions.pop(("observations", series_id), None)
                _bounded_store(_series_cache, series_id, (now, deepcopy(rows)), CACHE_MAX_ENTRIES)
        return rows
    except (requests.exceptions.RequestException, ValueError, TypeError, RecursionError):
        logging.error("Could not retrieve FRED observations for %s", series_id)
        return fallback


def detect_frequency(observations: List[Dict[str, Any]]) -> str:
    """
    Infer frequency from observation dates.

    Returns:
        D, W, BW, M, Q, SA (semiannual), or A
    """
    if len(observations) < 2:
        return "M"  # Default to monthly

    try:
        # Parse the first few dates to determine frequency
        dates = []
        for obs in observations[:10]:  # Look at first 10 observations
            date_obj = datetime.strptime(obs["date"], "%Y-%m-%d")
            dates.append(date_obj)

        if len(dates) < 2:
            return "M"

        # Calculate differences between consecutive dates
        diffs = []
        for i in range(1, len(dates)):
            diff = abs((dates[i] - dates[i - 1]).days)
            diffs.append(diff)

        # Calculate average difference
        avg_diff = sum(diffs) / len(diffs)

        # Classify based on average difference
        if avg_diff < 2:  # Less than 2 days - daily
            return "D"
        elif avg_diff < 11:
            return "W"
        elif avg_diff < 22:
            return "BW"
        elif avg_diff < 45:  # Less than 45 days - monthly
            return "M"
        elif avg_diff < 135:  # Less than 135 days - quarterly
            return "Q"
        elif avg_diff < 270:
            return "SA"
        else:
            return "A"
    except Exception:
        # Default to monthly for ambiguous cases
        return "M"


def compute_enhanced_metrics(
    observations: List[Dict[str, Any]],
    frequency: str = "M",
    short_months: int = 12,
    long_months: int = 24,
    z_lookback_years: int = 10,
    *,
    dates_asc: list[datetime] | None = None,
) -> Dict[str, Any]:
    """
    Compute advanced metrics from observation data.

    Args:
        observations: List of observations in descending order (newest first)
        frequency: Frequency code used for inputs without observation dates
        short_months: Lookback for short rolling window (default 12)
        long_months: Lookback for long rolling window (default 24)
        z_lookback_years: Years of data for z-score calculation (default 10)
        dates_asc: Corresponding observation dates in ascending order, for calendar windows

    Returns:
        Dict with: yoy_pct, roll_12, roll_24, z_10y, hist_min_10y, hist_max_10y, pct_of_range
    """
    metrics: Dict[str, Any] = {
        "yoy_pct": None,
        "roll_12": None,
        "roll_24": None,
        "z_10y": None,
        "hist_min_10y": None,
        "hist_max_10y": None,
        "pct_of_range": None,
    }

    if not observations:
        return metrics

    # Extract numeric values, converting '.' (FRED's N/A) to NaN
    values = []
    for obs in observations:
        val_str = obs.get("value") if isinstance(obs, dict) else None
        if val_str == ".":
            values.append(np.nan)
        else:
            try:
                val = float(val_str if val_str is not None else ".")
                values.append(val if math.isfinite(val) else np.nan)
            except (ValueError, TypeError, OverflowError):
                values.append(np.nan)

    # Check if we have valid data
    if not values or all(np.isnan(v) for v in values):
        return metrics

    current = values[0]
    values_arr = np.array(values)

    # Determine period counts based on frequency
    if frequency == "Q":
        short_periods = max(1, short_months // 3)  # 4 quarters for 12 months
        long_periods = max(2, long_months // 3)  # 8 quarters for 24 months
        z_periods = z_lookback_years * 4  # Quarters in lookback
    elif frequency == "A":
        short_periods = 1
        long_periods = 2
        z_periods = z_lookback_years
    elif frequency == "W":
        # Weekly data
        short_periods = 52  # 1 year
        long_periods = 104  # 2 years
        z_periods = z_lookback_years * 52
    elif frequency == "BW":
        short_periods = 26
        long_periods = 52
        z_periods = z_lookback_years * 26
    elif frequency == "SA":
        short_periods = 2
        long_periods = 4
        z_periods = z_lookback_years * 2
    elif frequency == "D":
        # Daily data (approx 260 trading days)
        short_periods = 260  # 1 year
        long_periods = 520  # 2 years
        z_periods = z_lookback_years * 260
    else:  # Monthly or default
        short_periods = short_months
        long_periods = long_months
        z_periods = z_lookback_years * 12

    # YoY percent change: (current - value_1y_ago) / value_1y_ago * 100
    if not dates_asc and len(values_arr) > short_periods:
        yoy_val = values_arr[short_periods]
        if not np.isnan(yoy_val) and yoy_val != 0:
            metrics["yoy_pct"] = ((current - yoy_val) / abs(yoy_val)) * 100

    if dates_asc:
        latest = dates_asc[-1]
        short_cutoff = latest - relativedelta(months=short_months)
        long_cutoff = latest - relativedelta(months=long_months)
        short_periods = len(dates_asc) - bisect_right(dates_asc, short_cutoff)
        long_periods = len(dates_asc) - bisect_right(dates_asc, long_cutoff)
        z_cutoff = latest - relativedelta(years=z_lookback_years)
        z_periods = len(dates_asc) - bisect_right(dates_asc, z_cutoff)
        has_short_history = dates_asc[0] <= short_cutoff
        has_long_history = dates_asc[0] <= long_cutoff
    else:
        has_short_history = len(values_arr) >= short_periods
        has_long_history = len(values_arr) >= long_periods

    for key, count, has_history in (
        ("roll_12", short_periods, has_short_history),
        ("roll_24", long_periods, has_long_history),
    ):
        if has_history:
            window = values_arr[:count]
            valid_values = window[~np.isnan(window)]
            if len(valid_values):
                metrics[key] = float(np.mean(valid_values))

    lookback_end = min(len(values_arr), z_periods)
    if lookback_end >= 4:  # Need at least 4 observations for meaningful stats
        lookback_values = values_arr[:lookback_end]
        valid_lookback = lookback_values[~np.isnan(lookback_values)]
        if len(valid_lookback) >= 4:
            lookback_mean = np.mean(valid_lookback)
            lookback_std = np.std(valid_lookback)
            if lookback_std != 0:
                metrics["z_10y"] = (current - lookback_mean) / lookback_std

    # Historical min/max for 10-year range
    if lookback_end >= 4:
        valid_lookback = values_arr[:lookback_end][~np.isnan(values_arr[:lookback_end])]
        if len(valid_lookback) >= 4:
            metrics["hist_min_10y"] = float(np.min(valid_lookback))
            metrics["hist_max_10y"] = float(np.max(valid_lookback))

            # Calculate % of range: (current - min) / (max - min) * 100
            hist_range = metrics["hist_max_10y"] - metrics["hist_min_10y"]
            if hist_range != 0:
                metrics["pct_of_range"] = (
                    (current - metrics["hist_min_10y"]) / hist_range
                ) * 100

    return {key: (float(value) if value is not None and math.isfinite(value) else None) for key, value in metrics.items()}


def get_series_info(series_id: str, api_key: str) -> Optional[Dict[str, Any]]:
    """
    Fetches metadata for a specific FRED series.
    Returns info dict with title, units, frequency, seasonal_adjustment, etc.
    """
    if not api_key:
        return None

    series_id = series_id.upper()
    with _cache_lock:
        cached = deepcopy(_info_cache.get(series_id))
    if cached is not None:
        return cached

    with _cache_lock:
        token = object()
        _bounded_store(_cache_versions, ("info", series_id), token, CACHE_MAX_REQUEST_KEYS)
    try:
        url = f"{BASE_URL}/series"
        params: dict[str, Any] = {
            "series_id": series_id,
            "api_key": api_key,
            "file_type": "json",
        }
        response = requests.get(url, params=params, timeout=10)
        response.raise_for_status()
        data = response.json()

        series_list = data.get("seriess", []) if isinstance(data, dict) else []
        if isinstance(series_list, list) and series_list and isinstance(series_list[0], dict):
            with _cache_lock:
                if _cache_versions.get(("info", series_id)) is token:
                    _cache_versions.pop(("info", series_id), None)
                    _bounded_store(_info_cache, series_id, deepcopy(series_list[0]), CACHE_MAX_ENTRIES)
            return deepcopy(series_list[0])
        return None
    except (requests.exceptions.RequestException, ValueError, TypeError, RecursionError):
        logging.error("Could not retrieve FRED metadata for %s", series_id)
        return None


def search_series(search_text: str, api_key: str) -> List[Dict[str, Any]]:
    """
    Searches for FRED series by text.
    """
    if not api_key:
        logging.error("FRED API key is missing.")
        return []

    try:
        url = f"{BASE_URL}/series/search"
        params: dict[str, Any] = {
            "search_text": search_text,
            "api_key": api_key,
            "file_type": "json",
            "limit": 20,
        }
        response = requests.get(url, params=params, timeout=10)
        response.raise_for_status()
        data = response.json()
        rows = data.get("seriess", []) if isinstance(data, dict) else []
        return [deepcopy(row) for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
    except (requests.exceptions.RequestException, ValueError, TypeError, RecursionError):
        logging.error("Could not search FRED series")
        return []


def get_series_summary(series_id: str, api_key: str) -> Dict[str, Any]:
    """
    Calculates comprehensive summary statistics for a FRED series.

    Returns dict with:
        - Basic info: id, title, current, date, units
        - Enhanced metrics: yoy_pct, roll_12, roll_24, z_10y, hist_min_10y, hist_max_10y, pct_of_range
        - Metadata: frequency, seasonal_adj
    """
    # Initialize with default structure
    summary: Dict[str, Any] = {
        "id": series_id,
        "title": series_id,
        "current": "N/A",
        "date": "N/A",
        "units": "",
        "units_short": "",
        "frequency": "M",
        "seasonal_adj": "",
        # Enhanced metrics
        "yoy_pct": None,
        "roll_12": None,
        "roll_24": None,
        "z_10y": None,
        "hist_min_10y": None,
        "hist_max_10y": None,
        "pct_of_range": None,
        # Legacy fields
        "change_1p": "N/A",  # 1 period change (vs prev)
        "change_1y": "N/A",
        "change_5y": "N/A",
    }

    info = get_series_info(series_id, api_key)

    frequency = _metadata_frequency(info or {})
    # A missing frequency can still represent daily data, including weekends.
    tailored_limit = FREQUENCY_LIMITS[frequency or "D"]

    if info:
        summary["title"] = info.get("title", series_id)
        summary["units"] = info.get("units") or ""
        summary["units_short"] = info.get("units_short") or ""

        adjustment_codes = {
            "sa": "SA", "seasonally adjusted": "SA",
            "saar": "SAAR", "seasonally adjusted annual rate": "SAAR",
            "nsa": "", "not seasonally adjusted": "",
        }
        for field in ("seasonal_adjustment_short", "seasonal_adjustment"):
            adjustment = str(info.get(field) or "").strip().casefold()
            if adjustment in adjustment_codes:
                summary["seasonal_adj"] = adjustment_codes[adjustment]
                break

    if frequency:
        summary["frequency"] = frequency

    # Now fetch observations with optimized limit
    obs_list = get_series_observations(series_id, api_key, limit=tailored_limit)

    if not obs_list:
        return summary

    try:
        obs_list = _observations(obs_list)
        if not obs_list:
            return summary
        # Detect frequency from observations if not determined from metadata
        if frequency is None:
            summary["frequency"] = detect_frequency(obs_list)

        # Get current value and date (Obs List is desc, newest first)
        current_obs = obs_list[0]
        if current_obs["value"] != ".":
            summary["current"] = float(current_obs["value"])
            summary["date"] = current_obs["date"]
        else:
            summary["current"] = "N/A"
            summary["date"] = current_obs["date"]

        # Previous (1 period)
        # IMPORTANT: We must skip computation entirely if prev value is "." (FRED's N/A sentinel).
        # Falling back to 0 would make change_1p equal to the current absolute value, which is misleading.
        if len(obs_list) > 1 and summary["current"] != "N/A":
            prev_obs = obs_list[1]
            try:
                if prev_obs["value"] != ".":
                    prev_val = float(prev_obs["value"])
                    summary["change_1p"] = summary["current"] - prev_val
                # else: leave change_1p as "N/A" — no valid reference period
            except (ValueError, TypeError) as e:
                logging.debug(f"Could not parse previous value for {series_id}: {e}")

        valid_obs_asc = obs_list[::-1]
        parsed_dates_asc = [datetime.strptime(obs["date"], "%Y-%m-%d") for obs in valid_obs_asc]
        tolerance = REFERENCE_TOLERANCE_DAYS.get(summary["frequency"], 44)

        # Ties prefer the earlier date. Missing values retain their own period.
        def find_closest_reference(target_date):
            idx = bisect_left(parsed_dates_asc, target_date)
            candidates = []
            if idx < len(parsed_dates_asc):
                candidates.append((abs((parsed_dates_asc[idx] - target_date).days), idx))
            if idx > 0:
                candidates.append((abs((parsed_dates_asc[idx - 1] - target_date).days), idx - 1))
            if not candidates:
                return None
            # Find candidate with minimal absolute difference in days
            min_diff, best_idx = min(candidates)
            if min_diff <= tolerance:
                return valid_obs_asc[best_idx]
            return None

        # 1 Year Ago
        current_date_obj = parsed_dates_asc[-1]
        target_1y = current_date_obj - relativedelta(years=1)
        obs_1y = find_closest_reference(target_1y)
        if obs_1y and summary["current"] != "N/A":
            try:
                if obs_1y["value"] != ".":
                    val_1y = float(obs_1y["value"])
                    summary["change_1y"] = summary["current"] - val_1y
                # else: leave change_1y as "N/A" — no valid reference period
            except (ValueError, TypeError) as e:
                logging.debug(f"Could not parse 1Y ago value for {series_id}: {e}")

        # 5 Year Ago
        target_5y = current_date_obj - relativedelta(years=5)
        obs_5y = find_closest_reference(target_5y)
        if obs_5y and summary["current"] != "N/A":
            try:
                if obs_5y["value"] != ".":
                    val_5y = float(obs_5y["value"])
                    summary["change_5y"] = summary["current"] - val_5y
                # else: leave change_5y as "N/A" — no valid reference period
            except (ValueError, TypeError) as e:
                logging.debug(f"Could not parse 5Y ago value for {series_id}: {e}")

        # Compute enhanced metrics
        enhanced = compute_enhanced_metrics(
            obs_list,
            frequency=summary["frequency"],
            short_months=12,
            long_months=24,
            z_lookback_years=10,
            dates_asc=parsed_dates_asc,
        )
        # Use the same calendar-year reference for both absolute and percentage changes.
        # Observation counts are not reliable when a series has gaps or irregular dates.
        enhanced["yoy_pct"] = None
        if obs_1y and summary["current"] != "N/A" and obs_1y["value"] != ".":
            reference = float(obs_1y["value"])
            if reference != 0:
                enhanced["yoy_pct"] = (summary["current"] - reference) / abs(reference) * 100
        summary.update(enhanced)

        for key, value in summary.items():
            if isinstance(value, (float, int)) and not math.isfinite(value):
                summary[key] = "N/A" if key in ("current", "change_1p", "change_1y", "change_5y") else None
        return summary
    except Exception as e:
        logging.error(f"Error calculating summary for {series_id}: {e}")
        return summary
