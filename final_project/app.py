from __future__ import annotations

from datetime import datetime, time
from pathlib import Path

import pandas as pd
import streamlit as st

from core import build_dataset_with_parquet_cache
from core import (
    HIST_URL,
    run_pipeline,
    compute_max_hourly_precipitation,
    save_folium_map,
    list_historical_rr_archives,
    select_archives,
    get_nrw_stations,
)

# =========================
# App configuration
# =========================
st.set_page_config(page_title="NRW Hourly Precipitation Analysis", layout="wide")

st.title("Historical Hourly Precipitation Analysis in North Rhine Westphalia (NRW)")

st.write(
    """
    This application analyzes quality-controlled historical hourly precipitation observations from the
    German Weather Service (DWD) Climate Data Center (CDC).

    The analysis is based on the official historical archive (1995–2024) and supports both
    region-wide exploration across North Rhine-Westphalia and detailed single-station dashboards. """)

st.markdown("""
    For a selected time period, the application computes:

    • Maximum hourly precipitation (mm/h)  
    • Total precipitation (mm)  
    • Wet-hour count (R1 > 0) and share (%)  
    • Intensity statistics for wet hours (mean, percentiles)  
    • Annual climate summary and monthly climate profile  
    • Extreme events based on a P95 wet-hour intensity threshold
    """)
st.write(
    """
    Optional filtering by precipitation type (WRTR) can be applied after data loading.
    Results can be exported to CSV.
    """
)

st.info(
    "Select a time period and download parameters in the sidebar, "
    "then click Run analysis to load data and compute initial results."
)

# =========================
# Session state (init)
# =========================
def _init_state():
    defaults = {
        # downloaded dataset cache
        "download_df": None,
        "download_range": None,
        "download_zip_paths": None,
        # analysis outputs
        "analysis_done": False,
        "df_raw": pd.DataFrame(),
        "html_path_max": None,
        "html_path_heat": None,
        "df_export": None,
        "last_params": None,
        "ui_warning": None,
        # analysis filters (post-download)
        "analysis_precip_mode": "any",  # WRTR filter, applied in-memory
    }
    for k, v in defaults.items():
        if k not in st.session_state:
            st.session_state[k] = v


_init_state()

# =========================
# Paths
# =========================
RAW_ZIP_DIR = Path("data/raw/dwd_rr_hist")
RAW_ZIP_DIR.mkdir(parents=True, exist_ok=True)

META_PATH = Path("data/raw/stations_metadata.txt")

OUTPUT_DIR = Path("data/processed")
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

# =========================
# Helpers
# =========================
def format_bytes(n: int) -> str:
    units = ["B", "KB", "MB", "GB", "TB"]
    x = float(n)
    for u in units:
        if x < 1024 or u == units[-1]:
            return f"{x:.1f} {u}"
        x /= 1024
    return f"{n} B"


def load_nrw_station_catalog(meta_path: Path) -> pd.DataFrame:
    stations_meta = pd.read_fwf(meta_path, skiprows=2, header=None, encoding="latin1")

    if stations_meta.shape[1] > 8:
        stations_meta = stations_meta.iloc[:, :8]
    if stations_meta.shape[1] < 8:
        raise ValueError("Stations metadata parsing failed (expected 8 columns).")

    stations_meta.columns = [
        "STATIONS_ID",
        "von_datum",
        "bis_datum",
        "Stationshoehe",
        "geoBreite",
        "geoLaenge",
        "Stationsname",
        "Bundesland",
    ]

    stations_meta["STATIONS_ID"] = (
        stations_meta["STATIONS_ID"].astype(str).str.strip().str.zfill(5)
    )
    stations_meta["lat"] = pd.to_numeric(stations_meta["geoBreite"], errors="coerce")
    stations_meta["lon"] = pd.to_numeric(stations_meta["geoLaenge"], errors="coerce")

    nrw = stations_meta[stations_meta["Bundesland"] == "Nordrhein-Westfalen"].copy()
    nrw = nrw.dropna(subset=["lat", "lon"])
    nrw = nrw[["STATIONS_ID", "Stationsname", "lat", "lon"]].drop_duplicates()
    nrw = nrw.sort_values(["Stationsname", "STATIONS_ID"])
    return nrw


def station_label(row: pd.Series) -> str:
    sid = str(row["STATIONS_ID"]).zfill(5)
    name = str(row["Stationsname"]).strip()
    return f"{sid} — {name}"


def clean_missing_values(df: pd.DataFrame) -> pd.DataFrame:
    if df is None or df.empty:
        return df

    df = df.copy()

    for col in ["EOR", "eor"]:
        if col in df.columns:
            df = df.drop(columns=[col])

    for c in ["R1", "WRTR"]:
        if c in df.columns:
            df[c] = pd.to_numeric(df[c], errors="coerce")
            df.loc[df[c] == -999, c] = pd.NA

    return df


def apply_wrtr_filter(df: pd.DataFrame, mode: str) -> pd.DataFrame:
    if df is None or df.empty or mode == "any":
        return df
    if "WRTR" not in df.columns:
        return df

    df = df.copy()
    df["WRTR"] = pd.to_numeric(df["WRTR"], errors="coerce")

    wrtr_map = {"liquid": 6, "solid": 7, "mixed": 8}
    code = wrtr_map.get(mode)
    if code is None:
        return df

    return df[df["WRTR"] == code].copy()


