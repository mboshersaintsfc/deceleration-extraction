import csv
import hmac
import io
import math
import re
import time
import zipfile
from collections import Counter
from datetime import datetime, time as dt_time, timezone
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd
import requests
import streamlit as st
import plotly.graph_objects as go


# ============================================================
# Catapult OpenField Connect: Period 10Hz Raw Velocity Exporter
# ============================================================
# Purpose:
# - Select region
# - Paste Catapult API token at runtime
# - Select date
# - Select activity to help find the correct period
# - Select one or more periods
# - Export all athletes in the selected period(s) with elapsed time + velocity only
# - Download a ZIP containing one CSV per athlete per selected period
#
# Security design:
# - App is password protected using APP_PASSWORD stored in Streamlit Secrets
# - Catapult API token is entered at runtime and is not stored in code
# - Token is never printed, written to file, or cached
# - CSV is generated in memory only
# ============================================================


REGION_BASE_URLS = {
    "EMEA / Europe": "https://connect-eu.catapultsports.com/api/v6",
    "Americas": "https://connect-us.catapultsports.com/api/v6",
    "Asia-Pacific": "https://connect-au.catapultsports.com/api/v6",
    "China": "https://connect-cn.catapultsports-cn.com/api/v6",
}

SENSOR_PARAMETERS = "ts,cs,v,rv"
PAGE_SIZE_SECONDS = 300  # Internal API chunk size. User still receives one combined CSV.
FALLBACK_MAX_PAGES_PER_ATHLETE = 100  # Used only if Catapult does not return usable period timestamps.
LONG_EXPORT_WARNING_SECONDS = 30 * 60
DEFAULT_TIMEOUT_SECONDS = 45

# Deceleration analysis settings.
# Current ADA/deceleration definition:
# - Rep starts by crossing above rep_threshold_mps
# - Valid rep requires peak >= min_peak_speed_mps
# - Endpoint search starts when velocity drops below rep_threshold_mps
# - Vlow endpoint = lowest velocity inside the FIRST below-stop-zone trough
#   after the drop below threshold. This avoids selecting a later post-backpedal stop.
DECEL_SETTINGS = {
    "rep_threshold_mps": 4.5,
    "min_peak_speed_mps": 5.5,
    "stop_search_after_down_s": 1.2,
    "stop_zone_mps": 0.5,
}

# Goalkeepers do not reach outfield running speeds, so the outfield thresholds
# reject almost all of their decelerations. The GK profile lowers the two speed
# gates only. The endpoint rules (stop-zone velocity and search window) are
# deliberately shared, because stopping behaviour does not differ by position.
#
# These values are fixed and are NOT exposed in the UI, so every session is
# analysed against the same definition. If slower goalkeepers are not pulling
# through, change the two values here (e.g. to 3.0 / 4.0) and redeploy, so the
# change is deliberate, versioned and applies to everyone.
DECEL_SETTINGS_GK = {
    "rep_threshold_mps": 3.5,
    "min_peak_speed_mps": 4.5,
    "stop_search_after_down_s": 1.2,
    "stop_zone_mps": 0.5,
}

# Squad group labels. These are used as column values, Excel sheet suffixes and
# UI tab names, so they are defined once here.
GROUP_OUTFIELD = "Outfield"
GROUP_GK = "Goalkeeper"

# Catapult position slugs that identify a goalkeeper. Confirmed against the
# /positions endpoint, which returns exactly one GK entry: slug "GK",
# name "Goal Keeper". The extra spellings are defensive only.
GK_POSITION_SLUGS = {"GK", "GKP", "G"}
GK_POSITION_NAME_HINTS = ("goal keeper", "goalkeeper", "keeper")


# -----------------------------
# Streamlit page config
# -----------------------------
st.set_page_config(
    page_title="Catapult 10Hz Velocity Exporter",
    page_icon="📈",
    layout="wide",
)


# -----------------------------
# Security / app password
# -----------------------------
def check_app_password() -> bool:
    """Block the app until the user enters the app password.

    The password should be stored in Streamlit Cloud under:
    Settings > Secrets

    Example:
    APP_PASSWORD = "your-strong-password-here"
    """

    if "app_authenticated" not in st.session_state:
        st.session_state["app_authenticated"] = False

    if st.session_state["app_authenticated"]:
        return True

    st.title("Catapult 10Hz Velocity Exporter")
    st.subheader("Private access")

    expected_password = st.secrets.get("APP_PASSWORD", None)

    if not expected_password:
        st.error(
            "APP_PASSWORD has not been configured in Streamlit Secrets. "
            "Add APP_PASSWORD before deploying this app."
        )
        with st.expander("How to fix this"):
            st.code('APP_PASSWORD = "replace-this-with-a-strong-password"', language="toml")
        return False

    entered_password = st.text_input("App password", type="password")

    if st.button("Unlock app"):
        if hmac.compare_digest(entered_password, expected_password):
            st.session_state["app_authenticated"] = True
            st.rerun()
        else:
            st.error("Incorrect app password.")

    return False


# -----------------------------
# Utility functions
# -----------------------------
def normalise_api_token(api_token: str) -> str:
    """Clean token input without storing or logging it.

    Users sometimes paste either the raw token or the full header value
    beginning with "Bearer ". The API header must contain exactly one
    Bearer prefix.
    """
    token = (api_token or "").strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    return token


def make_headers(api_token: str) -> Dict[str, str]:
    token = normalise_api_token(api_token)
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "User-Agent": "Catapult10HzVelocityExporter/1.2",
    }


def unix_range_for_date(selected_date) -> Tuple[int, int]:
    start = datetime.combine(selected_date, dt_time.min).replace(tzinfo=timezone.utc)
    end = datetime.combine(selected_date, dt_time.max).replace(tzinfo=timezone.utc)
    return int(start.timestamp()), int(end.timestamp())


def extract_list(payload: Any) -> List[Dict[str, Any]]:
    """Normalise common API response shapes into a list of dictionaries."""
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ["data", "items", "results", "activities", "periods", "athletes"]:
            value = payload.get(key)
            if isinstance(value, list):
                return value
    return []


def request_json(
    base_url: str,
    endpoint: str,
    api_token: str,
    params: Optional[Dict[str, Any]] = None,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
) -> Any:
    """Make a GET request and return decoded JSON.

    Raises requests.HTTPError if the request fails.
    """
    url = f"{base_url.rstrip('/')}/{endpoint.lstrip('/')}"
    response = requests.get(
        url,
        headers=make_headers(api_token),
        params=params,
        timeout=timeout,
    )

    if response.status_code == 401:
        raise requests.HTTPError(
            "401 unauthenticated. Check: token copied correctly, token has not expired, "
            "correct region selected, and token has access to Connect metadata endpoints such as /periods."
        )
    if response.status_code == 403:
        raise requests.HTTPError(
            "403 forbidden. The token is valid but may not have permission for this endpoint/data."
        )
    if response.status_code == 404:
        raise requests.HTTPError(f"404 not found: endpoint or ID not found: {endpoint}")
    if response.status_code == 422:
        raise requests.HTTPError(f"422 unprocessable request: {response.text[:500]}")

    response.raise_for_status()

    if not response.text.strip():
        return []

    return response.json()


def safe_get(item: Dict[str, Any], keys: List[str], default: Any = None) -> Any:
    for key in keys:
        if key in item and item[key] not in [None, ""]:
            return item[key]
    return default


def parse_epoch(value: Any) -> Optional[int]:
    try:
        if value is None or value == "":
            return None
        return int(float(value))
    except (ValueError, TypeError):
        return None


def short_id(value: str, length: int = 8) -> str:
    if not value:
        return "unknown"
    return str(value)[:length]


def clean_filename(value: str) -> str:
    value = value.strip().lower()
    value = re.sub(r"[^a-z0-9_\-]+", "_", value)
    value = re.sub(r"_+", "_", value)
    return value.strip("_") or "catapult_10hz_velocity"


# -----------------------------
# Squad group (Outfield / Goalkeeper)
# -----------------------------
def athlete_position_slug(athlete: Dict[str, Any]) -> str:
    """Return the Catapult position slug for an athlete, e.g. 'GK' or 'CM'."""
    return str(safe_get(athlete, ["position", "position_code"], "") or "").strip().upper()


def athlete_position_name(athlete: Dict[str, Any]) -> str:
    """Return the readable position name, e.g. 'Goal Keeper'."""
    return str(safe_get(athlete, ["position_name", "position"], "") or "").strip()


def is_goalkeeper(athlete: Dict[str, Any]) -> bool:
    """Decide whether a Catapult athlete record is a goalkeeper.

    The period athletes endpoint returns position, position_id and position_name
    directly, so no extra roster lookup is needed. Slug is checked first because
    it is the canonical value; the name check is a fallback for records where the
    slug is missing.
    """
    if athlete_position_slug(athlete) in GK_POSITION_SLUGS:
        return True

    name = athlete_position_name(athlete).lower()
    return any(hint in name for hint in GK_POSITION_NAME_HINTS)


def squad_group_for_athlete(athlete: Dict[str, Any], gk_override_ids: Optional[set] = None) -> str:
    """Return the squad group, honouring any manual override from the UI.

    The override exists because OpenField position data can be wrong or missing
    for a given athlete, and the analyst needs to be able to correct it without
    waiting for the roster to be fixed.
    """
    athlete_id = str(safe_get(athlete, ["id", "athlete_id"], ""))

    if gk_override_ids is not None:
        return GROUP_GK if athlete_id in gk_override_ids else GROUP_OUTFIELD

    return GROUP_GK if is_goalkeeper(athlete) else GROUP_OUTFIELD


def settings_for_group(group: str) -> Dict[str, float]:
    """Return the fixed deceleration settings that apply to a squad group."""
    return DECEL_SETTINGS_GK if group == GROUP_GK else DECEL_SETTINGS


# -----------------------------
# Catapult API functions
# -----------------------------
def get_all_periods(base_url: str, api_token: str) -> List[Dict[str, Any]]:
    payload = request_json(base_url, "/periods", api_token)
    return extract_list(payload)


def get_activities_optional(
    base_url: str,
    api_token: str,
    start_unix: int,
    end_unix: int,
) -> List[Dict[str, Any]]:
    """Try to retrieve activities.

    Catapult Connect commonly exposes /activities, but filtering options can vary.
    This function is intentionally defensive. If activity retrieval fails, the app
    can still proceed using activity_id values from /periods.
    """

    attempts = [
        {"start_time": start_unix, "end_time": end_unix},
        {"from": start_unix, "to": end_unix},
        None,
    ]

    for params in attempts:
        try:
            payload = request_json(base_url, "/activities", api_token, params=params)
            activities = extract_list(payload)
            if activities:
                return activities
        except Exception:
            continue

    return []


def get_athletes_in_period(
    base_url: str,
    api_token: str,
    period_id: str,
) -> List[Dict[str, Any]]:
    payload = request_json(base_url, f"/periods/{period_id}/athletes", api_token)
    return extract_list(payload)


def get_period_sensor_page(
    base_url: str,
    api_token: str,
    period_id: str,
    athlete_id: str,
    stream_type: Optional[str],
    start_time: Optional[int],
    end_time: Optional[int],
    page: int,
    page_size_seconds: int,
    nulls: bool = True,
) -> Tuple[List[Dict[str, Any]], str]:
    """Return (sensor blocks, short description of the raw response).

    The description is used only to explain an empty extraction to the user.
    """
    params: Dict[str, Any] = {
        "parameters": SENSOR_PARAMETERS,
        "page": page,
        "page_size_seconds": page_size_seconds,
    }

    if start_time is not None:
        params["start_time"] = start_time
    if end_time is not None:
        params["end_time"] = end_time
    if stream_type and stream_type != "Default from OpenField":
        params["stream_type"] = stream_type.lower()
    if nulls:
        params["nulls"] = 1

    payload = request_json(
        base_url,
        f"/periods/{period_id}/athletes/{athlete_id}/sensor",
        api_token,
        params=params,
        timeout=90,
    )
    return normalise_sensor_blocks(payload), describe_sensor_payload(payload)


def normalise_sensor_blocks(payload: Any) -> List[Dict[str, Any]]:
    """Return the sensor response as a list of per-athlete blocks.

    The endpoint normally returns a list of blocks, each with a "data" list of
    samples. If a single block comes back as an object instead, extract_list
    would unwrap its "data" key and hand back the samples themselves, which
    then look like blocks with no data. Detect that and wrap the object.
    """
    items = extract_list(payload)
    if isinstance(payload, dict) and items and all(
        isinstance(item, dict) and "ts" in item for item in items[:5]
    ):
        return [payload]
    return [item for item in items if isinstance(item, dict)]


