# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A single-file Streamlit app (`app.py`, ~2100 lines) that pulls 10Hz velocity data from the Catapult OpenField Connect API for a chosen testing period, detects deceleration ("ADA") reps, and exports an Excel workbook of deceleration outcomes plus a ZIP of per-athlete raw CSVs.

There are no tests, no linter config, no build step, and no package structure. All logic lives in `app.py`.

## Commands

```bash
pip install -r requirements.txt
streamlit run app.py
```

The devcontainer auto-starts the app on port 8501 via `postAttachCommand`.

Local runs need `.streamlit/secrets.toml` containing `APP_PASSWORD = "..."` (never commit it). On Streamlit Cloud this lives in App > Settings > Secrets.

To exercise the app you need a live Catapult API token, pasted at runtime in the sidebar — it is deliberately never stored in secrets, code, or disk.

## Architecture

`app.py` is organised top-to-bottom in labelled comment-banner sections, and the "Main app" section (~line 1827) executes at import time as a linear Streamlit script gated by `st.stop()` calls. Editing the main flow means editing straight-line script code, not functions.

### Data pipeline

1. **Period discovery** — `/periods` returns everything; `filter_periods_by_date` narrows to the selected date, and `build_activity_options` groups periods under their parent activity. Activity lookup (`get_activities_optional`) is deliberately best-effort: it tries several parameter shapes and silently returns `[]` on failure, because the app can still work from `activity_id` on the periods themselves.
2. **Extraction** — Catapult's sensor endpoint requires *both* `period_id` and `athlete_id`, so the app fans out over `get_athletes_in_period` and loops one athlete at a time. `fetch_all_velocity_for_athlete` pages in `PAGE_SIZE_SECONDS` (300s) chunks, with page count derived from the period's start/end timestamps; when those are missing it falls back to `FALLBACK_MAX_PAGES_PER_ATHLETE` and stops on the first empty page.
3. **Flattening** — `flatten_sensor_payload` turns nested sensor blocks into one row per 10Hz sample, carrying `period_export_label` and `period_order` (UI-assigned, used for grouping, sorting, and filenames — they are not Catapult fields).
4. **Analysis** — `analyse_extracted_velocity_data` groups by athlete × period and calls `analyse_player_period` per group, collecting per-rep metrics, detection notes, and processing errors.
5. **Output** — an Excel workbook (sheet order comes from dict insertion order in `analyse_extracted_velocity_data`) plus a ZIP of R-ready CSVs with an `export_manifest.csv`. Both are built in memory; nothing is written to disk.

### Velocity fields: `v` vs `rv`

The API request asks for `ts,cs,v,rv`. **All analysis uses `velocity_mps` (`v`)** because it matches the OpenField Sensor CSV `Velocity` column. `raw_velocity_mps` (`rv`) is carried through to exports for audit only. The README still describes an older `ts,cs,rv` raw-velocity-only export and is out of date on this point.

Time is reconstructed as `ts + cs/100` to preserve 10Hz precision, then `build_r_ready_velocity_export` rebases it to an elapsed `time_s` starting at zero per athlete-period.

### The deceleration algorithm

This is the domain core and the part most likely to need changes. All thresholds live in the `DECEL_SETTINGS` dict near the top of the file; the docstrings on `detect_reps` and `find_decel_endpoint` encode the sport-science definition and explain which earlier endpoint rules were rejected and why. Read them before changing behaviour.

The rule, per rep:

- Rep starts where velocity crosses **above** `rep_threshold_mps` (4.5).
- Peak = the **last** sample at maximum velocity before dropping back below threshold (matches the manual ADA convention). Rep is discarded if peak < `min_peak_speed_mps` (5.5).
- `down_idx` = first sample back below threshold. From there, search forward `stop_search_after_down_s` (1.2s).
- Vlow (endpoint) = the lowest velocity inside the **first** contiguous trough below `stop_zone_mps` (0.5), ending at the rebound back above the stop zone. Taking the global minimum of the window instead would wrongly select a later post-backpedal stop.
- Reps cannot overlap: the next rep must start after the previous rep's endpoint.

Metrics derive from peak→endpoint: total deceleration, plus early/late stages split at 50% of velocity loss. The split time is **linearly interpolated** between the bracketing 10Hz samples (`interpolate_descending_velocity_crossing_details`), and the bracketing points and interpolation proportion are exported so a manual check can reproduce the number.

No smoothing or filtering is applied; negative velocities are clipped to zero to match the original R script this port reproduces.

`build_qc_flags` attaches per-rep warnings (unusual sample frequency, non-standard endpoint method, Vlow not below the stop zone, implausible braking duration, failed interpolation). A clean rep reads `OK`.

### Outcomes sheet semantics

`build_outcomes_sheet` picks each athlete's best rep by **Total Deceleration only**. The early and late values reported are from that same rep — they are not independently maximised. This is intentional; preserve it.

### Auditability

The workbook is designed so a practitioner can verify any number by hand: `Deep Dive Points` exposes every index the algorithm chose (start, peak, drop, endpoint, split, interpolation brackets, estimated sample frequency), and the `Settings` sheet writes out the active thresholds as prose generated from `DECEL_SETTINGS`. If you change the algorithm, update the `Settings` sheet text in `analyse_extracted_velocity_data` to match, or the workbook will misdescribe itself.

`build_rep_visualisation` / `render_rep_visualiser` draw the same points on a Plotly trace for on-screen checking.

### Session state

Results are stashed under `latest_*` keys (`latest_analysis_results`, `latest_raw_df`, `latest_excel_bytes`, `latest_zip_bytes`, `latest_file_stub`, `latest_zip_stub`, `latest_failed_requests`) so `render_latest_outputs()` can re-render download buttons and the visualiser across Streamlit reruns without re-hitting the API. Any new output must be persisted there or it will vanish on the next widget interaction.

"Log out of app" clears **all** session state, not just the auth flag.

## Conventions

- Failures are collected, not raised: per-athlete extraction errors accumulate in `failed_requests` and per-group analysis errors in the `Processing Errors` sheet, so one bad athlete never aborts a squad-wide export. Keep this behaviour when adding steps.
- Catapult payload shapes vary; read fields through `safe_get(item, ["id", "athlete_id"])` with fallback key lists rather than direct indexing, and use `extract_list` to unwrap responses that may be a bare list or wrapped in a `data` key.
- Column sets are declared as explicit ordered lists and then filtered with `[col for col in cols if col in df.columns]`, so a missing upstream field degrades instead of raising.
- Never log, cache, or persist the API token. `request_json` translates 401/403/404/422 into human-readable messages without echoing credentials.