# =========================
# Single-station dashboard
# =========================
def single_station_panel(df_raw: pd.DataFrame, station_id: str):
    import altair as alt

    st.subheader("Station dashboard (selected period)")

    if df_raw is None or df_raw.empty:
        st.warning("No data available. Run analysis first.")
        return

    needed = {"STATIONS_ID", "MESS_DATUM", "R1"}
    missing = needed - set(df_raw.columns)
    if missing:
        st.error(f"Missing required columns: {missing}")
        return

    df = df_raw.copy()
    df["STATIONS_ID"] = df["STATIONS_ID"].astype(str).str.strip().str.zfill(5)
    sid = str(station_id).strip().zfill(5)
    df = df[df["STATIONS_ID"] == sid].copy()

    df["MESS_DATUM"] = pd.to_datetime(df["MESS_DATUM"], errors="coerce")
    df["R1"] = pd.to_numeric(df["R1"], errors="coerce")
    df = df.dropna(subset=["MESS_DATUM", "R1"]).sort_values("MESS_DATUM")

    if df.empty:
        st.warning("No data for this station in the selected period.")
        return

    r = df["R1"].astype(float)
    total_val = float(r.sum())
    hours_cnt = int(r.count())

    wet_hours = int((r > 0).sum())
    wet_freq = (wet_hours / hours_cnt * 100.0) if hours_cnt else 0.0

    idx = r.idxmax()
    max_val = float(r.loc[idx])
    max_ts = df.loc[idx, "MESS_DATUM"]
    max_ts_str = max_ts.strftime("%Y-%m-%d %H:%M")

    mean_wet = float(r[r > 0].mean()) if wet_hours > 0 else 0.0
    p95_wet = float(r[r > 0].quantile(0.95)) if wet_hours > 0 else 0.0

    c1, c2, c3 = st.columns(3)
    c1.metric("Strongest hourly intensity (mm/h)", f"{max_val:.1f}")
    c2.metric("Date of strongest hour (local time)", max_ts_str)
    c3.metric("Total precipitation (selected period, mm)", f"{total_val:.1f}")

    c4, c5, c6 = st.columns(3)
    c4.metric("Share of wet hours (%)", f"{wet_freq:.1f}")
    c5.metric("Mean intensity during wet hours (mm/h)", f"{mean_wet:.2f}")
    c6.metric("P95 intensity (wet hours, mm/h)", f"{p95_wet:.2f}")

    st.subheader("Annual climate summary")

    wet = df[df["R1"] > 0].copy()
    if wet.empty:
        st.info("No wet hours (R1 > 0) in the selected period.")
        return

    p95_thr = float(wet["R1"].quantile(0.95))

    df_y = df.copy()
    df_y["year"] = df_y["MESS_DATUM"].dt.year

    annual_hours = df_y.groupby("year")["R1"].count().rename("hours_total")
    annual_wet = df_y[df_y["R1"] > 0].groupby("year")["R1"].size().rename("wet_hours_cnt")
    annual_total = df_y.groupby("year")["R1"].sum(min_count=1).rename("annual_total_mm")
    annual_max = df_y.groupby("year")["R1"].max().rename("annual_max_mm_h")
    annual_extreme = df_y[df_y["R1"] > p95_thr].groupby("year")["R1"].size().rename("extreme_hours_cnt")

    annual = (
        pd.concat([annual_hours, annual_wet, annual_total, annual_max, annual_extreme], axis=1)
        .reset_index()
        .sort_values("year")
    )

    annual["wet_hours_cnt"] = annual["wet_hours_cnt"].fillna(0).astype(int)
    annual["extreme_hours_cnt"] = annual["extreme_hours_cnt"].fillna(0).astype(int)
    annual["annual_total_mm"] = pd.to_numeric(annual["annual_total_mm"], errors="coerce").round(1)
    annual["annual_max_mm_h"] = pd.to_numeric(annual["annual_max_mm_h"], errors="coerce").round(2)
    annual["wet_share_pct"] = (
        (annual["wet_hours_cnt"] / annual["hours_total"].replace({0: pd.NA}) * 100.0)
        .round(1)
    )
    annual["extreme_thr_p95_mm_h"] = round(p95_thr, 2)

    display_cols = {
        "year": "Year",
        "annual_max_mm_h": "Annual max (mm/h)",
        "annual_total_mm": "Annual total (mm)",
        "wet_hours_cnt": "Wet hours (count)",
        "wet_share_pct": "Share of wet hours (%)",
        "extreme_thr_p95_mm_h": "Extreme threshold P95 (mm/h)",
        "extreme_hours_cnt": "Extreme hours > P95 (count)",
    }

    st.dataframe(
        annual[list(display_cols.keys())].rename(columns=display_cols),
        use_container_width=True,
        hide_index=True,
    )

    annual_plot = annual.copy()
    annual_plot["year"] = annual_plot["year"].astype(str)
    mean_annual_max = float(annual_plot["annual_max_mm_h"].mean())

    line_main = (
        alt.Chart(annual_plot)
        .mark_line(point=True)
        .encode(
            x=alt.X("year:N", title="Year"),
            y=alt.Y("annual_max_mm_h:Q", title="Annual max (mm/h)"),
            tooltip=[
                alt.Tooltip("year:N", title="Year"),
                alt.Tooltip("annual_max_mm_h:Q", title="Annual max (mm/h)", format=".2f"),
                alt.Tooltip("annual_total_mm:Q", title="Annual total (mm)", format=".1f"),
                alt.Tooltip("wet_share_pct:Q", title="Share of wet hours (%)", format=".1f"),
                alt.Tooltip("wet_hours_cnt:Q", title="Wet hours (count)", format=".0f"),
                alt.Tooltip("hours_total:Q", title="Valid hours (count)", format=".0f"),
            ],
        )
    )

    mean_df = pd.DataFrame({"year": annual_plot["year"], "mean_value": mean_annual_max})
    line_mean = (
        alt.Chart(mean_df)
        .mark_line(color="lightgray", strokeDash=[4, 4])
        .encode(
            x=alt.X("year:N", title="Year"),
            y=alt.Y("mean_value:Q", title=""),
        )
    )

    chart = (line_main + line_mean).properties(title="Annual maximum hourly precipitation (mm/h)")
    st.altair_chart(chart, use_container_width=True)

    st.caption(
        f"Grey dashed line: mean annual maximum hourly precipitation "
        f"= {mean_annual_max:.2f} mm/h over {annual['year'].min()}–{annual['year'].max()}."
    )

    st.download_button(
        "Download annual station summary (CSV)",
        data=annual.to_csv(index=False),
        file_name=f"station_{sid}_annual_summary.csv",
        mime="text/csv",
        use_container_width=True,
    )

    st.subheader("Monthly climate profile")
    st.caption("Monthly statistics computed across all years in the selected period.")

    df_m = df.copy()
    df_m["month"] = df_m["MESS_DATUM"].dt.month

    m_hours = df_m.groupby("month")["R1"].count().rename("valid_hours")
    m_wet = df_m[df_m["R1"] > 0].groupby("month")["R1"].size().rename("wet_hours")
    m_total = df_m.groupby("month")["R1"].sum(min_count=1).rename("total_mm")

    m_mean_all = df_m.groupby("month")["R1"].mean().rename("mean_mm_h_all")
    m_mean_wet = df_m[df_m["R1"] > 0].groupby("month")["R1"].mean().rename("mean_mm_h_wet")
    m_median_wet = df_m[df_m["R1"] > 0].groupby("month")["R1"].median().rename("median_mm_h_wet")
    m_p90_wet = df_m[df_m["R1"] > 0].groupby("month")["R1"].quantile(0.90).rename("p90_mm_h_wet")

    monthly = pd.concat(
        [m_hours, m_wet, m_total, m_mean_all, m_mean_wet, m_median_wet, m_p90_wet],
        axis=1,
    ).reset_index()

    all_months = pd.DataFrame({"month": list(range(1, 13))})
    monthly = all_months.merge(monthly, on="month", how="left")

    monthly["valid_hours"] = pd.to_numeric(monthly["valid_hours"], errors="coerce").fillna(0).astype(int)
    monthly["wet_hours"] = pd.to_numeric(monthly["wet_hours"], errors="coerce").fillna(0).astype(int)
    monthly["wet_share_pct"] = (
        (monthly["wet_hours"] / monthly["valid_hours"].replace({0: pd.NA}) * 100.0)
        .round(1)
    )

    for col, nd in [
        ("total_mm", 1),
        ("mean_mm_h_all", 3),
        ("mean_mm_h_wet", 2),
        ("median_mm_h_wet", 2),
        ("p90_mm_h_wet", 2),
    ]:
        monthly[col] = pd.to_numeric(monthly[col], errors="coerce").round(nd)

    month_names = {
        1: "Jan", 2: "Feb", 3: "Mar", 4: "Apr", 5: "May", 6: "Jun",
        7: "Jul", 8: "Aug", 9: "Sep", 10: "Oct", 11: "Nov", 12: "Dec"
    }
    monthly["month_name"] = monthly["month"].map(month_names)

    display_cols_m = {
        "month_name": "Month",
        "total_mm": "Total (mm)",
        "wet_share_pct": "Share of wet hours (%)",
        "mean_mm_h_all": "Mean (mm/h, all hours)",
        "mean_mm_h_wet": "Mean (mm/h, wet hours)",
        "median_mm_h_wet": "Median (mm/h, wet hours)",
        "p90_mm_h_wet": "P90 (mm/h, wet hours)",
        "wet_hours": "Wet hours (count)",
    }

    st.dataframe(
        monthly[list(display_cols_m.keys())].rename(columns=display_cols_m),
        use_container_width=True,
        hide_index=True,
    )

    chart_month = (
        alt.Chart(monthly)
        .mark_bar()
        .encode(
            x=alt.X("month_name:N", title="Month", sort=list(month_names.values())),
            y=alt.Y("total_mm:Q", title="Total precipitation (mm)"),
            tooltip=[
                alt.Tooltip("month_name:N", title="Month"),
                alt.Tooltip("total_mm:Q", title="Total (mm)", format=".1f"),
                alt.Tooltip("wet_share_pct:Q", title="Share of wet hours (%)", format=".1f"),
                alt.Tooltip("p90_mm_h_wet:Q", title="P90 (mm/h, wet hours)", format=".2f"),
            ],
        )
        .properties(title="Monthly totals over the selected period")
    )
    st.altair_chart(chart_month, use_container_width=True)

    st.download_button(
        "Download monthly climate profile (CSV)",
        data=monthly.to_csv(index=False),
        file_name=f"station_{sid}_monthly_climate_profile.csv",
        mime="text/csv",
        use_container_width=True,
    )

    st.subheader("Extreme events")

    wet_all = df[df["R1"] > 0].copy()
    if wet_all.empty:
        st.info("No wet hours in the selected period.")
        return

    p95_event_thr = float(wet_all["R1"].quantile(0.95))
    st.caption(
        f"Extreme events are defined as one or more consecutive hours with precipitation intensity "
        f"above the 95th percentile of wet-hour intensity (P95 = {p95_event_thr:.2f} mm/h)."
    )

    ext = df.loc[df["R1"] >= p95_event_thr, ["MESS_DATUM", "R1"]].copy()
    ext = ext.sort_values("MESS_DATUM")

    if ext.empty:
        st.info("No extreme hours (above threshold) in the selected period.")
        return

    gap_h = ext["MESS_DATUM"].diff().dt.total_seconds() / 3600.0
    ext["event_id"] = ((gap_h.isna()) | (gap_h > 1.5)).cumsum()

    peak_idx = ext.groupby("event_id")["R1"].idxmax()
    peak_time = ext.loc[peak_idx, ["event_id", "MESS_DATUM"]].rename(columns={"MESS_DATUM": "peak_time"})

    events = (
        ext.groupby("event_id")
        .agg(
            start=("MESS_DATUM", "min"),
            end=("MESS_DATUM", "max"),
            duration_h=("R1", "size"),
            peak_mm_h=("R1", "max"),
            total_mm=("R1", "sum"),
        )
        .reset_index()
        .merge(peak_time, on="event_id", how="left")
        .drop(columns=["event_id"])
    )

    events["peak_mm_h"] = pd.to_numeric(events["peak_mm_h"], errors="coerce").round(2)
    events["total_mm"] = pd.to_numeric(events["total_mm"], errors="coerce").round(1)

    events = events.sort_values(["peak_mm_h", "total_mm"], ascending=False).head(10).reset_index(drop=True)
    events.insert(0, "rank", events.index + 1)

    show = events.copy()
    show["event_peak_time"] = pd.to_datetime(show["peak_time"]).dt.strftime("%Y-%m-%d %H:%M")

    show = show.rename(columns={
        "rank": "Rank",
        "event_peak_time": "Event peak time (local)",
        "duration_h": "Duration (h)",
        "peak_mm_h": "Peak intensity (mm/h)",
        "total_mm": "Total precipitation during event (mm)",
    })

    show = show[
        [
            "Rank",
            "Event peak time (local)",
            "Duration (h)",
            "Peak intensity (mm/h)",
            "Total precipitation during event (mm)",
        ]
    ]

    st.dataframe(show, use_container_width=True, hide_index=True)
    st.caption("All timestamps are given in local station time (CET/CEST).")

    st.download_button(
        "Download extreme events (CSV)",
        data=events.to_csv(index=False),
        file_name=f"station_{sid}_extreme_events.csv",
        mime="text/csv",
        use_container_width=True,
    )