def describe_sensor_payload(payload: Any) -> str:
    """Summarise a sensor response's shape (keys and counts only, no values)."""
    if isinstance(payload, list):
        if not payload:
            return "empty list"
        first = payload[0]
        if isinstance(first, dict):
            data = first.get("data")
            data_note = f", first block has {len(data)} sample(s)" if isinstance(data, list) else ", first block has no 'data' list"
            stream_note = f", stream_type={first.get('stream_type')!r}" if "stream_type" in first else ""
            return f"list of {len(payload)} block(s), keys {sorted(first.keys())[:10]}{data_note}{stream_note}"
        return f"list of {len(payload)} {type(first).__name__} item(s)"
    if isinstance(payload, dict):
        return f"object with keys {sorted(payload.keys())[:10]}"
    return f"{type(payload).__name__} response"


# -----------------------------
# Data processing
# -----------------------------
def activity_display_name(activity: Dict[str, Any]) -> str:
    """Return the clean activity name for the dropdown and export metadata."""
    activity_id = str(safe_get(activity, ["id", "activity_id"], "unknown"))
    name = str(safe_get(activity, ["name", "activity_name", "title"], "")).strip()

    if name:
        return name
    return f"Activity {short_id(activity_id)}"


def period_display_name(period: Dict[str, Any]) -> str:
    """Return the clean period name for the dropdown and export metadata."""
    name = str(period.get("name", "")).strip()
    return name or "Unnamed period"


def build_activity_options(
    periods_for_date: List[Dict[str, Any]],
    activities: List[Dict[str, Any]],
    selected_start_unix: int,
    selected_end_unix: int,
) -> Dict[str, Dict[str, Any]]:
    """Create activity dropdown options.

    Activities are mainly used to help locate the correct period. Extraction is
    period-based.
    """

    activity_map: Dict[str, Dict[str, Any]] = {}

    # Add activities from /activities where available.
    for activity in activities:
        activity_id = str(safe_get(activity, ["id", "activity_id"], ""))
        if not activity_id:
            continue

        start = parse_epoch(safe_get(activity, ["start_time", "start", "start_timestamp"], None))
        if start and not (selected_start_unix <= start <= selected_end_unix):
            continue

        activity_map[activity_id] = activity

    # Add activity IDs from periods, as a fallback or supplement.
    for period in periods_for_date:
        activity_id = str(period.get("activity_id", ""))
        if not activity_id:
            continue
        if activity_id not in activity_map:
            activity_map[activity_id] = {
                "id": activity_id,
                "name": f"Activity ID {short_id(activity_id)}",
                "start_time": period.get("start_time"),
            }

    activity_items = []
    for activity_id, activity in activity_map.items():
        activity_items.append(
            {
                "activity_id": activity_id,
                "activity": activity,
                "display_name": activity_display_name(activity),
                "periods": [p for p in periods_for_date if str(p.get("activity_id")) == activity_id],
            }
        )

    # Show only the activity name in normal use. If two activities on the same
    # day have the exact same name, append a short ID only to prevent ambiguity.
    name_counts = Counter(item["display_name"] for item in activity_items)

    options = {}
    for item in activity_items:
        label = item["display_name"]
        if name_counts[label] > 1:
            label = f"{label} ({short_id(item['activity_id'])})"
        options[label] = item

    return dict(sorted(options.items(), key=lambda x: x[0].lower()))


def filter_periods_by_date(
    periods: List[Dict[str, Any]],
    start_unix: int,
    end_unix: int,
) -> List[Dict[str, Any]]:
    filtered = []
    for period in periods:
        period_start = parse_epoch(period.get("start_time"))
        period_end = parse_epoch(period.get("end_time"))

        if period_start is None:
            continue

        # Include if the period starts on the selected date or overlaps the date.
        starts_on_date = start_unix <= period_start <= end_unix
        overlaps_date = period_end is not None and period_start <= end_unix and period_end >= start_unix

        if starts_on_date or overlaps_date:
            filtered.append(period)

    return sorted(filtered, key=lambda p: parse_epoch(p.get("start_time")) or 0)


def flatten_sensor_payload(
    sensor_blocks: List[Dict[str, Any]],
    athlete: Dict[str, Any],
    period: Dict[str, Any],
    activity_label: str,
    period_export_label: str,
    period_order: int,
    squad_group: str = GROUP_OUTFIELD,
) -> List[Dict[str, Any]]:
    rows = []

    athlete_id = str(safe_get(athlete, ["id", "athlete_id"], ""))
    position_slug = athlete_position_slug(athlete)
    position_name = athlete_position_name(athlete)
    first_name = str(safe_get(athlete, ["first_name", "athlete_first_name"], "")).strip()
    last_name = str(safe_get(athlete, ["last_name", "athlete_last_name"], "")).strip()
    fallback_athlete_name = " ".join([first_name, last_name]).strip() or athlete_id

    period_id = str(period.get("id", ""))
    period_name = str(period.get("name", ""))
    activity_id = str(period.get("activity_id", ""))

    for block in sensor_blocks:
        block_first = str(block.get("athlete_first_name", "")).strip()
        block_last = str(block.get("athlete_last_name", "")).strip()
        athlete_name = " ".join([block_first, block_last]).strip() or fallback_athlete_name

        stream_type = block.get("stream_type", None)
        device_id = block.get("device_id", None)
        data = block.get("data", [])

        if not isinstance(data, list):
            continue

        for sample in data:
            if not isinstance(sample, dict):
                continue

            ts = sample.get("ts", None)
            cs = sample.get("cs", 0)
            velocity = sample.get("v", None)
            raw_velocity = sample.get("rv", None)

            try:
                timestamp_seconds = float(ts) + (float(cs or 0) / 100.0)
                datetime_utc = datetime.fromtimestamp(timestamp_seconds, tz=timezone.utc).isoformat()
            except (ValueError, TypeError, OSError):
                timestamp_seconds = None
                datetime_utc = None

            rows.append(
                {
                    "athlete_name": athlete_name,
                    "athlete_id": athlete_id,
                    "squad_group": squad_group,
                    "position": position_slug,
                    "position_name": position_name,
                    "activity_name": activity_label,
                    "activity_id": activity_id,
                    "period_name": period_name,
                    "period_export_label": period_export_label,
                    "period_order": period_order,
                    "period_id": period_id,
                    "stream_type": stream_type,
                    "device_id": device_id,
                    "timestamp_unix_s": ts,
                    "centiseconds": cs,
                    "timestamp_s": timestamp_seconds,
                    "datetime_utc": datetime_utc,
                    "velocity_mps": velocity,
                    "raw_velocity_mps": raw_velocity,
                }
            )

    return rows


def estimate_pages_for_period(
    start_time: Optional[int],
    end_time: Optional[int],
    page_size_seconds: int = PAGE_SIZE_SECONDS,
) -> Tuple[int, Optional[int]]:
    """Return number of API pages needed for the selected period.

    If period timestamps are available, the app exports the full period by
    calculating how many 300-second API chunks are needed. If timestamps are
    missing, it uses a fallback empty-page stopping strategy.
    """
    if start_time is None or end_time is None:
        return FALLBACK_MAX_PAGES_PER_ATHLETE, None

    duration_seconds = max(0, int(math.ceil(float(end_time) - float(start_time))))
    if duration_seconds == 0:
        return 1, duration_seconds

    pages = max(1, int(math.ceil(duration_seconds / page_size_seconds)))
    return pages, duration_seconds


def fetch_all_velocity_for_athlete(
    base_url: str,
    api_token: str,
    period_id: str,
    athlete_id: str,
    stream_type: Optional[str],
    start_time: Optional[int],
    end_time: Optional[int],
) -> Tuple[List[Dict[str, Any]], str]:
    """Return (sensor blocks, diagnostic note).

    The note is only meaningful when no samples came back; it records the
    period window requested and what the first empty page looked like.
    """
    all_blocks: List[Dict[str, Any]] = []
    pages_to_fetch, duration_seconds = estimate_pages_for_period(start_time, end_time)

    if start_time is None or end_time is None:
        window_note = "period has no usable start/end timestamps, requested without a time window"
    else:
        window_note = (
            f"window {datetime.fromtimestamp(start_time, tz=timezone.utc):%Y-%m-%d %H:%M:%S} to "
            f"{datetime.fromtimestamp(end_time, tz=timezone.utc):%H:%M:%S} UTC "
            f"({duration_seconds}s, {pages_to_fetch} page(s) planned)"
        )
    empty_note = ""

    for page in range(1, pages_to_fetch + 1):
        blocks, payload_description = get_period_sensor_page(
            base_url=base_url,
            api_token=api_token,
            period_id=period_id,
            athlete_id=athlete_id,
            stream_type=stream_type,
            start_time=start_time,
            end_time=end_time,
            page=page,
            page_size_seconds=PAGE_SIZE_SECONDS,
            nulls=True,
        )

        rows_on_page = sum(len(block.get("data", [])) for block in blocks if isinstance(block, dict))

        if rows_on_page == 0:
            empty_note = f"{window_note}; page {page} returned {payload_description}"
            break

        all_blocks.extend(blocks)
        time.sleep(0.05)  # small pause to reduce request pressure

    return all_blocks, empty_note


def build_r_ready_velocity_export(export_df: pd.DataFrame) -> pd.DataFrame:
    """Return the minimal CSV format needed for the R analysis.

    Catapult provides time as ts + cs. We keep ts/cs internally to preserve
    10Hz timing precision, then export a simple elapsed time variable. The
    analysis uses Catapult `v` velocity to match OpenField Sensor CSV Velocity;
    `rv` velocity is retained only for audit where available.
    """
    required = ["athlete_name", "timestamp_s", "velocity_mps"]
    missing = [col for col in required if col not in export_df.columns]
    if missing:
        raise ValueError(f"Missing required export column(s): {missing}")

    minimal = export_df.copy()
    minimal = minimal.sort_values("timestamp_s")

    first_timestamp = pd.to_numeric(minimal["timestamp_s"], errors="coerce").min()
    minimal["time_s"] = pd.to_numeric(minimal["timestamp_s"], errors="coerce") - first_timestamp
    minimal["time_s"] = minimal["time_s"].round(3)

    output_cols = ["athlete_name", "time_s", "velocity_mps"]
    if "raw_velocity_mps" in minimal.columns:
        output_cols.append("raw_velocity_mps")
    return minimal[output_cols]


def dataframe_to_csv_bytes(df: pd.DataFrame) -> bytes:
    buffer = io.StringIO()
    df.to_csv(buffer, index=False, quoting=csv.QUOTE_MINIMAL)
    return buffer.getvalue().encode("utf-8")


