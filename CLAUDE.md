# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A single-file Streamlit app (`app.py`, ~2500 lines) that pulls 10Hz velocity data from the Catapult OpenField Connect API for a chosen testing period, detects deceleration ("ADA") reps, and exports an Excel workbook of deceleration outcomes plus a ZIP of per-athlete raw CSVs.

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

`app.py` is organised top-to-bottom in labelled comment-banner sections. The "Main app" section near the end runs at import time as a Streamlit script: password gate (`st.stop()`), then the sidebar (region, token, date, threshold display, logout), then two top-level tabs, **Outfield** and **Goalkeepers**.

Each tab calls `run_group_workflow(squad_group=...)`, which runs the whole select periods → pick athletes → extract → analyse → download flow for that group. Early exits inside it use `return`, never `st.stop()`: `st.stop()` would halt the whole script, so the Goalkeepers tab would never render.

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

This is the domain core and the part most likely to need changes. Thresholds live in two dicts near the top of the file: `DECEL_SETTINGS` (outfield, 4.5/5.5) and `DECEL_SETTINGS_GK` (goalkeepers, 3.5/4.5). The docstrings on `detect_reps` and `find_decel_endpoint` encode the sport-science definition and explain which earlier endpoint rules were rejected and why. Read them before changing behaviour.

The rule, per rep:

- Rep starts where velocity crosses **above** `rep_threshold_mps` (outfield 4.5, GK 3.5).
- Peak = the **last** sample at maximum velocity before dropping back below threshold (matches the manual ADA convention). Rep is discarded if peak < `min_peak_speed_mps` (outfield 5.5, GK 4.5).
- `down_idx` = first sample back below threshold. From there, search forward `stop_search_after_down_s` (1.2s).
- Vlow (endpoint) = the lowest velocity inside the **first** contiguous trough below `stop_zone_mps` (0.5), ending at the rebound back above the stop zone. Taking the global minimum of the window instead would wrongly select a later post-backpedal stop.
- Reps cannot overlap: the next rep must start after the previous rep's endpoint.

Metrics derive from peak→endpoint: total deceleration, plus early/late stages split at 50% of velocity loss. The split time is **linearly interpolated** between the bracketing 10Hz samples (`interpolate_descending_velocity_crossing_details`), and the bracketing points and interpolation proportion are exported so a manual check can reproduce the number.

No smoothing or filtering is applied; negative velocities are clipped to zero to match the original R script this port reproduces.

`build_qc_flags` attaches per-rep warnings (unusual sample frequency, non-standard endpoint method, Vlow not below the stop zone, implausible braking duration, failed interpolation). A clean rep reads `OK`.

### Squad groups (Outfield / Goalkeeper)

Goalkeepers need lower speed gates or the outfield thresholds reject nearly all their decelerations. **Only the two speed gates differ**; the endpoint rules are shared because stopping behaviour does not vary by position.

The groups are **separate workflows, not a split of one extraction**. Each tab picks its own periods and athletes, extracts only those athletes from Catapult, and builds its own workbook and ZIP (filenames carry `outfield` / `gk`). The athlete multiselect is pre-filled using `is_goalkeeper`, which reads the Catapult `position` slug (`GK`) with a `position_name` fallback. That field is confirmed present on `/periods/{id}/athletes`, so **no roster join is needed**. The multiselect lists every athlete in the period so the analyst can correct wrong or missing OpenField positions. Whoever is selected on a tab is stamped with that tab's `squad_group` in `flatten_sensor_payload`, and `analyse_extracted_velocity_data` uses `settings_for_group(squad_group)` to pick thresholds. A goalkeeper added on the Outfield tab is therefore analysed at outfield thresholds. `squad_group_for_athlete` predates the tab split and currently has no callers.

Both threshold sets are **fixed in code and deliberately not exposed in the UI**; the sidebar only displays them. To tune the GK gates (e.g. to 3.0/4.0), edit `DECEL_SETTINGS_GK` and redeploy so the change is versioned and applies to every session. Lowering them makes detection more sensitive. Expect more reps, some of them junk, since a jog-and-stop can clear 3.5 m/s. That shows up in `QC Flags` and the Rep Breakdown sheet.

Every rep records `Rep Threshold Used (m/s)` and `Min Peak Speed Used (m/s)`, so a row in the workbook always states which profile produced it.

### Outcomes sheet semantics

`build_outcomes_sheet` picks each athlete's best rep by **Total Deceleration only**. The early and late values reported are from that same rep — they are not independently maximised. This is intentional; preserve it.

### Auditability

The workbook is designed so a practitioner can verify any number by hand: `Deep Dive Points` exposes every index the algorithm chose (start, peak, drop, endpoint, split, interpolation brackets, estimated sample frequency), and the `Settings` sheet writes out the active thresholds as prose generated from `DECEL_SETTINGS`. If you change the algorithm, update the `Settings` sheet text in `analyse_extracted_velocity_data` to match, or the workbook will misdescribe itself. That sheet lists **both** threshold sets (read from `DECEL_SETTINGS` and `DECEL_SETTINGS_GK`) in every workbook, whichever tab produced it.

`build_rep_visualisation` / `render_rep_visualiser` draw the same points on a Plotly trace for on-screen checking.

### Session state and widget keys

Because both tabs render on every run, all per-tab state and widget keys are namespaced with `state_prefix` (`outfield_` / `gk_`). This includes period/activity selections, the cached squad list (`{prefix}squad_athletes`, refetched only when `{prefix}squad_signature`, the selected period IDs, changes), and the results. A widget without a prefixed key raises a Streamlit duplicate-key error in the second tab; `render_rep_visualiser` takes `key_suffix` for this reason.

Results are stashed under `{prefix}latest_*` keys (`latest_analysis_results`, `latest_raw_df`, `latest_excel_bytes`, `latest_zip_bytes`, `latest_file_stub`, `latest_zip_stub`, `latest_failed_requests`) so `render_latest_outputs(state_prefix=...)` can re-render download buttons and the visualiser across Streamlit reruns without re-hitting the API. Any new output must be persisted there with the prefix, or it will vanish on the next widget interaction.

"Log out of app" clears **all** session state, not just the auth flag.

## Conventions

- Failures are collected, not raised: per-athlete extraction errors accumulate in `failed_requests` and per-group analysis errors in the `Processing Errors` sheet, so one bad athlete never aborts a squad-wide export. Keep this behaviour when adding steps.
- Catapult payload shapes vary; read fields through `safe_get(item, ["id", "athlete_id"])` with fallback key lists rather than direct indexing, and use `extract_list` to unwrap responses that may be a bare list or wrapped in a `data` key.
- Column sets are declared as explicit ordered lists and then filtered with `[col for col in cols if col in df.columns]`, so a missing upstream field degrades instead of raising.
- Never log, cache, or persist the API token. `request_json` translates 401/403/404/422 into human-readable messages without echoing credentials.