# =========================
# Region-wide helpers
# =========================
def compute_regional_summary(df_station: pd.DataFrame) -> dict:
    """
    df_station: one row per station with aggregated station metrics.
    Returns a dict with regional summary numbers + top stations.
    """

    def pick_first_existing(candidates: list[str]) -> str | None:
        for c in candidates:
            if c in df_station.columns:
                return c
        return None

    def fuzzy_find(predicate) -> str | None:
        for c in df_station.columns:
            if predicate(c.lower()):
                return c
        return None

    col_max = pick_first_existing(["max_hourly_mm", "max_hourly_precip_mm"]) or fuzzy_find(
        lambda s: ("max" in s and ("hour" in s or "1-hour" in s))
    )
    col_wet_cnt = pick_first_existing(["wet_hours_cnt"]) or fuzzy_find(
        lambda s: ("wet" in s and ("cnt" in s or "count" in s or "hours" in s))
    )
    col_wet_freq = pick_first_existing(["wet_share_pct"]) or fuzzy_find(
        lambda s: ("wet" in s and ("freq" in s or "share" in s or "percent" in s or "pct" in s))
    )
    col_total = pick_first_existing(["total_mm"]) or fuzzy_find(
        lambda s: ("total" in s and ("mm" in s or "precip" in s))
    )

    col_name = pick_first_existing(["station_name", "Stationsname"]) or fuzzy_find(lambda s: "name" in s)
    col_id = pick_first_existing(["station_id", "STATIONS_ID"]) or fuzzy_find(lambda s: ("station" in s and "id" in s))

    def station_label_inner(row) -> str:
        parts = []
        if col_id and pd.notna(row.get(col_id)):
            parts.append(str(row.get(col_id)))
        if col_name and pd.notna(row.get(col_name)):
            parts.append(str(row.get(col_name)))
        return " — ".join(parts) if parts else "(unknown station)"

    summary = {
        "n_stations": int(len(df_station)),
        "col_max": col_max,
        "col_wet_cnt": col_wet_cnt,
        "col_wet_freq": col_wet_freq,
        "col_total": col_total,
    }

    if col_max:
        s = pd.to_numeric(df_station[col_max], errors="coerce").dropna()
        if len(s) > 0:
            idx_max = s.idxmax()
            idx_min = s.idxmin()

            summary.update({
                "max_mean": float(s.mean()),
                "max_median": float(s.median()),
                "max_p90": float(s.quantile(0.90)),
                "max_p95": float(s.quantile(0.95)),
                "max_global": float(s.loc[idx_max]),
                "max_station": station_label_inner(df_station.loc[idx_max]),
                "min_global": float(s.loc[idx_min]),
                "min_station": station_label_inner(df_station.loc[idx_min]),
            })

    if col_wet_freq:
        f = pd.to_numeric(df_station[col_wet_freq], errors="coerce").dropna()
        if len(f) > 0:
            summary.update({
                "wet_freq_mean": float(f.mean()),
                "wet_freq_median": float(f.median()),
            })

    if col_wet_cnt:
        w = pd.to_numeric(df_station[col_wet_cnt], errors="coerce").dropna()
        if len(w) > 0:
            summary.update({
                "wet_cnt_sum": float(w.sum()),
                "wet_cnt_mean": float(w.mean()),
            })

    if col_total:
        t = pd.to_numeric(df_station[col_total], errors="coerce").dropna()
        if len(t) > 0:
            summary.update({
                "total_precip_sum": float(t.sum()),
                "total_precip_mean": float(t.mean()),
            })

    return summary