def dataframes_to_player_period_zip_bytes(df: pd.DataFrame, file_stub: str) -> bytes:
    """Create one CSV per athlete per selected period inside one ZIP file.

    The ZIP uses flat, readable filenames so the downloaded folder can be
    dropped straight into an R workflow. A manifest CSV is also included so the
    export can be checked quickly.
    """
    zip_buffer = io.BytesIO()
    manifest_rows: List[Dict[str, Any]] = []

    sort_cols = [
        col
        for col in ["period_order", "period_export_label", "athlete_name", "timestamp_s"]
        if col in df.columns
    ]

    if sort_cols:
        df = df.sort_values(sort_cols)

    group_cols = [
        "period_order",
        "period_export_label",
        "period_name",
        "period_id",
        "athlete_name",
        "athlete_id",
    ]

    group_cols = [col for col in group_cols if col in df.columns]

    with zipfile.ZipFile(zip_buffer, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        grouped = df.groupby(group_cols, dropna=False, sort=True)

        for group_key, export_df in grouped:
            if not isinstance(group_key, tuple):
                group_key = (group_key,)

            group_values = dict(zip(group_cols, group_key))
            period_order = int(group_values.get("period_order", 0) or 0)
            period_label = str(group_values.get("period_export_label", "period") or "period")
            period_name = str(group_values.get("period_name", "period") or "period")
            period_id = str(group_values.get("period_id", "") or "")
            athlete_name = str(group_values.get("athlete_name", "unknown_athlete") or "unknown_athlete")
            athlete_id = str(group_values.get("athlete_id", "") or "")

            safe_period = clean_filename(period_label)
            safe_athlete = clean_filename(athlete_name)
            safe_athlete_id = clean_filename(short_id(athlete_id, length=8))

            csv_name = f"{period_order:02d}_{safe_period}__{safe_athlete}__velocity_data.csv"

            if not safe_athlete or safe_athlete == "unknown_athlete":
                csv_name = f"{period_order:02d}_{safe_period}__athlete_{safe_athlete_id}__velocity_data.csv"

            export_df = export_df.sort_values("timestamp_s") if "timestamp_s" in export_df.columns else export_df
            r_ready_df = build_r_ready_velocity_export(export_df)
            zf.writestr(csv_name, dataframe_to_csv_bytes(r_ready_df))

            manifest_rows.append(
                {
                    "file_name": csv_name,
                    "athlete_name": athlete_name,
                    "athlete_id": athlete_id,
                    "period_order": period_order,
                    "period_export_label": period_label,
                    "period_name": period_name,
                    "period_id": period_id,
                    "rows": len(r_ready_df),
                    "first_time_s": r_ready_df["time_s"].min() if "time_s" in r_ready_df else None,
                    "last_time_s": r_ready_df["time_s"].max() if "time_s" in r_ready_df else None,
                }
            )

        if manifest_rows:
            manifest_df = pd.DataFrame(manifest_rows).sort_values(["period_order", "athlete_name"])
            zf.writestr("export_manifest.csv", dataframe_to_csv_bytes(manifest_df))

    zip_buffer.seek(0)
    return zip_buffer.getvalue()


# -----------------------------
# Deceleration analysis functions
# -----------------------------
def prepare_velocity_dataframe(export_df: pd.DataFrame) -> pd.DataFrame:
    """Convert exported Catapult rows into the analysis format used by the R script."""
    r_ready = build_r_ready_velocity_export(export_df)
    dat = pd.DataFrame(
        {
            "time_s": pd.to_numeric(r_ready["time_s"], errors="coerce"),
            "velocity_mps": pd.to_numeric(r_ready["velocity_mps"], errors="coerce"),
        }
    )
    dat = dat.dropna(subset=["time_s", "velocity_mps"])
    dat["velocity_mps"] = dat["velocity_mps"].clip(lower=0)
    dat = dat.sort_values("time_s").reset_index(drop=True)
    return dat


def find_decel_endpoint(
    dat: pd.DataFrame,
    down_idx: int,
    fs: float,
    settings: Dict[str, float],
) -> Tuple[Optional[int], str]:
    """Find Vlow using the first below-stop-zone trough.

    Endpoint rule for this app:
    1. After Vmax, velocity must drop below the rep threshold.
    2. From that drop-below-threshold point, search forward for the configured
       stop_search_after_down_s window.
    3. Find the FIRST time velocity passes below stop_zone_mps, currently 0.5 m/s.
    4. Track that first below-stop-zone trough until velocity passes back above
       stop_zone_mps during the rebound/backpedal.
    5. Vlow = the lowest velocity inside that first trough.

    This avoids two previous endpoint errors:
    - taking the first sample below the stop-zone threshold, which can be too early
    - taking the global lowest value in the full search window, which can select
      a later post-backpedal stop at 10Hz.
    """
    if dat.empty or pd.isna(fs) or fs <= 0:
        return None, "invalid_frequency"

    search_end = min(
        len(dat) - 1,
        down_idx + int(round(settings["stop_search_after_down_s"] * fs)),
    )

    if search_end < down_idx:
        return None, "invalid_search_window"

    stop_zone = settings["stop_zone_mps"]
    velocity = dat["velocity_mps"].to_numpy()
    stop_indices = list(range(down_idx, search_end + 1))

    first_below_idx = None
    for idx in stop_indices:
        if velocity[idx] < stop_zone:
            first_below_idx = idx
            break

    if first_below_idx is None:
        return None, "no_below_stop_zone_crossing"

    trough_indices = []
    for idx in range(first_below_idx, search_end + 1):
        if velocity[idx] < stop_zone:
            trough_indices.append(idx)
        else:
            # First rebound/backpedal crossing back above the stop zone.
            break

    if not trough_indices:
        return None, "empty_stop_zone_trough"

    trough_values = velocity[trough_indices]
    min_velocity = float(pd.Series(trough_values).min())
    vlow_candidates = [idx for idx in trough_indices if math.isclose(float(velocity[idx]), min_velocity, rel_tol=1e-9, abs_tol=1e-9)]
    vlow_idx = vlow_candidates[0] if vlow_candidates else trough_indices[int(pd.Series(trough_values).idxmin())]

    if trough_indices[-1] == search_end and velocity[search_end] < stop_zone:
        return vlow_idx, "vlow_first_stop_zone_trough_no_rebound_before_window_end"

    return vlow_idx, "vlow_first_below_stop_zone_trough"


def interpolate_descending_velocity_crossing(
    dat: pd.DataFrame,
    start_idx: int,
    end_idx: int,
    target_velocity: float,
) -> Tuple[Optional[float], Optional[float]]:
    """Interpolate the exact time where velocity crosses the 50% velocity-loss point.

    The method assumes local linear change between two neighbouring 10Hz samples.
    This avoids requiring an observed sample to land exactly on the halfway
    velocity-loss value.
    """
    section = dat.iloc[start_idx : end_idx + 1].reset_index(drop=True)

    if len(section) < 2:
        return None, None

    for i in range(len(section) - 1):
        v1 = float(section.loc[i, "velocity_mps"])
        v2 = float(section.loc[i + 1, "velocity_mps"])

        if v1 >= target_velocity and v2 <= target_velocity:
            t1 = float(section.loc[i, "time_s"])
            t2 = float(section.loc[i + 1, "time_s"])
            prop = 0 if v1 == v2 else (v1 - target_velocity) / (v1 - v2)
            crossing_time = t1 + prop * (t2 - t1)
            return crossing_time, target_velocity

    return None, None




def interpolate_descending_velocity_crossing_details(
    dat: pd.DataFrame,
    start_idx: int,
    end_idx: int,
    target_velocity: float,
) -> Dict[str, Optional[float]]:
    """Return full interpolation audit for the 50% velocity-loss point.

    The split point usually does not land exactly on a sampled 10Hz row. This
    function finds the two neighbouring samples that sit either side of the
    target velocity, then linearly interpolates the exact crossing time.
    """
    empty = {
        "split_time": None,
        "split_velocity": None,
        "split_pre_idx": None,
        "split_pre_time": None,
        "split_pre_velocity": None,
        "split_post_idx": None,
        "split_post_time": None,
        "split_post_velocity": None,
        "split_interpolation_proportion": None,
    }

    if dat.empty or end_idx <= start_idx:
        return empty

    for idx in range(start_idx, end_idx):
        v1 = float(dat.loc[idx, "velocity_mps"])
        v2 = float(dat.loc[idx + 1, "velocity_mps"])

        if v1 >= target_velocity and v2 <= target_velocity:
            t1 = float(dat.loc[idx, "time_s"])
            t2 = float(dat.loc[idx + 1, "time_s"])
            prop = 0.0 if v1 == v2 else (v1 - target_velocity) / (v1 - v2)
            crossing_time = t1 + prop * (t2 - t1)

            return {
                "split_time": crossing_time,
                "split_velocity": target_velocity,
                "split_pre_idx": float(idx),
                "split_pre_time": t1,
                "split_pre_velocity": v1,
                "split_post_idx": float(idx + 1),
                "split_post_time": t2,
                "split_post_velocity": v2,
                "split_interpolation_proportion": prop,
            }

    return empty

def build_qc_flags(
    fs: float,
    endpoint_method: str,
    endpoint_velocity: float,
    total_duration: float,
    split_time: Optional[float],
    settings: Dict[str, float],
) -> str:
    """Create compact quality-control notes for each detected rep."""
    flags: List[str] = []

    if pd.isna(fs) or fs <= 0:
        flags.append("invalid_frequency")
    elif fs < 8 or fs > 12:
        flags.append(f"frequency_unusual_{fs:.2f}Hz")

    if endpoint_method != "vlow_first_below_stop_zone_trough":
        flags.append(f"endpoint_{endpoint_method}")

    if endpoint_velocity >= settings["stop_zone_mps"]:
        flags.append("vlow_not_below_stop_zone")

    if total_duration <= 0:
        flags.append("invalid_duration")
    elif total_duration < 0.3:
        flags.append("very_short_braking_duration")
    elif total_duration > 3.0:
        flags.append("very_long_braking_duration")

    if split_time is None:
        flags.append("split_not_interpolated")

    return "; ".join(flags) if flags else "OK"


def detect_reps(dat: pd.DataFrame, settings: Dict[str, float], fs: float) -> pd.DataFrame:
    """Detect reps using the same rule as the existing R script, with audit fields."""
    columns = [
        "rep",
        "start_idx",
        "peak_idx",
        "down_idx",
        "end_idx",
        "endpoint_method",
    ]
    if len(dat) < 3 or pd.isna(fs) or fs <= 0:
        return pd.DataFrame(columns=columns)

    threshold = settings["rep_threshold_mps"]
    velocity = dat["velocity_mps"].to_numpy()
    above = velocity >= threshold

    upward_crossings = [idx + 1 for idx in range(len(above) - 1) if (not above[idx]) and above[idx + 1]]

    reps: List[Dict[str, Any]] = []
    rep_counter = 1
    last_used_idx = 0

    for start_idx in upward_crossings:
        if start_idx <= last_used_idx:
            continue

        below_after_start = [
            idx
            for idx in range(start_idx + 1, len(dat))
            if velocity[idx] < threshold
        ]

        if not below_after_start:
            continue

        down_idx = below_after_start[0]
        peak_region = list(range(start_idx, down_idx + 1))
        peak_values = velocity[peak_region]
        peak_velocity = float(peak_values.max())

        # If the maximum speed occurs across more than one adjacent sample,
        # use the LAST maximum sample. This matches the manual ADA convention:
        # last maximum after threshold, then Vlow in the first stop-zone trough.
        peak_candidate_indices = [
            idx
            for idx in peak_region
            if math.isclose(float(velocity[idx]), peak_velocity, rel_tol=1e-9, abs_tol=1e-9)
        ]
        peak_idx = peak_candidate_indices[-1] if peak_candidate_indices else peak_region[int(peak_values.argmax())]

        if peak_velocity < settings["min_peak_speed_mps"]:
            continue

        end_idx, endpoint_method = find_decel_endpoint(dat=dat, down_idx=down_idx, fs=fs, settings=settings)

        if end_idx is None or end_idx <= peak_idx:
            continue

        reps.append(
            {
                "rep": rep_counter,
                "start_idx": start_idx,
                "peak_idx": peak_idx,
                "down_idx": down_idx,
                "end_idx": end_idx,
                "endpoint_method": endpoint_method,
            }
        )

        last_used_idx = end_idx
        rep_counter += 1

    return pd.DataFrame(reps, columns=columns)


def analyse_player_period(
    export_df: pd.DataFrame,
    athlete_name: str,
    period_label: str,
    settings: Dict[str, float] = DECEL_SETTINGS,
    squad_group: str = GROUP_OUTFIELD,
) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """Analyse one athlete-period and return rep metrics plus detection notes.

    This version includes a deep-dive audit trail so manual checks can compare
    the exact peak, endpoint and interpolated split selected by the app.
    """
    dat = prepare_velocity_dataframe(export_df)

    if len(dat) < 3:
        notes = pd.DataFrame(
            [{"Athlete": athlete_name, "Period": period_label, "Note": "Not enough valid velocity samples"}]
        )
        return pd.DataFrame(), notes

    dt = dat["time_s"].diff().median()
    fs = 1 / dt if pd.notna(dt) and dt > 0 else float("nan")

    reps = detect_reps(dat, settings, fs)

    if reps.empty:
        notes = pd.DataFrame(
            [{"Athlete": athlete_name, "Period": period_label, "Note": "No valid reps detected"}]
        )
        return pd.DataFrame(), notes

    output_rows: List[Dict[str, Any]] = []

    for _, rep_row in reps.iterrows():
        start_idx = int(rep_row["start_idx"])
        peak_idx = int(rep_row["peak_idx"])
        down_idx = int(rep_row["down_idx"])
        end_idx = int(rep_row["end_idx"])
        endpoint_method = str(rep_row.get("endpoint_method", "unknown"))

        start_time = float(dat.loc[start_idx, "time_s"])
        peak_time = float(dat.loc[peak_idx, "time_s"])
        down_time = float(dat.loc[down_idx, "time_s"])
        end_time = float(dat.loc[end_idx, "time_s"])

        start_velocity = float(dat.loc[start_idx, "velocity_mps"])
        peak_velocity = float(dat.loc[peak_idx, "velocity_mps"])
        down_velocity = float(dat.loc[down_idx, "velocity_mps"])
        end_velocity = float(dat.loc[end_idx, "velocity_mps"])

        velocity_loss = peak_velocity - end_velocity
        total_duration = end_time - peak_time
        total_deceleration = velocity_loss / total_duration if total_duration > 0 else float("nan")

        split_velocity = peak_velocity - 0.5 * velocity_loss
        split_details = interpolate_descending_velocity_crossing_details(
            dat=dat,
            start_idx=peak_idx,
            end_idx=end_idx,
            target_velocity=split_velocity,
        )
        split_time = split_details["split_time"]

        if split_time is None:
            early_duration = float("nan")
            late_duration = float("nan")
            early_velocity_loss = float("nan")
            late_velocity_loss = float("nan")
            early_deceleration = float("nan")
            late_deceleration = float("nan")
        else:
            early_duration = split_time - peak_time
            late_duration = end_time - split_time
            early_velocity_loss = peak_velocity - split_velocity
            late_velocity_loss = split_velocity - end_velocity
            early_deceleration = early_velocity_loss / early_duration if early_duration > 0 else float("nan")
            late_deceleration = late_velocity_loss / late_duration if late_duration > 0 else float("nan")

        qc_flags = build_qc_flags(
            fs=fs,
            endpoint_method=endpoint_method,
            endpoint_velocity=end_velocity,
            total_duration=total_duration,
            split_time=split_time,
            settings=settings,
        )

        output_rows.append(
            {
                "Athlete": athlete_name,
                "Squad Group": squad_group,
                "Period": period_label,
                "Rep": int(rep_row["rep"]),
                "Start Time (s)": start_time,
                "Start Velocity (m/s)": start_velocity,
                "Peak Time (s)": peak_time,
                "Peak Velocity (m/s)": peak_velocity,
                "Drop Below Threshold Time (s)": down_time,
                "Drop Below Threshold Velocity (m/s)": down_velocity,
                "Endpoint Time (s)": end_time,
                "Endpoint Velocity (m/s)": end_velocity,
                "Velocity Loss (m/s)": velocity_loss,
                "Braking Duration (s)": total_duration,
                "Split Time (s)": split_time,
                "Split Velocity (m/s)": split_velocity,
                "Split Pre Time (s)": split_details["split_pre_time"],
                "Split Pre Velocity (m/s)": split_details["split_pre_velocity"],
                "Split Post Time (s)": split_details["split_post_time"],
                "Split Post Velocity (m/s)": split_details["split_post_velocity"],
                "Split Interpolation Proportion": split_details["split_interpolation_proportion"],
                "Early Duration (s)": early_duration,
                "Late Duration (s)": late_duration,
                "Early Velocity Loss (m/s)": early_velocity_loss,
                "Late Velocity Loss (m/s)": late_velocity_loss,
                "Total Deceleration (m/s/s)": total_deceleration,
                "Early Stage Deceleration (m/s/s)": early_deceleration,
                "Late Stage Deceleration (m/s/s)": late_deceleration,
                "Endpoint Method": endpoint_method,
                "Estimated Frequency (Hz)": fs,
                "Rep Threshold Used (m/s)": settings["rep_threshold_mps"],
                "Min Peak Speed Used (m/s)": settings["min_peak_speed_mps"],
                "QC Flags": qc_flags,
            }
        )

    return pd.DataFrame(output_rows), pd.DataFrame()


def round_numeric_columns(df: pd.DataFrame, decimals: int = 3) -> pd.DataFrame:
    """Round numeric columns for cleaner Excel output without changing column structure."""
    if df.empty:
        return df
    cleaned = df.copy()
    numeric_cols = cleaned.select_dtypes(include=["number"]).columns
    cleaned[numeric_cols] = cleaned[numeric_cols].round(decimals)
    return cleaned


def build_outcomes_sheet(rep_metrics: pd.DataFrame, test_date_label: str) -> pd.DataFrame:
    """Primary output: each athlete's best TOTAL rep and the matching early/late values.

    Early and late values are not independently maximised. They are taken from the
    same rep that produced the athlete's best total deceleration.
    """
    columns = [
        "Athlete",
        "Date of Test",
        "Total Deceleration (m/s/s)",
        "Early Stage Deceleration (m/s/s)",
        "Late Stage Deceleration (m/s/s)",
    ]

    if rep_metrics.empty:
        return pd.DataFrame(columns=columns)

    required = [
        "Athlete",
        "Total Deceleration (m/s/s)",
        "Early Stage Deceleration (m/s/s)",
        "Late Stage Deceleration (m/s/s)",
    ]
    missing = [col for col in required if col not in rep_metrics.columns]
    if missing:
        return pd.DataFrame(columns=columns)

    metrics = rep_metrics.copy()
    metrics["Total Deceleration (m/s/s)"] = pd.to_numeric(
        metrics["Total Deceleration (m/s/s)"], errors="coerce"
    )
    metrics = metrics.dropna(subset=["Athlete", "Total Deceleration (m/s/s)"])

    if metrics.empty:
        return pd.DataFrame(columns=columns)

    best_indices = metrics.groupby("Athlete", dropna=False)["Total Deceleration (m/s/s)"].idxmax()
    best_reps = metrics.loc[best_indices].copy()

    outcomes = pd.DataFrame(
        {
            "Athlete": best_reps["Athlete"],
            "Date of Test": test_date_label,
            "Total Deceleration (m/s/s)": best_reps["Total Deceleration (m/s/s)"],
            "Early Stage Deceleration (m/s/s)": best_reps["Early Stage Deceleration (m/s/s)"],
            "Late Stage Deceleration (m/s/s)": best_reps["Late Stage Deceleration (m/s/s)"],
        }
    )

    outcomes = outcomes.sort_values("Athlete").reset_index(drop=True)
    return round_numeric_columns(outcomes)


def build_rep_breakdown_sheet(rep_metrics: pd.DataFrame, test_date_label: str) -> pd.DataFrame:
    """Readable per-rep sheet: outcomes for every detected rep."""
    columns = [
        "Athlete",
        "Squad Group",
        "Date of Test",
        "Period",
        "Rep",
        "Peak Velocity (m/s)",
        "Total Deceleration (m/s/s)",
        "Early Stage Deceleration (m/s/s)",
        "Late Stage Deceleration (m/s/s)",
        "QC Flags",
    ]

    if rep_metrics.empty:
        return pd.DataFrame(columns=columns)

    breakdown = rep_metrics.copy()
    breakdown["Date of Test"] = test_date_label
    existing = [col for col in columns if col in breakdown.columns]
    breakdown = breakdown[existing].sort_values(["Athlete", "Period", "Rep"], na_position="last")
    return round_numeric_columns(breakdown)


def build_deep_dive_rep_audit(rep_metrics: pd.DataFrame) -> pd.DataFrame:
    """Create a focused audit sheet showing exactly what the app selected."""
    audit_cols = [
        "Athlete",
        "Athlete ID",
        "Squad Group",
        "Period",
        "Period Name",
        "Period ID",
        "Rep",
        "Start Time (s)",
        "Start Velocity (m/s)",
        "Peak Time (s)",
        "Peak Velocity (m/s)",
        "Drop Below Threshold Time (s)",
        "Drop Below Threshold Velocity (m/s)",
        "Endpoint Time (s)",
        "Endpoint Velocity (m/s)",
        "Velocity Loss (m/s)",
        "Braking Duration (s)",
        "Split Time (s)",
        "Split Velocity (m/s)",
        "Split Pre Time (s)",
        "Split Pre Velocity (m/s)",
        "Split Post Time (s)",
        "Split Post Velocity (m/s)",
        "Split Interpolation Proportion",
        "Early Duration (s)",
        "Late Duration (s)",
        "Early Velocity Loss (m/s)",
        "Late Velocity Loss (m/s)",
        "Total Deceleration (m/s/s)",
        "Early Stage Deceleration (m/s/s)",
        "Late Stage Deceleration (m/s/s)",
        "Endpoint Method",
        "Estimated Frequency (Hz)",
        "Rep Threshold Used (m/s)",
        "Min Peak Speed Used (m/s)",
        "QC Flags",
    ]
    existing = [col for col in audit_cols if col in rep_metrics.columns]
    return rep_metrics[existing].copy() if existing else pd.DataFrame(columns=audit_cols)


def analyse_extracted_velocity_data(df: pd.DataFrame, test_date_label: str) -> Dict[str, pd.DataFrame]:
    """Run deceleration analysis and return a fluid, ordered Excel workbook structure.

    Workbook intent:
    1. Outcomes = the only sheet needed for reporting/import: each athlete's best
       TOTAL rep, with early and late values from that exact same rep.
    2. Rep Breakdown = all detected reps and their key outputs.
    3. Deep Dive Points = the exact start/peak/drop/endpoint/split points used.
    4. Settings/notes/errors = audit trail.
    """
    group_cols = [
        "period_order",
        "period_export_label",
        "period_name",
        "period_id",
        "athlete_name",
        "athlete_id",
        "squad_group",
    ]
    group_cols = [col for col in group_cols if col in df.columns]

    metrics_frames: List[pd.DataFrame] = []
    notes_frames: List[pd.DataFrame] = []
    processing_errors: List[Dict[str, str]] = []

    if not group_cols:
        processing_errors.append({"Athlete": "", "Period": "", "Error": "No grouping columns found in extracted data"})
    else:
        for group_key, export_df in df.groupby(group_cols, dropna=False, sort=True):
            if not isinstance(group_key, tuple):
                group_key = (group_key,)
            group_values = dict(zip(group_cols, group_key))

            athlete_name = str(group_values.get("athlete_name", "Unknown athlete") or "Unknown athlete")
            period_label = str(group_values.get("period_export_label", "Period") or "Period")
            period_name = str(group_values.get("period_name", period_label) or period_label)
            period_id = str(group_values.get("period_id", "") or "")
            athlete_id = str(group_values.get("athlete_id", "") or "")
            squad_group = str(group_values.get("squad_group", GROUP_OUTFIELD) or GROUP_OUTFIELD)

            # Goalkeepers are analysed with the lower GK speed gates; everyone
            # else uses the unchanged outfield thresholds.
            group_settings = settings_for_group(squad_group)

            try:
                metrics, notes = analyse_player_period(
                    export_df=export_df,
                    athlete_name=athlete_name,
                    period_label=period_label,
                    settings=group_settings,
                    squad_group=squad_group,
                )

                if not metrics.empty:
                    # Column order is Athlete, Squad Group, Period, ...
                    # so Athlete ID goes at 1 and the period fields after Period.
                    metrics.insert(1, "Athlete ID", athlete_id)
                    metrics.insert(4, "Period Name", period_name)
                    metrics.insert(5, "Period ID", period_id)
                    metrics_frames.append(metrics)

                if not notes.empty:
                    notes["Athlete ID"] = athlete_id
                    notes["Squad Group"] = squad_group
                    notes["Period Name"] = period_name
                    notes["Period ID"] = period_id
                    notes_frames.append(notes)
            except Exception as exc:
                processing_errors.append(
                    {
                        "Athlete": athlete_name,
                        "Athlete ID": athlete_id,
                        "Squad Group": squad_group,
                        "Period": period_label,
                        "Period Name": period_name,
                        "Period ID": period_id,
                        "Error": str(exc),
                    }
                )

    rep_metrics_columns = [
        "Athlete",
        "Athlete ID",
        "Squad Group",
        "Period",
        "Period Name",
        "Period ID",
        "Rep",
        "Start Time (s)",
        "Start Velocity (m/s)",
        "Peak Time (s)",
        "Peak Velocity (m/s)",
        "Drop Below Threshold Time (s)",
        "Drop Below Threshold Velocity (m/s)",
        "Endpoint Time (s)",
        "Endpoint Velocity (m/s)",
        "Velocity Loss (m/s)",
        "Braking Duration (s)",
        "Split Time (s)",
        "Split Velocity (m/s)",
        "Split Pre Time (s)",
        "Split Pre Velocity (m/s)",
        "Split Post Time (s)",
        "Split Post Velocity (m/s)",
        "Split Interpolation Proportion",
        "Early Duration (s)",
        "Late Duration (s)",
        "Early Velocity Loss (m/s)",
        "Late Velocity Loss (m/s)",
        "Total Deceleration (m/s/s)",
        "Early Stage Deceleration (m/s/s)",
        "Late Stage Deceleration (m/s/s)",
        "Endpoint Method",
        "Estimated Frequency (Hz)",
        "Rep Threshold Used (m/s)",
        "Min Peak Speed Used (m/s)",
        "QC Flags",
    ]

    rep_metrics = pd.concat(metrics_frames, ignore_index=True) if metrics_frames else pd.DataFrame(columns=rep_metrics_columns)
    rep_metrics = rep_metrics[[col for col in rep_metrics_columns if col in rep_metrics.columns]]

    detection_notes = pd.concat(notes_frames, ignore_index=True) if notes_frames else pd.DataFrame(
        columns=["Athlete", "Athlete ID", "Squad Group", "Period", "Period Name", "Period ID", "Note"]
    )
    processing_errors_df = pd.DataFrame(processing_errors)
    if processing_errors_df.empty:
        processing_errors_df = pd.DataFrame(
            columns=["Athlete", "Athlete ID", "Squad Group", "Period", "Period Name", "Period ID", "Error"]
        )

    outcomes = build_outcomes_sheet(rep_metrics, test_date_label)
    rep_breakdown = build_rep_breakdown_sheet(rep_metrics, test_date_label)
    deep_dive_rep_audit = round_numeric_columns(build_deep_dive_rep_audit(rep_metrics))

    # Per-group outcome sheets. The combined Outcomes sheet is kept for import;
    # these two exist so GK and outfield results can be read separately without
    # filtering, which is what the squad tabs show on screen.
    outcomes_outfield = build_outcomes_sheet(
        rep_metrics[rep_metrics.get("Squad Group", GROUP_OUTFIELD) == GROUP_OUTFIELD]
        if "Squad Group" in rep_metrics.columns else rep_metrics,
        test_date_label,
    )
    outcomes_gk = build_outcomes_sheet(
        rep_metrics[rep_metrics["Squad Group"] == GROUP_GK]
        if "Squad Group" in rep_metrics.columns else pd.DataFrame(),
        test_date_label,
    )

    settings_sheet = pd.DataFrame(
        {
            "Setting": [
                "Primary Outcome Sheet",
                "Best Rep Rule",
                "Squad Groups",
                "Goalkeeper Identification",
                "Rep Detection Rule",
                "Rep Threshold (Outfield)",
                "Minimum Peak Speed (Outfield)",
                "Rep Threshold (Goalkeeper)",
                "Minimum Peak Speed (Goalkeeper)",
                "Deceleration Endpoint",
                "Endpoint Search Window",
                "Stop-Zone Velocity",
                "Early/Late Split",
                "Smoothing/Filtering",
                "Deep Dive Points",
            ],
            "Value": [
                "Outcomes sheet reports one row per athlete: athlete name, date of test, best total deceleration, and the early/late values from that same best-total rep.",
                "Best rep is selected by maximum Total Deceleration only. Early and late are not independently maximised; they correspond to the athlete's best-total rep.",
                f"Athletes are split into {GROUP_OUTFIELD} and {GROUP_GK}. Each group is analysed with its own rep threshold and minimum peak speed, shown below. Both threshold sets are fixed in the app and cannot be changed at run time, so every session uses the same definition. Every other rule is identical across groups. The Squad Group column on the Rep Breakdown and Deep Dive Points sheets shows which group each rep belongs to, and every rep also records the exact thresholds used.",
                f"Goalkeepers are identified automatically from the Catapult athlete position (slug '{'/'.join(sorted(GK_POSITION_SLUGS))}' or a position name containing 'goalkeeper'/'keeper'), as returned by the period athletes endpoint. The analyst can override this per athlete in the app before extraction.",
                f"Velocity crosses above the group rep threshold, reaches a valid peak, drops below that threshold, then reaches Vlow in the first below-{DECEL_SETTINGS['stop_zone_mps']:g} m/s stopping trough.",
                f"{DECEL_SETTINGS['rep_threshold_mps']:g} m/s",
                f"{DECEL_SETTINGS['min_peak_speed_mps']:g} m/s",
                f"{DECEL_SETTINGS_GK['rep_threshold_mps']:g} m/s",
                f"{DECEL_SETTINGS_GK['min_peak_speed_mps']:g} m/s",
                f"Vlow endpoint: after dropping below the rep threshold, velocity must pass below {DECEL_SETTINGS['stop_zone_mps']:g} m/s. Vlow is the lowest velocity inside the first below-{DECEL_SETTINGS['stop_zone_mps']:g} m/s stopping trough, before velocity passes back above {DECEL_SETTINGS['stop_zone_mps']:g} m/s during rebound/backpedal.",
                f"{DECEL_SETTINGS['stop_search_after_down_s']} s after dropping below threshold",
                f"{DECEL_SETTINGS['stop_zone_mps']} m/s",
                "Interpolated 50% of velocity loss using local linear interpolation between neighbouring samples.",
                "None. Calculations use Catapult `v` velocity, which is intended to align with OpenField Sensor CSV `Velocity`. Catapult `rv` velocity is retained for audit only. Negative analysis velocity values are clipped to zero to match the original R script.",
                "Deep Dive Points sheet shows start, peak, threshold-crossing, endpoint, split time/velocity, interpolation bracketing points/proportion, endpoint method, estimated frequency and QC flags.",
            ],
        }
    )

    # Ordered dictionary insertion controls workbook sheet order.
    return {
        "Outcomes": outcomes,
        "Outcomes - Outfield": outcomes_outfield,
        "Outcomes - GK": outcomes_gk,
        "Rep Breakdown": rep_breakdown,
        "Deep Dive Points": deep_dive_rep_audit,
        "Detection Notes": detection_notes,
        "Settings": settings_sheet,
        "Processing Errors": processing_errors_df,
    }

def analysis_results_to_excel_bytes(results: Dict[str, pd.DataFrame]) -> bytes:
    """Create an Excel workbook in memory containing the analysis outputs."""
    buffer = io.BytesIO()
    with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
        for sheet_name, sheet_df in results.items():
            safe_sheet = sheet_name[:31]
            sheet_df.to_excel(writer, sheet_name=safe_sheet, index=False)
            ws = writer.sheets[safe_sheet]
            for column_cells in ws.columns:
                header = str(column_cells[0].value) if column_cells[0].value is not None else ""
                max_length = len(header)
                for cell in column_cells[1: min(len(column_cells), 200)]:
                    if cell.value is not None:
                        max_length = max(max_length, len(str(cell.value)))
                ws.column_dimensions[column_cells[0].column_letter].width = min(max(max_length + 2, 12), 38)
            ws.freeze_panes = "A2"
    buffer.seek(0)
    return buffer.getvalue()




def _safe_float(value: Any) -> Optional[float]:
    try:
        if value is None or pd.isna(value):
            return None
        return float(value)
    except Exception:
        return None


def _fmt_float(value: Any, digits: int = 2, suffix: str = "") -> str:
    val = _safe_float(value)
    if val is None:
        return "—"
    return f"{val:.{digits}f}{suffix}"



def add_point_trace(
    fig: go.Figure,
    row: Dict[str, Any],
    time_col: str,
    vel_col: str,
    name: str,
    symbol: str = "circle",
    color: str = "#111827",
    size: int = 12,
    showlegend: bool = False,
) -> None:
    """Add a modern layered event marker with a soft halo and solid core."""
    t = _safe_float(row.get(time_col))
    v = _safe_float(row.get(vel_col))
    if t is None or v is None:
        return

    fig.add_trace(
        go.Scatter(
            x=[t],
            y=[v],
            mode="markers",
            name=name,
            showlegend=False,
            marker={
                "size": size + 8,
                "symbol": symbol,
                "color": color,
                "opacity": 0.14,
                "line": {"width": 0},
            },
            hoverinfo="skip",
        )
    )

    fig.add_trace(
        go.Scatter(
            x=[t],
            y=[v],
            mode="markers",
            name=name,
            showlegend=showlegend,
            marker={
                "size": size,
                "symbol": symbol,
                "color": color,
                "line": {"width": 2.6, "color": "white"},
            },
            hovertemplate=f"{name}<br>time=%{{x:.3f}} s<br>velocity=%{{y:.3f}} m/s<extra></extra>",
        )
    )


def _metric_card(label: str, value: str, subtext: str = "", accent: str = "#0F172A") -> str:
    """Modern compact metric card styled like a performance dashboard."""
    return (
        f'<div style="border:1px solid rgba(148,163,184,.24); border-radius:18px; padding:18px 20px; '
        f'background:linear-gradient(180deg, #ffffff 0%, #f8fafc 100%); '
        f'box-shadow:0 10px 24px rgba(15,23,42,.055); min-height:128px; margin-bottom:30px; overflow:hidden;">'
        f'<div style="width:34px; height:4px; border-radius:999px; background:{accent}; margin-bottom:14px;"></div>'
        f'<div style="font-size:11px; text-transform:uppercase; letter-spacing:.095em; color:#64748B; font-weight:850; margin-bottom:8px;">{label}</div>'
        f'<div style="font-size:32px; line-height:1.05; color:#0B1220; font-weight:900; letter-spacing:-.03em;">{value}</div>'
        f'<div style="font-size:12px; color:#64748B; margin-top:12px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;">{subtext}</div>'
        f'</div>'
    )


def build_rep_visualisation(raw_df: pd.DataFrame, rep_row: pd.Series) -> Tuple[go.Figure, pd.DataFrame]:
    athlete = str(rep_row.get("Athlete", ""))
    period = str(rep_row.get("Period", ""))

    trace_df = raw_df.copy()
    if "athlete_name" in trace_df.columns:
        trace_df = trace_df[trace_df["athlete_name"].astype(str) == athlete]
    if "period_export_label" in trace_df.columns:
        trace_df = trace_df[trace_df["period_export_label"].astype(str) == period]

    dat = prepare_velocity_dataframe(trace_df)

    peak_time = _safe_float(rep_row.get("Peak Time (s)"))
    split_time = _safe_float(rep_row.get("Split Time (s)"))
    endpoint_time = _safe_float(rep_row.get("Endpoint Time (s)"))

    if dat.empty or peak_time is None or endpoint_time is None:
        return go.Figure(), pd.DataFrame()

    window_start = max(0, peak_time - 0.65)
    window_end = endpoint_time + 0.65
    rep_trace = dat[(dat["time_s"] >= window_start) & (dat["time_s"] <= window_end)].copy()

    row_dict = rep_row.to_dict()

    peak_v = _safe_float(row_dict.get("Peak Velocity (m/s)"))
    split_v = _safe_float(row_dict.get("Split Velocity (m/s)"))
    endpoint_v = _safe_float(row_dict.get("Endpoint Velocity (m/s)"))

    pre_t = _safe_float(row_dict.get("Split Pre Time (s)"))
    pre_v = _safe_float(row_dict.get("Split Pre Velocity (m/s)"))
    post_t = _safe_float(row_dict.get("Split Post Time (s)"))
    post_v = _safe_float(row_dict.get("Split Post Velocity (m/s)"))
    prop = _safe_float(row_dict.get("Split Interpolation Proportion"))
    prop_pct = prop * 100 if prop is not None else None

    # WHOOP-style palette: muted context, high-contrast phase colours.
    context_colour = "#CBD5E1"
    context_line = "rgba(148,163,184,0.62)"
    early_colour = "#FF3B3F"
    late_colour = "#10B981"
    split_colour = "#0F766E"
    interp_colour = "#8B5CF6"
    vmax_colour = "#FF3B3F"
    vlow_colour = "#10B981"

    fig = go.Figure()

    def _segment_points(start_t: Optional[float], start_v: Optional[float], end_t: Optional[float], end_v: Optional[float]) -> pd.DataFrame:
        if None in [start_t, start_v, end_t, end_v]:
            return pd.DataFrame(columns=["time_s", "velocity_mps"])
        interior = rep_trace[(rep_trace["time_s"] > start_t) & (rep_trace["time_s"] < end_t)][["time_s", "velocity_mps"]].copy()
        boundary = pd.DataFrame({"time_s": [start_t, end_t], "velocity_mps": [start_v, end_v]})
        seg = pd.concat([boundary.iloc[[0]], interior, boundary.iloc[[1]]], ignore_index=True)
        return seg.sort_values("time_s")

    # Full trace: grey context only. No text labels on the graph.
    fig.add_trace(
        go.Scatter(
            x=rep_trace["time_s"],
            y=rep_trace["velocity_mps"],
            mode="lines+markers",
            name="Velocity trace",
            line={"width": 2.1, "color": context_line, "shape": "spline", "smoothing": 0.25},
            marker={"size": 6, "color": context_colour, "line": {"width": 1.2, "color": "white"}},
            opacity=0.92,
            hovertemplate="raw sample<br>time=%{x:.3f} s<br>velocity=%{y:.3f} m/s<extra></extra>",
            showlegend=False,
        )
    )

    # Early and late braking phases, filled down to 0 m/s.
    early_seg = _segment_points(peak_time, peak_v, split_time, split_v)
    if not early_seg.empty:
        fig.add_trace(
            go.Scatter(
                x=early_seg["time_s"],
                y=early_seg["velocity_mps"],
                mode="lines+markers",
                name="Early phase",
                line={"width": 4.4, "color": early_colour, "shape": "spline", "smoothing": 0.25},
                marker={"size": 7.5, "color": early_colour, "line": {"width": 1.4, "color": "white"}},
                fill="tozeroy",
                fillcolor="rgba(255,59,63,0.105)",
                hovertemplate="early phase<br>time=%{x:.3f} s<br>velocity=%{y:.3f} m/s<extra></extra>",
                showlegend=False,
            )
        )

    late_seg = _segment_points(split_time, split_v, endpoint_time, endpoint_v)
    if not late_seg.empty:
        fig.add_trace(
            go.Scatter(
                x=late_seg["time_s"],
                y=late_seg["velocity_mps"],
                mode="lines+markers",
                name="Late phase",
                line={"width": 4.4, "color": late_colour, "shape": "spline", "smoothing": 0.25},
                marker={"size": 7.5, "color": late_colour, "line": {"width": 1.4, "color": "white"}},
                fill="tozeroy",
                fillcolor="rgba(16,185,129,0.12)",
                hovertemplate="late phase<br>time=%{x:.3f} s<br>velocity=%{y:.3f} m/s<extra></extra>",
                showlegend=False,
            )
        )

    # Interpolation bracket: subtle, hoverable only.
    if None not in [pre_t, pre_v, post_t, post_v]:
        fig.add_trace(
            go.Scatter(
                x=[pre_t, post_t],
                y=[pre_v, post_v],
                mode="lines+markers",
                name="Interpolation samples",
                line={"dash": "dot", "width": 2.0, "color": "rgba(139,92,246,0.8)"},
                marker={"size": 8, "symbol": "circle-open", "color": "white", "line": {"width": 1.8, "color": interp_colour}},
                hovertemplate="interpolation sample<br>time=%{x:.3f} s<br>velocity=%{y:.3f} m/s<extra></extra>",
                showlegend=False,
            )
        )

    # Event markers: simple circles/rings instead of star/diamond/x symbols.
    add_point_trace(fig, row_dict, "Peak Time (s)", "Peak Velocity (m/s)", "Vmax", "circle", vmax_colour, 15)
    add_point_trace(fig, row_dict, "Split Time (s)", "Split Velocity (m/s)", "50% split", "circle", split_colour, 14)
    add_point_trace(fig, row_dict, "Endpoint Time (s)", "Endpoint Velocity (m/s)", "Vlow", "circle", vlow_colour, 15)

    # Modern guide treatment: remove intersecting event lines and use one subtle
    # horizontal Vmax reference line plus a quiet baseline.
    if peak_v is not None:
        fig.add_shape(
            type="line",
            x0=peak_time,
            x1=window_end,
            y0=peak_v,
            y1=peak_v,
            xref="x",
            yref="y",
            line={"dash": "dot", "width": 1.35, "color": "rgba(255,59,63,0.35)"},
            layer="below",
        )
        fig.add_annotation(
            x=window_end,
            y=peak_v,
            text=f"{peak_v:.2f} m/s",
            showarrow=False,
            xanchor="right",
            yanchor="bottom",
            font={"size": 10, "color": "rgba(255,59,63,0.72)"},
            bgcolor="rgba(255,255,255,0.8)",
            borderpad=2,
        )

    # Subtle point labels: Vmax, 50%, Vlow.
    def _add_point_label(x: Optional[float], y: Optional[float], label: str, colour: str, dx: float = 0.0, dy: float = 0.0) -> None:
        if x is None or y is None:
            return
        fig.add_annotation(
            x=x,
            y=y,
            text=label,
            showarrow=False,
            xshift=dx,
            yshift=dy,
            font={"size": 11, "color": colour, "family": "Inter, Arial, sans-serif"},
            bgcolor="rgba(255,255,255,0.0)",
        )

    _add_point_label(peak_time, peak_v, "Vmax", vmax_colour, dx=0, dy=28)
    _add_point_label(split_time, split_v, "50%", split_colour, dx=2, dy=24)
    _add_point_label(endpoint_time, endpoint_v, "Vlow", vlow_colour, dx=0, dy=22)

    total = _safe_float(row_dict.get("Total Deceleration (m/s/s)"))
    early = _safe_float(row_dict.get("Early Stage Deceleration (m/s/s)"))
    late = _safe_float(row_dict.get("Late Stage Deceleration (m/s/s)"))

    y_max = float(rep_trace["velocity_mps"].max()) + 1.12 if not rep_trace.empty else None

    rep_number = int(rep_row.get("Rep", 0)) if pd.notna(rep_row.get("Rep", None)) else ""
    fig.update_layout(
        title={"text": f"{athlete}  ·  {period}  ·  Rep {rep_number}", "x": 0.01, "xanchor": "left", "font": {"size": 18, "color": "#0F172A", "family": "Inter, Arial, sans-serif"}},
        xaxis_title="Time (s)",
        yaxis_title="Raw velocity (m/s)",
        hovermode="closest",
        template="plotly_white",
        showlegend=False,
        margin={"l": 56, "r": 28, "t": 62, "b": 54},
        height=560,
        plot_bgcolor="white",
        paper_bgcolor="white",
    )
    fig.update_xaxes(
        range=[window_start, window_end],
        showgrid=False,
        zeroline=False,
        showline=False,
        ticks="outside",
        tickfont={"size": 11, "color": "#64748B"},
        title_font={"size": 13, "color": "#64748B"},
    )
    if y_max is not None:
        fig.update_yaxes(
            range=[0, y_max],
            showgrid=False,
            zeroline=False,
            showline=False,
            ticks="outside",
            tickfont={"size": 11, "color": "#64748B"},
            title_font={"size": 13, "color": "#64748B"},
        )

    summary = pd.DataFrame(
        [
            {"Item": "Vmax", "Time (s)": row_dict.get("Peak Time (s)"), "Velocity (m/s)": row_dict.get("Peak Velocity (m/s)"), "Detail": "Detected maximum velocity in the rep window; if tied, app uses the last max sample"},
            {"Item": "Vlow endpoint", "Time (s)": row_dict.get("Endpoint Time (s)"), "Velocity (m/s)": row_dict.get("Endpoint Velocity (m/s)"), "Detail": row_dict.get("Endpoint Method", "")},
            {"Item": "50% split", "Time (s)": row_dict.get("Split Time (s)"), "Velocity (m/s)": row_dict.get("Split Velocity (m/s)"), "Detail": "Interpolated 50% velocity-loss point"},
            {"Item": "Interpolation pre sample", "Time (s)": row_dict.get("Split Pre Time (s)"), "Velocity (m/s)": row_dict.get("Split Pre Velocity (m/s)"), "Detail": "Raw sample immediately before target split velocity"},
            {"Item": "Interpolation post sample", "Time (s)": row_dict.get("Split Post Time (s)"), "Velocity (m/s)": row_dict.get("Split Post Velocity (m/s)"), "Detail": "Raw sample immediately after target split velocity"},
            {"Item": "Interpolation percentage", "Time (s)": prop_pct, "Velocity (m/s)": None, "Detail": "0% = pre sample, 100% = post sample"},
            {"Item": "Total deceleration", "Time (s)": row_dict.get("Braking Duration (s)"), "Velocity (m/s)": total, "Detail": "Velocity loss / Vmax-to-Vlow duration"},
            {"Item": "Early deceleration", "Time (s)": row_dict.get("Early Duration (s)"), "Velocity (m/s)": early, "Detail": "Vmax to interpolated 50% split"},
            {"Item": "Late deceleration", "Time (s)": row_dict.get("Late Duration (s)"), "Velocity (m/s)": late, "Detail": "Interpolated 50% split to Vlow"},
        ]
    )

    return fig, round_numeric_columns(summary)

def render_rep_visualiser(
    raw_df: pd.DataFrame,
    deep_dive_points: pd.DataFrame,
    key_suffix: str = "",
) -> None:
    """Interactive player/rep graph shown inside the app after extraction.

    key_suffix keeps the widget keys unique when the visualiser is rendered more
    than once on the same page, which happens with the squad group tabs.
    """
    if raw_df.empty or deep_dive_points.empty:
        return

    required_cols = {"Athlete", "Period", "Rep"}
    if not required_cols.issubset(set(deep_dive_points.columns)):
        st.warning("Rep visualiser could not be loaded because required audit columns are missing.")
        return

    st.subheader("Rep visualiser")
    st.caption("Select an athlete and rep to inspect the velocity samples, Vmax, Vlow endpoint and interpolated 50% velocity-loss split.")

    athletes = sorted([str(a) for a in deep_dive_points["Athlete"].dropna().unique()])
    if not athletes:
        return

    selected_athlete = st.selectbox("Visualiser athlete", athletes, key=f"visualiser_athlete{key_suffix}")
    athlete_reps = deep_dive_points[deep_dive_points["Athlete"].astype(str) == selected_athlete].copy()

    def rep_label(row: pd.Series) -> str:
        total = _safe_float(row.get("Total Deceleration (m/s/s)"))
        total_text = f" | Total {total:.2f} m/s²" if total is not None else ""
        return f"{row.get('Period', 'Period')} | Rep {int(row.get('Rep', 0))}{total_text}"

    athlete_reps["_rep_label"] = athlete_reps.apply(rep_label, axis=1)
    rep_labels = athlete_reps["_rep_label"].tolist()
    selected_rep_label = st.selectbox("Visualiser rep", rep_labels, key=f"visualiser_rep{key_suffix}")
    rep_row = athlete_reps[athlete_reps["_rep_label"] == selected_rep_label].iloc[0]

    fig, summary = build_rep_visualisation(raw_df, rep_row)
    st.plotly_chart(fig, use_container_width=True)

    callouts = st.columns(5)
    callouts[0].markdown(_metric_card("Vmax", _fmt_float(rep_row.get("Peak Velocity (m/s)"), 2, " m/s"), f"at {_fmt_float(rep_row.get('Peak Time (s)'), 2, ' s')}", "#FF3B3F"), unsafe_allow_html=True)
    callouts[1].markdown(_metric_card("Total decel", _fmt_float(rep_row.get("Total Deceleration (m/s/s)"), 2, " m/s²"), f"duration {_fmt_float(rep_row.get('Braking Duration (s)'), 2, ' s')}", "#0B1220"), unsafe_allow_html=True)
    callouts[2].markdown(_metric_card("Early decel", _fmt_float(rep_row.get("Early Stage Deceleration (m/s/s)"), 2, " m/s²"), "Vmax → 50% split", "#FF3B3F"), unsafe_allow_html=True)
    callouts[3].markdown(_metric_card("Late decel", _fmt_float(rep_row.get("Late Stage Deceleration (m/s/s)"), 2, " m/s²"), "50% split → Vlow", "#10B981"), unsafe_allow_html=True)
    callouts[4].markdown(_metric_card("Interp. %", f"{(_safe_float(rep_row.get('Split Interpolation Proportion')) * 100):.0f}%" if _safe_float(rep_row.get("Split Interpolation Proportion")) is not None else "—", "0% = pre, 100% = post", "#8B5CF6"), unsafe_allow_html=True)
    st.markdown("<div style='height:10px'></div>", unsafe_allow_html=True)

    with st.expander("Selected rep calculation detail", expanded=True):
        st.dataframe(summary, use_container_width=True)


def render_latest_outputs(
    state_prefix: str = "",
    group_label: str = "Athletes",
    group_settings: Optional[Dict[str, float]] = None,
) -> None:
    """Render the latest extraction/analysis saved in session state.

    This lets the athlete/rep visualiser remain interactive after widgets cause
    Streamlit to rerun the script. state_prefix scopes both the stored results
    and the widget keys to one squad group, so each top-level tab renders its
    own outputs independently.
    """
    if f"{state_prefix}latest_analysis_results" not in st.session_state:
        return

    settings = group_settings if group_settings is not None else DECEL_SETTINGS
    analysis_results = st.session_state[f"{state_prefix}latest_analysis_results"]
    raw_df = st.session_state.get(f"{state_prefix}latest_raw_df", pd.DataFrame())
    excel_bytes = st.session_state.get(f"{state_prefix}latest_excel_bytes")
    zip_bytes = st.session_state.get(f"{state_prefix}latest_zip_bytes")
    file_stub = st.session_state.get(f"{state_prefix}latest_file_stub", "catapult_deceleration_analysis")
    zip_stub = st.session_state.get(f"{state_prefix}latest_zip_stub", "catapult_10hz_velocity")
    failed_requests = st.session_state.get(f"{state_prefix}latest_failed_requests", [])

    outcomes = analysis_results.get("Outcomes", pd.DataFrame())
    rep_breakdown = analysis_results.get("Rep Breakdown", pd.DataFrame())
    deep_dive_points = analysis_results.get("Deep Dive Points", pd.DataFrame())
    detection_notes = analysis_results.get("Detection Notes", pd.DataFrame())
    processing_errors_df = analysis_results.get("Processing Errors", pd.DataFrame())

    st.subheader(f"{group_label}: calculated outputs")
    if rep_breakdown.empty:
        st.warning(
            f"No valid deceleration reps were detected at the {settings['rep_threshold_mps']:g} / "
            f"{settings['min_peak_speed_mps']:g} m/s thresholds for this group. "
            "Download the Excel output and review the Detection Notes sheet."
        )
    else:
        athlete_count = rep_breakdown["Athlete"].nunique() if "Athlete" in rep_breakdown.columns else 0
        st.success(f"Detected {len(rep_breakdown):,} valid rep(s) across {athlete_count} athlete(s).")
        st.write("Outcomes: best total rep per athlete")
        st.dataframe(outcomes, use_container_width=True)

        render_rep_visualiser(raw_df, deep_dive_points, key_suffix=f"_{state_prefix}")

    col_a, col_b = st.columns(2)
    with col_a:
        if excel_bytes:
            st.download_button(
                label=f"Download {group_label} results (.xlsx)",
                data=excel_bytes,
                file_name=f"{file_stub}.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                type="primary",
                key=f"{state_prefix}dl_xlsx",
            )
    with col_b:
        if zip_bytes:
            st.download_button(
                label=f"Download {group_label} raw CSVs (.zip)",
                data=zip_bytes,
                file_name=f"{zip_stub}_player_period_files.zip",
                mime="application/zip",
                key=f"{state_prefix}dl_zip",
            )

    if failed_requests:
        st.warning(f"{len(failed_requests)} request(s) failed. Outputs were still created for successful requests.")
        with st.expander("Failed requests"):
            for item in failed_requests:
                st.write(item)

    with st.expander("Rep breakdown preview"):
        st.dataframe(rep_breakdown.head(300), use_container_width=True)

    with st.expander("Deep dive points preview"):
        st.dataframe(deep_dive_points.head(300), use_container_width=True)

    if not detection_notes.empty:
        with st.expander("Detection notes"):
            st.dataframe(detection_notes, use_container_width=True)

    if not processing_errors_df.empty:
        with st.expander("Processing errors"):
            st.dataframe(processing_errors_df, use_container_width=True)

    with st.expander("Analysis rule used"):
        st.markdown(
            f"""
- This tab analyses **{group_label}** only, at fixed thresholds of `{settings['rep_threshold_mps']:g} m/s` (rep threshold) and `{settings['min_peak_speed_mps']:g} m/s` (minimum peak speed).
- Rep starts when velocity crosses above `{settings['rep_threshold_mps']:g} m/s` and must peak at `{settings['min_peak_speed_mps']:g} m/s` or higher.
- The other squad group is analysed on its own tab, with its own thresholds. Only these two speed gates differ; every rule below is identical for both.
- Braking phase starts from Vmax and ends at Vlow.
- Vlow is the lowest velocity in the first below-`{settings['stop_zone_mps']:g} m/s` stopping trough after dropping below `{settings['rep_threshold_mps']:g} m/s`.
- The first point below `{settings['stop_zone_mps']:g} m/s` is **not** automatically used; the app tracks that first trough and takes its minimum value before rebound/backpedal crosses back above `{settings['stop_zone_mps']:g} m/s`.
- Endpoint search uses a `{settings['stop_search_after_down_s']:g} s` window after dropping below threshold.
- Early and late deceleration are split at the interpolated 50% velocity-loss point.
- The interpolation uses the two neighbouring 10Hz points either side of the target velocity and stores the interpolation proportion.
- The Outcomes sheet reports each athlete's best total deceleration rep, with early/late taken from that same rep.
- The Rep Breakdown sheet shows every detected rep.
- The Deep Dive Points sheet shows peak, threshold drop, Vlow endpoint, interpolation bracket, split time and QC flags.
            """
        )

# -----------------------------
# Main app
# -----------------------------
if not check_app_password():
    st.stop()

st.title("Catapult OpenField Deceleration Analysis Exporter")
st.caption("Select activity/periods, extract raw 10Hz velocity, calculate ADA/deceleration outcomes, and export a deep-dive audit workbook.")

with st.sidebar:
    st.header("Settings")

    region = st.selectbox(
        "Region",
        options=list(REGION_BASE_URLS.keys()),
        index=0,
        help="For UK/Europe, use EMEA / Europe.",
    )
    base_url = REGION_BASE_URLS[region]

    api_token = st.text_input(
        "Catapult API token",
        type="password",
        help="This is used only during the current session. It is not saved in code or written to disk.",
    )

    selected_date = st.date_input("Session date")

    # Stream type is intentionally not exposed in the UI.
    # If omitted, Catapult returns the stream type assigned to the period/activity in OpenField.
    stream_type = None

    # Thresholds are fixed for both groups and are not exposed in the UI, so the
    # analysis definition cannot be changed at run time. To alter them, edit
    # DECEL_SETTINGS / DECEL_SETTINGS_GK at the top of this file.
    st.divider()
    st.subheader("Analysis thresholds")
    st.caption(
        f"Outfield: {DECEL_SETTINGS['rep_threshold_mps']:g} / "
        f"{DECEL_SETTINGS['min_peak_speed_mps']:g} m/s  \n"
        f"Goalkeeper: {DECEL_SETTINGS_GK['rep_threshold_mps']:g} / "
        f"{DECEL_SETTINGS_GK['min_peak_speed_mps']:g} m/s  \n"
        "Rep threshold / minimum peak speed. Fixed for all sessions."
    )

    if st.button("Log out of app"):
        for key in list(st.session_state.keys()):
            del st.session_state[key]
        st.rerun()


# -----------------------------
# Per-group workflow
# -----------------------------
def run_group_workflow(
    squad_group: str,
    base_url: str,
    api_token: str,
    selected_date,
    stream_type: Optional[str],
) -> None:
    """Run the full select -> extract -> analyse -> download flow for one squad group.

    Each top-level tab calls this once. Everything is namespaced by group via
    state_prefix, so the Outfield and Goalkeeper tabs keep independent period
    selections, athlete selections and results, and only extract their own
    athletes from Catapult.
    """
    group_settings = settings_for_group(squad_group)
    is_gk_tab = squad_group == GROUP_GK

    group_label = "Goalkeepers" if is_gk_tab else "Outfield players"
    group_noun = "goalkeeper" if is_gk_tab else "outfield"
    group_slug = "gk" if is_gk_tab else "outfield"
    state_prefix = f"{group_slug}_"

    st.info(
        "This app does not export full activities. It uses the selected activity only to find the correct testing period(s), "
        "then exports the full selected period(s) for all athletes using internal 300-second API chunks. "
        "The main output is an Excel file containing calculated deceleration metrics plus a deep-dive audit sheet showing the exact peak, endpoint and split used for every rep. A raw CSV ZIP is still available as a backup."
    )

    if not api_token:
        st.warning("Enter your Catapult API token in the sidebar to begin.")
        return

    start_unix, end_unix = unix_range_for_date(selected_date)

    col1, col2 = st.columns([1, 2])

    with col1:
        load_clicked = st.button("Load activities and periods", type="primary", key=f"{state_prefix}load")

    with col2:
        st.write(
            f"Selected date range: `{datetime.fromtimestamp(start_unix, tz=timezone.utc).isoformat()}` "
            f"to `{datetime.fromtimestamp(end_unix, tz=timezone.utc).isoformat()}`"
        )

    if load_clicked:
        with st.spinner("Loading periods and activities from Catapult..."):
            try:
                all_periods = get_all_periods(base_url, api_token)
                periods_for_date = filter_periods_by_date(all_periods, start_unix, end_unix)
                activities = get_activities_optional(base_url, api_token, start_unix, end_unix)
                activity_options = build_activity_options(
                    periods_for_date=periods_for_date,
                    activities=activities,
                    selected_start_unix=start_unix,
                    selected_end_unix=end_unix,
                )

                st.session_state[f"{state_prefix}periods_for_date"] = periods_for_date
                st.session_state[f"{state_prefix}activity_options"] = activity_options
                st.session_state[f"{state_prefix}activities_loaded"] = True

                st.success(
                    f"Loaded {len(periods_for_date)} period(s) on this date across "
                    f"{len(activity_options)} activity option(s)."
                )
            except Exception as exc:
                st.session_state[f"{state_prefix}activities_loaded"] = False
                st.error("Could not load Catapult data.")
                st.exception(exc)

    if not st.session_state.get(f"{state_prefix}activities_loaded"):
        return

    activity_options = st.session_state.get(f"{state_prefix}activity_options", {})

    if not activity_options:
        st.error("No activities/periods found for the selected date.")
        return

    selected_activity_label = st.selectbox(
        "Select activity",
        options=list(activity_options.keys()),
        key=f"{state_prefix}activity",
    )

    selected_activity_bundle = activity_options[selected_activity_label]
    activity_periods = selected_activity_bundle["periods"]

    if not activity_periods:
        st.error("No periods found for this activity.")
        return

    # Show only the period name in normal use. If duplicate period names exist
    # within the selected activity, label them as Name 1, Name 2, etc. This is useful
    # for repeated testing bouts such as two separate "Deceleration" periods.
    period_base_labels = [period_display_name(period) for period in activity_periods]
    name_seen: Dict[str, int] = {}
    period_options: Dict[str, Dict[str, Any]] = {}
    period_export_labels: Dict[str, str] = {}
    period_orders: Dict[str, int] = {}

    for period_index, (period, base_label) in enumerate(zip(activity_periods, period_base_labels), start=1):
        name_seen[base_label] = name_seen.get(base_label, 0) + 1
        duplicate_number = name_seen[base_label]

        # Label for the dropdown. If you have two periods both called
        # "Deceleration", the app shows "Deceleration 1" and "Deceleration 2".
        label = base_label
        if period_base_labels.count(base_label) > 1:
            label = f"{base_label} {duplicate_number}"

        period_id_for_label = str(period.get("id", f"period_{period_index}"))
        period_options[label] = period
        period_export_labels[period_id_for_label] = label
        period_orders[period_id_for_label] = period_index

    selected_period_labels = st.multiselect(
        "Select period(s)",
        options=list(period_options.keys()),
        help="Select one or more testing bouts. Example: Deceleration 1 and Deceleration 2.",
        key=f"{state_prefix}periods",
    )

    if not selected_period_labels:
        st.warning("Select at least one period to export.")
        return

    selected_periods = [period_options[label] for label in selected_period_labels]

    if len(selected_periods) > 1:
        st.caption(
            f"Selected {len(selected_periods)} periods. The ZIP will contain one CSV per athlete per selected period."
        )

    long_periods = []
    missing_time_periods = []
    for period in selected_periods:
        period_start = parse_epoch(period.get("start_time"))
        period_end = parse_epoch(period.get("end_time"))
        _, duration_seconds = estimate_pages_for_period(period_start, period_end)
        if duration_seconds is None:
            missing_time_periods.append(period_display_name(period))
        elif duration_seconds > LONG_EXPORT_WARNING_SECONDS:
            long_periods.append((period_display_name(period), duration_seconds))

    if long_periods:
        st.warning(
            "One or more selected periods is longer than 30 minutes. The app will still try to export the full period(s), "
            "but this may take longer because every athlete is exported in internal API chunks."
        )

    if missing_time_periods:
        st.warning(
            "One or more selected periods does not have usable start/end timestamps. The app will use a fallback paging "
            "strategy and stop when Catapult returns no more data."
        )

    # -----------------------------
    # Athletes in this group
    # -----------------------------
    # Catapult returns position, position_id and position_name on the period
    # athletes endpoint, so goalkeepers are identified without an extra lookup.
    # Each tab only ever loads, extracts and reports its own group.
    # The athlete list is cached per period selection so adjusting the squad
    # does not re-hit the API on every Streamlit rerun.
    squad_signature = "|".join(sorted(str(p.get("id", "")) for p in selected_periods))

    if st.session_state.get(f"{state_prefix}squad_signature") != squad_signature:
        with st.spinner(f"Loading {group_noun} athletes for the selected period(s)..."):
            squad_athletes: Dict[str, Dict[str, Any]] = {}
            squad_load_errors: List[str] = []

            for period in selected_periods:
                period_id = str(period.get("id", ""))
                if not period_id:
                    continue
                try:
                    for athlete in get_athletes_in_period(base_url, api_token, period_id):
                        athlete_id = str(safe_get(athlete, ["id", "athlete_id"], ""))
                        if athlete_id:
                            squad_athletes[athlete_id] = athlete
                except Exception as exc:
                    squad_load_errors.append(f"{period_display_name(period)}: {exc}")

            st.session_state[f"{state_prefix}squad_signature"] = squad_signature
            st.session_state[f"{state_prefix}squad_athletes"] = squad_athletes
            st.session_state[f"{state_prefix}squad_load_errors"] = squad_load_errors
            # Clearing the stored selection re-seeds it from Catapult positions.
            # The multiselect's own keyed state must be cleared too: a keyed
            # widget ignores `default` once it has a value, so without this an
            # athlete who only appears in a newly added period is listed but
            # never pre-selected.
            st.session_state.pop(f"{state_prefix}selected_athlete_ids", None)
            st.session_state.pop(f"{state_prefix}athletes", None)

    squad_athletes = st.session_state.get(f"{state_prefix}squad_athletes", {})
    squad_load_errors = st.session_state.get(f"{state_prefix}squad_load_errors", [])

    if squad_load_errors:
        st.warning("Some athlete lists could not be loaded. The squad list may be incomplete.")
        with st.expander("Athlete loading errors"):
            for item in squad_load_errors:
                st.write(item)

    if not squad_athletes:
        st.error("No athletes could be loaded for the selected period(s).")
        return

    athlete_label_by_id: Dict[str, str] = {}
    for athlete_id, athlete in squad_athletes.items():
        first = str(safe_get(athlete, ["first_name", "athlete_first_name"], "")).strip()
        last = str(safe_get(athlete, ["last_name", "athlete_last_name"], "")).strip()
        name = " ".join([first, last]).strip() or athlete_id
        slug = athlete_position_slug(athlete)
        athlete_label_by_id[athlete_id] = f"{name} ({slug})" if slug else name

    # Athletes belonging to this tab's group, by Catapult position.
    auto_group_ids = [
        aid for aid, athlete in squad_athletes.items()
        if (is_goalkeeper(athlete) if squad_group == GROUP_GK else not is_goalkeeper(athlete))
    ]
    sorted_ids = sorted(squad_athletes.keys(), key=lambda aid: athlete_label_by_id[aid].lower())
    default_ids = st.session_state.get(f"{state_prefix}selected_athlete_ids", auto_group_ids)

    st.subheader(f"{group_label} in this period")

    if auto_group_ids:
        st.caption(
            f"Found {len(auto_group_ids)} {group_noun} athlete(s) from Catapult position data, "
            f"out of {len(squad_athletes)} in the period. Adjust below if any are wrong."
        )
    else:
        st.caption(
            f"No {group_noun} athletes were identified from Catapult position data across "
            f"{len(squad_athletes)} athlete(s) in this period. Select them manually below."
        )

    selected_athlete_ids = st.multiselect(
        f"{group_label} to analyse",
        options=sorted_ids,
        default=[aid for aid in default_ids if aid in squad_athletes],
        format_func=lambda aid: athlete_label_by_id.get(aid, aid),
        help=(
            "Pre-filled from the Catapult position field. Only these athletes are "
            "extracted and analysed on this tab."
        ),
        key=f"{state_prefix}athletes",
    )
    st.session_state[f"{state_prefix}selected_athlete_ids"] = selected_athlete_ids

    include_ids = set(selected_athlete_ids)

    if not include_ids:
        st.warning(f"Select at least one athlete to analyse on the {group_label} tab.")
        return

    st.caption(
        f"**{len(include_ids)} athlete(s)** will be analysed at "
        f"{group_settings['rep_threshold_mps']:g} / {group_settings['min_peak_speed_mps']:g} m/s "
        f"(rep threshold / minimum peak speed)."
    )

    extract_clicked = st.button(
        f"Extract and calculate {group_noun} deceleration metrics",
        type="primary",
        key=f"{state_prefix}extract",
    )

    if extract_clicked:
        all_rows: List[Dict[str, Any]] = []
        failed_requests: List[str] = []
        export_jobs: List[Dict[str, Any]] = []

        with st.spinner(f"Loading {group_noun} athletes for selected period(s)..."):
            for period in selected_periods:
                period_id = str(period.get("id", ""))
                if not period_id:
                    failed_requests.append(f"{period_display_name(period)}: selected period has no period ID.")
                    continue

                try:
                    athletes = get_athletes_in_period(base_url, api_token, period_id)
                except Exception as exc:
                    failed_requests.append(f"{period_display_name(period)}: could not load athletes: {exc}")
                    continue

                if not athletes:
                    failed_requests.append(f"{period_display_name(period)}: no athletes found.")
                    continue

                for athlete in athletes:
                    athlete_id = str(safe_get(athlete, ["id", "athlete_id"], ""))
                    # This tab extracts only its own group's athletes.
                    if athlete_id not in include_ids:
                        continue
                    export_jobs.append({"period": period, "athlete": athlete})

        if not export_jobs:
            st.error(f"No export jobs were created. Check that the selected {group_noun} athletes are in the selected period(s).")
            if failed_requests:
                with st.expander("Failed setup requests"):
                    for item in failed_requests:
                        st.write(item)
            return

        st.write(
            f"Preparing **{len(export_jobs)} athlete-period analysis job(s)** from "
            f"**{len(selected_periods)} selected period(s)**."
        )

        progress = st.progress(0)
        status = st.empty()

        for idx, job in enumerate(export_jobs, start=1):
            period = job["period"]
            athlete = job["athlete"]

            period_id = str(period.get("id", ""))
            period_start = parse_epoch(period.get("start_time"))
            period_end = parse_epoch(period.get("end_time"))
            period_export_label = period_export_labels.get(period_id, period_display_name(period))
            period_order = period_orders.get(period_id, idx)

            athlete_id = str(safe_get(athlete, ["id", "athlete_id"], ""))
            first = str(safe_get(athlete, ["first_name", "athlete_first_name"], "")).strip()
            last = str(safe_get(athlete, ["last_name", "athlete_last_name"], "")).strip()
            athlete_name = " ".join([first, last]).strip() or athlete_id

            status.write(
                f"Extracting {idx}/{len(export_jobs)}: {period_export_label} — {athlete_name}"
            )

            try:
                sensor_blocks, empty_note = fetch_all_velocity_for_athlete(
                    base_url=base_url,
                    api_token=api_token,
                    period_id=period_id,
                    athlete_id=athlete_id,
                    stream_type=stream_type,
                    start_time=period_start,
                    end_time=period_end,
                )

                athlete_rows = flatten_sensor_payload(
                    sensor_blocks=sensor_blocks,
                    athlete=athlete,
                    period=period,
                    activity_label=selected_activity_label,
                    period_export_label=period_export_label,
                    period_order=period_order,
                    squad_group=squad_group,
                )
                if not athlete_rows:
                    # Not an HTTP error, but the analyst needs to know which
                    # athlete came back empty and what Catapult actually sent.
                    failed_requests.append(
                        f"{period_export_label} — {athlete_name} ({athlete_id}): no sensor samples returned "
                        f"({empty_note or 'blocks returned but contained no samples'})"
                    )
                all_rows.extend(athlete_rows)
            except Exception as exc:
                failed_requests.append(f"{period_export_label} — {athlete_name} ({athlete_id}): {exc}")

            progress.progress(idx / len(export_jobs))
            time.sleep(0.05)

        status.write("Extraction complete.")

        if not all_rows:
            st.error("No velocity rows were returned. Check that the selected period(s) are full-synced and have sensor data.")
            if failed_requests:
                with st.expander("Failed requests"):
                    for item in failed_requests:
                        st.write(item)
            return

        df = pd.DataFrame(all_rows)

        # Stable export column order.
        ordered_columns = [
            "athlete_name",
            "athlete_id",
            "squad_group",
            "position",
            "position_name",
            "activity_name",
            "activity_id",
            "period_name",
            "period_export_label",
            "period_order",
            "period_id",
            "stream_type",
            "device_id",
            "timestamp_unix_s",
            "centiseconds",
            "timestamp_s",
            "datetime_utc",
            "velocity_mps",
            "raw_velocity_mps",
        ]
        df = df[[col for col in ordered_columns if col in df.columns]]

        n_periods_returned = df["period_id"].nunique() if "period_id" in df.columns else len(selected_periods)
        n_athletes_returned = df["athlete_name"].nunique() if "athlete_name" in df.columns else 0

        st.success(
            f"Velocity extraction complete: {len(df):,} rows across {n_athletes_returned} athlete(s) and {n_periods_returned} period(s)."
        )

        if failed_requests:
            st.warning(f"{len(failed_requests)} request(s) failed. CSVs were still created for successful requests.")
            with st.expander("Failed requests"):
                for item in failed_requests:
                    st.write(item)

        if len(selected_periods) == 1:
            period_stub = selected_periods[0].get("name", "period")
        else:
            period_stub = "multi_period"

        file_stub = clean_filename(
            f"catapult_{group_slug}_deceleration_analysis_{selected_date}_{period_stub}"
        )

        with st.spinner("Calculating deceleration metrics..."):
            test_date_label = selected_date.strftime("%d/%m/%Y") if hasattr(selected_date, "strftime") else str(selected_date)
            analysis_results = analyse_extracted_velocity_data(df, test_date_label=test_date_label)
            excel_bytes = analysis_results_to_excel_bytes(analysis_results)

        zip_stub = clean_filename(f"catapult_{group_slug}_10hz_velocity_{selected_date}_{period_stub}")
        zip_bytes = dataframes_to_player_period_zip_bytes(df, file_stub=zip_stub)

        st.session_state[f"{state_prefix}latest_analysis_results"] = analysis_results
        st.session_state[f"{state_prefix}latest_raw_df"] = df
        st.session_state[f"{state_prefix}latest_excel_bytes"] = excel_bytes
        st.session_state[f"{state_prefix}latest_zip_bytes"] = zip_bytes
        st.session_state[f"{state_prefix}latest_file_stub"] = file_stub
        st.session_state[f"{state_prefix}latest_zip_stub"] = zip_stub
        st.session_state[f"{state_prefix}latest_failed_requests"] = failed_requests

        st.success("Extraction and analysis complete. Outputs are shown below.")

    render_latest_outputs(state_prefix=state_prefix, group_label=group_label, group_settings=group_settings)


# -----------------------------
# Top-level squad tabs
# -----------------------------
# Outfield and Goalkeepers are fully separate workflows. Each tab selects its
# own periods, extracts only its own athletes and produces its own workbook.
outfield_tab, gk_tab = st.tabs(["Outfield", "Goalkeepers"])

with outfield_tab:
    run_group_workflow(
        squad_group=GROUP_OUTFIELD,
        base_url=base_url,
        api_token=api_token,
        selected_date=selected_date,
        stream_type=stream_type,
    )

with gk_tab:
    run_group_workflow(
        squad_group=GROUP_GK,
        base_url=base_url,
        api_token=api_token,
        selected_date=selected_date,
        stream_type=stream_type,
    )