def build_wet_hours_heatmap(df_heat: pd.DataFrame):
    import folium
    from folium.plugins import HeatMap
    from branca.colormap import LinearColormap

    nrw_center = [51.4, 7.2]
    m = folium.Map(location=nrw_center, zoom_start=7, tiles="CartoDB positron")

    df = df_heat.copy()
    df["lat"] = pd.to_numeric(df["lat"], errors="coerce")
    df["lon"] = pd.to_numeric(df["lon"], errors="coerce")
    df["wet_share_pct"] = pd.to_numeric(df.get("wet_share_pct"), errors="coerce")

    df = df.dropna(subset=["lat", "lon", "wet_share_pct"])
    df = df[df["wet_share_pct"] > 0].copy()

    if df.empty:
        return m

    vmin = 0.0
    vmax = 25.0

    df["wet_share_clip"] = df["wet_share_pct"].clip(lower=vmin, upper=vmax)

    gradient = {
        0.0: "#2c7bb6",
        0.4: "#abd9e9",
        0.6: "#ffffbf",
        0.8: "#fdae61",
        1.0: "#d7191c",
    }

    HeatMap(
        df[["lat", "lon", "wet_share_clip"]].values.tolist(),
        radius=25,
        blur=22,
        min_opacity=0.35,
        max_zoom=9,
        gradient=gradient,
    ).add_to(m)

    colormap = LinearColormap(
        colors=["#2c7bb6", "#abd9e9", "#ffffbf", "#fdae61", "#d7191c"],
        vmin=vmin,
        vmax=vmax,
    )
    colormap.caption = "Share of wet hours (%) (0–25% scale)"
    colormap.add_to(m)

    return m


def build_max_hourly_map(df_map: pd.DataFrame):
    import folium
    from branca.colormap import LinearColormap

    df = df_map.copy()
    val_col = "max_hourly_precip_mm" if "max_hourly_precip_mm" in df.columns else "max_hourly_mm"

    df["lat"] = pd.to_numeric(df["lat"], errors="coerce")
    df["lon"] = pd.to_numeric(df["lon"], errors="coerce")
    df[val_col] = pd.to_numeric(df[val_col], errors="coerce")
    df = df.dropna(subset=["lat", "lon", val_col])

    nrw_center = [51.4, 7.2]
    m = folium.Map(location=nrw_center, zoom_start=7, tiles="CartoDB positron")

    if df.empty:
        return m

    vmin = float(df[val_col].min())
    vmax = float(df[val_col].max())
    if vmax <= vmin:
        vmax = vmin + 1e-6

    colormap = LinearColormap(
        colors=["#2c7bb6", "#abd9e9", "#ffffbf", "#fdae61", "#d7191c"],
        vmin=vmin,
        vmax=vmax,
    )
    colormap.caption = "Max 1-hour precipitation (mm)"
    colormap.add_to(m)

    def radius(x: float) -> float:
        if vmax == vmin:
            return 8.0
        r = 4.0 + (x - vmin) / (vmax - vmin) * 10.0
        return float(max(4.0, min(14.0, r)))

    for _, row in df.iterrows():
        x = float(row[val_col])

        sid = str(row.get("STATIONS_ID", "")).zfill(5)
        name = str(row.get("Stationsname", "")).strip()

        popup_html = f"""
        <b>{name}</b> ({sid})<br>
        Max 1-hour precipitation: <b>{x:.1f} mm</b>
        """

        folium.CircleMarker(
            location=[float(row["lat"]), float(row["lon"])],
            radius=radius(x),
            color=colormap(x),
            fill=True,
            fill_color=colormap(x),
            fill_opacity=0.85,
            weight=1,
            popup=folium.Popup(popup_html, max_width=300),
            tooltip=f"{name}: {x:.1f} mm",
        ).add_to(m)

    return m


def compute_station_stats(df_raw: pd.DataFrame) -> pd.DataFrame:
    df = df_raw.copy()
    df["STATIONS_ID"] = df["STATIONS_ID"].astype(str).str.strip().str.zfill(5)
    df["R1"] = pd.to_numeric(df.get("R1"), errors="coerce")

    df_hours = df.groupby("STATIONS_ID")["R1"].count().reset_index(name="hours_total")
    df_wet = (
        df[df["R1"] > 0]
        .groupby("STATIONS_ID")["R1"]
        .size()
        .reset_index(name="wet_hours_cnt")
    )
    df_total = df.groupby("STATIONS_ID")["R1"].sum(min_count=1).reset_index(name="total_mm")

    out = (
        df_hours.merge(df_wet, on="STATIONS_ID", how="left")
        .merge(df_total, on="STATIONS_ID", how="left")
    )
    out["wet_hours_cnt"] = pd.to_numeric(out["wet_hours_cnt"], errors="coerce").fillna(0).astype(int)
    out["total_mm"] = pd.to_numeric(out["total_mm"], errors="coerce").round(1)

    out["wet_share_pct"] = (
        (out["wet_hours_cnt"] / out["hours_total"].replace({0: pd.NA}) * 100.0)
        .round(1)
    )
    out["wet_share_pct"] = pd.to_numeric(out["wet_share_pct"], errors="coerce")

    return out


def compute_top_extreme_hours(df_raw: pd.DataFrame, meta: pd.DataFrame, top_n: int = 10) -> pd.DataFrame:
    """
    Returns top-N extreme hourly precipitation observations across all stations
    for the selected period (based on R1).
    df_raw is already restricted to the selected period (and WRTR-filtered, if chosen).
    """
    if df_raw is None or df_raw.empty:
        return pd.DataFrame()

    df = df_raw.copy()
    df["STATIONS_ID"] = df["STATIONS_ID"].astype(str).str.strip().str.zfill(5)
    df["MESS_DATUM"] = pd.to_datetime(df["MESS_DATUM"], errors="coerce")
    df["R1"] = pd.to_numeric(df.get("R1"), errors="coerce")

    df = df.dropna(subset=["MESS_DATUM", "R1", "STATIONS_ID"])
    df = df[df["R1"] > 0].copy()

    if df.empty:
        return pd.DataFrame()

    top = df.sort_values("R1", ascending=False).head(top_n).copy()

    meta2 = meta[["STATIONS_ID", "Stationsname", "lat", "lon"]].drop_duplicates().copy()
    meta2["STATIONS_ID"] = meta2["STATIONS_ID"].astype(str).str.strip().str.zfill(5)

    top = top.merge(meta2, on="STATIONS_ID", how="left")

    top = top.rename(columns={
        "STATIONS_ID": "station_id",
        "Stationsname": "station_name",
        "R1": "precip_mm_1h",
        "MESS_DATUM": "timestamp_local",
    })

    top["precip_mm_1h"] = pd.to_numeric(top["precip_mm_1h"], errors="coerce").round(1)
    top["lat"] = pd.to_numeric(top["lat"], errors="coerce").round(5)
    top["lon"] = pd.to_numeric(top["lon"], errors="coerce").round(5)

    top = top[["timestamp_local", "station_id", "station_name", "precip_mm_1h", "lat", "lon"]]
    top = top.reset_index(drop=True)
    top.insert(0, "rank", top.index + 1)

    return top


def run_analysis_from_loaded(
    df_big: pd.DataFrame,
    analysis_start: datetime,
    analysis_end: datetime,
    scope: str,
    station_id: str | None,
    precip_mode: str,
):
    df = df_big.copy()
    df["MESS_DATUM"] = pd.to_datetime(df["MESS_DATUM"], errors="coerce")
    df = df.dropna(subset=["MESS_DATUM"])

    mask = (df["MESS_DATUM"] >= pd.Timestamp(analysis_start)) & (df["MESS_DATUM"] <= pd.Timestamp(analysis_end))
    df_raw = df.loc[mask].copy()
    df_raw = apply_wrtr_filter(df_raw, precip_mode)

    if df_raw.empty:
        return None

    df_max = compute_max_hourly_precipitation(df_raw)
    if df_max is None or df_max.empty:
        return None
    df_max["STATIONS_ID"] = df_max["STATIONS_ID"].astype(str).str.strip().str.zfill(5)

    html_path_max = None
    html_path_heat = None
    df_export = None

    if scope == "All available NRW stations":
        meta = load_nrw_station_catalog(META_PATH)
        meta = meta[["STATIONS_ID", "Stationsname", "lat", "lon"]].drop_duplicates().copy()
        meta["STATIONS_ID"] = meta["STATIONS_ID"].astype(str).str.strip().str.zfill(5)

        coords = meta[["STATIONS_ID", "lat", "lon"]].drop_duplicates()

        df_map_max = (
            df_max.merge(
                meta[["STATIONS_ID", "Stationsname", "lat", "lon"]],
                on="STATIONS_ID",
                how="left",
            )
            .dropna(subset=["lat", "lon"])
            .copy()
        )

        m_max = build_max_hourly_map(df_map_max)
        out_html_max = OUTPUT_DIR / f"map_max_{analysis_start:%Y%m%d}_{analysis_end:%Y%m%d}_{precip_mode}.html"
        html_path_max = str(save_folium_map(m_max, out_html_max))

        df_stats = compute_station_stats(df_raw)

        df_heat = coords.merge(df_stats[["STATIONS_ID", "wet_share_pct"]], on="STATIONS_ID", how="left")
        m_heat = build_wet_hours_heatmap(df_heat)
        out_html_heat = OUTPUT_DIR / f"heatmap_wet_hours_{analysis_start:%Y%m%d}_{analysis_end:%Y%m%d}_{precip_mode}.html"
        html_path_heat = str(save_folium_map(m_heat, out_html_heat))

        df_export = (
            meta.merge(df_max[["STATIONS_ID", "max_hourly_precip_mm"]], on="STATIONS_ID", how="left")
            .merge(df_stats[["STATIONS_ID", "wet_hours_cnt", "wet_share_pct", "total_mm"]], on="STATIONS_ID", how="left")
        )

        df_export = df_export.rename(
            columns={
                "STATIONS_ID": "station_id",
                "Stationsname": "station_name",
                "max_hourly_precip_mm": "max_hourly_mm",
            }
        )

        df_export["wet_hours_cnt"] = pd.to_numeric(df_export["wet_hours_cnt"], errors="coerce").fillna(0).astype(int)
        df_export["wet_share_pct"] = pd.to_numeric(df_export["wet_share_pct"], errors="coerce").round(1)
        df_export["total_mm"] = pd.to_numeric(df_export["total_mm"], errors="coerce").round(1)
        df_export["max_hourly_mm"] = pd.to_numeric(df_export["max_hourly_mm"], errors="coerce").round(2)
        df_export["lat"] = pd.to_numeric(df_export["lat"], errors="coerce").round(5)
        df_export["lon"] = pd.to_numeric(df_export["lon"], errors="coerce").round(5)

        df_export = df_export[~(df_export["max_hourly_mm"].isna() & (df_export["wet_hours_cnt"] == 0))].copy()
        df_export = df_export.sort_values("max_hourly_mm", ascending=False, na_position="last").reset_index(drop=True)
        df_export.insert(0, "rank", df_export.index + 1)

    return {
        "df_raw": df_raw,
        "html_path_max": html_path_max,
        "html_path_heat": html_path_heat,
        "df_export": df_export,
    }


# =========================
# Cached wrappers
# =========================
@st.cache_data(show_spinner=False)
def cached_list_archives(hist_url: str):
    return list_historical_rr_archives(hist_url)


@st.cache_data(show_spinner=False)
def cached_run_pipeline(start, end, hist_url, stations_meta_path, download_dir, station_id):
    return run_pipeline(
        start=start,
        end=end,
        hist_url=hist_url,
        stations_meta_path=stations_meta_path,
        download_dir=download_dir,
        max_days=None,
        precip_mode="any",
        station_id=station_id,
        make_map=False,
        output_dir="data/processed",
    )


@st.cache_data(show_spinner=False)
def cached_build_dataset(zip_paths_tuple, start, end):
    zip_paths = list(zip_paths_tuple)
    return build_dataset_with_parquet_cache(
    zip_paths=zip_paths,
    start=start,
    end=end,
    station_id=station_id if scope == "Single station" else None,
    precip_mode=st.session_state.get("analysis_precip_mode", "any"),
    processed_dir="data/processed",
)


# =========================
# Sidebar UI (download parameters)
# =========================
st.sidebar.header("Query parameters")

scope = st.sidebar.radio(
    "Mode",
    options=["All available NRW stations", "Single station"],
    index=0,
)

archives = cached_list_archives(HIST_URL)
global_min = min(a["begin"] for a in archives).date()
global_max = max(a["end"] for a in archives).date()

if scope == "All available NRW stations":
    st.sidebar.caption(
        f"Archive coverage period: from {global_min:%Y-%m-%d} to {global_max:%Y-%m-%d}"
    )

_, nrw_ids = get_nrw_stations(META_PATH)

station_id = None
station_min = global_min
station_max = global_max

if scope == "Single station":
    nrw_catalog = load_nrw_station_catalog(META_PATH)

    stations_with_archives = {str(a["station_id"]).zfill(5) for a in archives}
    nrw_catalog = nrw_catalog[nrw_catalog["STATIONS_ID"].isin(stations_with_archives)].copy()

    options = nrw_catalog.apply(station_label, axis=1).tolist()
    if not options:
        st.sidebar.error("No NRW stations with available historical ZIP archives found.")
        st.stop()

    chosen = st.sidebar.selectbox("Station", options=options, index=0)
    station_id = chosen.split("—", 1)[0].strip()

    station_archives = [a for a in archives if str(a["station_id"]).zfill(5) == station_id]
    if station_archives:
        station_min = min(a["begin"] for a in station_archives).date()
        station_max = max(a["end"] for a in station_archives).date()

    st.sidebar.caption(f"Available for this station: {station_min:%Y-%m-%d} — {station_max:%Y-%m-%d}")

start_date = st.sidebar.date_input(
    "Download start date",
    value=station_min,
    min_value=station_min,
    max_value=station_max,
)

end_date = st.sidebar.date_input(
    "Download end date",
    value=station_max,
    min_value=station_min,
    max_value=station_max,
)

if start_date > end_date:
    st.sidebar.error("Start date must be before end date.")
    st.stop()

start_dt = datetime.combine(start_date, datetime.min.time())
end_dt = datetime.combine(end_date, time(23, 59, 59))

selected = select_archives(
    archives=archives,
    start=start_dt,
    end=end_dt,
    nrw_ids=nrw_ids,
    station_id=station_id,
)

total_bytes = sum(a["size_bytes"] or 0 for a in archives if a["filename"] in selected)
st.sidebar.write(f"ZIP files selected: **{len(selected)}**")
if total_bytes:
    st.sidebar.write(f"Total size: **{format_bytes(total_bytes)}**")

if scope == "All available NRW stations":
    stations_with_data = len({a["station_id"] for a in archives if a["filename"] in selected})
    st.sidebar.markdown(f"**Data available for {stations_with_data} stations**")

run_button = st.sidebar.button("Run analysis", use_container_width=True)

# =========================
# Run analysis (download + initial compute)
# =========================
if run_button:
    st.session_state.analysis_done = False
    st.session_state.df_raw = pd.DataFrame()
    st.session_state.html_path_max = None
    st.session_state.html_path_heat = None
    st.session_state.df_export = None
    st.session_state.last_params = None
    st.session_state.ui_warning = None

    download_start = datetime.combine(start_date, datetime.min.time())
    download_end = datetime.combine(end_date, time(23, 59, 59))

    with st.spinner("Selecting ZIPs and downloading missing files…"):
        result = cached_run_pipeline(
            start=download_start,
            end=download_end,
            hist_url=HIST_URL,
            stations_meta_path=str(META_PATH),
            download_dir=str(RAW_ZIP_DIR),
            station_id=station_id if scope == "Single station" else None,
        )

    if result.get("message"):
        st.warning(result["message"])
        st.stop()

    zip_paths = result.get("zip_paths", [])
    if not zip_paths:
        st.warning("No ZIPs selected for this period.")
        st.stop()

    with st.spinner("Building dataset (Parquet cache)…"):
        zip_paths_tuple = tuple(map(str, zip_paths))
        df_big = cached_build_dataset(zip_paths_tuple, download_start, download_end)

    df_big = clean_missing_values(df_big)
    if df_big is None or df_big.empty:
        st.warning("No data found for this period after cleaning.")
        st.stop()

    st.session_state.download_df = df_big
    st.session_state.download_range = (download_start, download_end)
    st.session_state.download_zip_paths = zip_paths_tuple

    st.success(
        f"Loaded data: {download_start:%Y-%m-%d} — {download_end:%Y-%m-%d} "
        f"({len(zip_paths)} ZIPs, {len(df_big):,} rows)"
    )

    analysis_precip_mode = st.session_state.get("analysis_precip_mode", "any")

    with st.spinner("Computing statistics and maps…"):
        out = run_analysis_from_loaded(
            df_big=df_big,
            analysis_start=download_start,
            analysis_end=download_end,
            scope=scope,
            station_id=station_id,
            precip_mode=analysis_precip_mode,
        )

    if out is None:
        st.warning("No data found after applying filters.")
        st.stop()

    st.session_state.df_raw = out["df_raw"]
    st.session_state.html_path_max = out["html_path_max"]
    st.session_state.html_path_heat = out["html_path_heat"]
    st.session_state.df_export = out.get("df_export")
    st.session_state.analysis_done = True
    st.session_state.last_params = {
        "analysis_start": download_start,
        "analysis_end": download_end,
        "scope": scope,
        "station_id": station_id,
        "precip_mode": analysis_precip_mode,
        "zip_cnt": len(zip_paths_tuple),
    }

# =========================
# Refine analysis (post-download filters)
# =========================
if st.session_state.download_df is not None and st.session_state.download_range is not None:
    df_big = st.session_state.download_df
    loaded_start, loaded_end = st.session_state.download_range

    df_big_tmp = df_big.copy()
    df_big_tmp["MESS_DATUM"] = pd.to_datetime(df_big_tmp["MESS_DATUM"], errors="coerce")
    df_big_tmp = df_big_tmp.dropna(subset=["MESS_DATUM"])
    min_loaded_date = df_big_tmp["MESS_DATUM"].min().date()
    max_loaded_date = df_big_tmp["MESS_DATUM"].max().date()

    with st.expander("Refine analysis (within loaded dataset)", expanded=False):
        st.caption(f"Loaded period: {loaded_start:%Y-%m-%d} — {loaded_end:%Y-%m-%d}")
        st.caption(
            "Restrict the analysis to a sub-period of the loaded dataset. "
            "WRTR filtering is applied dynamically without re-downloading data."
        )

        with st.form("refine_form", clear_on_submit=False):
            c1, c2 = st.columns(2)

            with c1:
                analysis_start_date = st.date_input(
                    "Start",
                    value=min_loaded_date,
                    min_value=min_loaded_date,
                    max_value=max_loaded_date,
                    key="analysis_start_date",
                )
            with c2:
                analysis_end_date = st.date_input(
                    "End",
                    value=max_loaded_date,
                    min_value=min_loaded_date,
                    max_value=max_loaded_date,
                    key="analysis_end_date",
                )

            current_mode = st.session_state.get("analysis_precip_mode", "any")
            modes = ["any", "liquid", "solid", "mixed"]
            idx = modes.index(current_mode) if current_mode in modes else 0

            analysis_precip_mode = st.selectbox(
                "Precipitation type (WRTR filter)",
                options=modes,
                index=idx,
                key="analysis_precip_mode",
            )

            update_button = st.form_submit_button("Update")

        if update_button:
            if analysis_start_date > analysis_end_date:
                st.error("Start date must be before end date.")
                st.stop()

            analysis_start = datetime.combine(analysis_start_date, datetime.min.time())
            analysis_end = datetime.combine(analysis_end_date, time(23, 59, 59))

            with st.spinner("Updating statistics and maps…"):
                out = run_analysis_from_loaded(
                    df_big=df_big,
                    analysis_start=analysis_start,
                    analysis_end=analysis_end,
                    scope=scope,
                    station_id=station_id,
                    precip_mode=analysis_precip_mode,
                )

            if out is None:
                st.session_state.analysis_done = False
                st.session_state.last_params = None
                st.session_state.ui_warning = "No data for this analysis configuration after filtering."
            else:
                st.session_state.ui_warning = None
                st.session_state.df_raw = out["df_raw"]
                st.session_state.html_path_max = out["html_path_max"]
                st.session_state.html_path_heat = out["html_path_heat"]
                st.session_state.df_export = out.get("df_export")
                st.session_state.analysis_done = True
                st.session_state.last_params = {
                    "analysis_start": analysis_start,
                    "analysis_end": analysis_end,
                    "scope": scope,
                    "station_id": station_id,
                    "precip_mode": analysis_precip_mode,
                    "zip_cnt": len(st.session_state.download_zip_paths or []),
                }


# =========================
# Render results
# =========================
results_area = st.container()

if not st.session_state.analysis_done or st.session_state.last_params is None:
    msg = st.session_state.get("ui_warning")
    if msg:
        results_area.warning(msg)
    st.stop()

p = st.session_state.last_params
html_path_max = st.session_state.html_path_max
html_path_heat = st.session_state.html_path_heat
df_export = st.session_state.df_export
df_raw = st.session_state.df_raw

st.caption(
    f"Period: {p['analysis_start']:%Y-%m-%d} — {p['analysis_end']:%Y-%m-%d} | "
    f"Mode: {p['scope']} | "
    f"WRTR: {p['precip_mode']} | "
    f"ZIPs used: {p.get('zip_cnt', 0)}"
)

if p["scope"] == "All available NRW stations":
    display_cols = {
        "rank": "Rank",
        "station_id": "Station ID",
        "station_name": "Station name",
        "max_hourly_mm": "Max 1-hour precipitation (mm)",
        "total_mm": "Total precipitation (mm)",
        "wet_share_pct": "Share of wet hours (%)",
        "wet_hours_cnt": "Wet hours (h)",
    }

    if df_export is not None and not df_export.empty:
        st.subheader("Regional summary")
        st.caption(
            f"Summary statistics across all available NRW stations for the selected period "
            f"{p['analysis_start']:%Y-%m-%d} — {p['analysis_end']:%Y-%m-%d}."
        )

        summary = compute_regional_summary(df_export)

        c1, c2, c3, c4 = st.columns(4)
        c1.metric("Stations", f"{summary.get('n_stations', 0)}")

        if "max_mean" in summary:
            c2.metric("Mean station max (mm)", f"{summary['max_mean']:.1f}")
            c3.metric("Median station max (mm)", f"{summary['max_median']:.1f}")
            c4.metric("P95 of station max (mm)", f"{summary['max_p95']:.1f}")
        else:
            c2.metric("Mean station max (mm)", "—")
            c3.metric("Median station max (mm)", "—")
            c4.metric("P95 of station max (mm)", "—")

        if "max_global" in summary:
            st.caption(
                f"Highest station max: **{summary['max_global']:.1f} mm** at **{summary['max_station']}** · "
                f"Lowest station max: **{summary['min_global']:.1f} mm** at **{summary['min_station']}**"
            )

        st.divider()

        st.subheader("Station statistics")

        df_show = df_export[list(display_cols.keys())].rename(columns=display_cols)
        st.dataframe(df_show, use_container_width=True, hide_index=True)

        st.caption(
            "Data source: DWD Climate Data Center (CDC), historical hourly precipitation archive (RR). "
            "Station availability and record continuity may vary over time. "
            "All statistics are computed from the available observations within the selected period "
            "after applying the chosen WRTR filter."
        )

        st.download_button(
            "Download station statistics (CSV)",
            data=df_show.to_csv(index=False),
            file_name=f"nrw_station_statistics_{p['analysis_start']:%Y%m%d}_{p['analysis_end']:%Y%m%d}.csv",
            mime="text/csv",
            use_container_width=True,
        )

    st.subheader("Map: Maximum hourly precipitation")
    st.caption(
        "Circle size and color represent the station’s maximum 1-hour precipitation "
        "within the selected period."
    )

    if html_path_max and Path(html_path_max).exists():
        with open(html_path_max, "r", encoding="utf-8") as f:
            st.components.v1.html(f.read(), height=650)
    else:
        st.warning("Max map HTML file not found.")

    st.subheader("Heatmap: Share of wet hours (%)")
    st.caption(
        "Percentage of hours with precipitation (R1 > 0) relative to all valid hourly observations "
        "within the selected period."
    )

    if html_path_heat and Path(html_path_heat).exists():
        with open(html_path_heat, "r", encoding="utf-8") as f:
            st.components.v1.html(f.read(), height=650)
    else:
        st.warning("Heatmap HTML file not found.")

    st.subheader("Top extreme hourly events (NRW-wide)")
    st.caption(
        "Top hourly precipitation observations (R1) across all available NRW stations "
        "within the selected period."
    )

    meta = load_nrw_station_catalog(META_PATH)

    top_ext = compute_top_extreme_hours(
        df_raw=df_raw,
        meta=meta,
        top_n=10,
    )

    if top_ext is None or top_ext.empty:
        st.info("No wet hours (R1 > 0) found for the selected period.")
    else:
        show = top_ext.copy()
        show["timestamp_local"] = pd.to_datetime(show["timestamp_local"]).dt.strftime("%Y-%m-%d %H:%M")

        display_cols_ext = {
            "rank": "Rank",
            "timestamp_local": "Timestamp (local)",
            "precip_mm_1h": "Hourly precipitation (mm)",
            "station_id": "Station ID",
            "station_name": "Station",
        }

        st.dataframe(
            show[list(display_cols_ext.keys())].rename(columns=display_cols_ext),
            use_container_width=True,
            hide_index=True,
        )

        st.download_button(
            "Download top extreme events (CSV)",
            data=top_ext.to_csv(index=False),
            file_name=(
                f"nrw_top_extreme_hours_{p['analysis_start']:%Y%m%d}_"
                f"{p['analysis_end']:%Y%m%d}_wrtr_{p['precip_mode']}.csv"
            ),
            mime="text/csv",
            use_container_width=True,
        )

else:
    single_station_panel(df_raw, station_id=p["station_id"])
