import os
import re
import zipfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional, Union

import pandas as pd
import requests


# =============================================================================
# Constants
# =============================================================================

HIST_URL = (
    "https://opendata.dwd.de/climate_environment/CDC/observations_germany/"
    "climate/hourly/precipitation/historical/"
)

# stundenwerte_RR_<station>_<YYYYMMDD>_<YYYYMMDD>_hist.zip
ARCHIVE_RE = re.compile(r"stundenwerte_RR_(\d{5})_(\d{8})_(\d{8})_hist\.zip", re.IGNORECASE)


# =============================================================================
# Helpers
# =============================================================================

def _normalize_station_id(station_id: Optional[str]) -> Optional[str]:
    if station_id is None:
        return None
    return str(station_id).strip().zfill(5)


def _parse_apache_size_to_bytes(size_token: str) -> Optional[int]:
    """
    Best-effort parsing for Apache autoindex size tokens (e.g., 123K, 3.4M).
    Returns None if parsing fails.
    """
    if not size_token:
        return None

    s = str(size_token).strip()
    m = re.match(r"^(\d+(?:\.\d+)?)\s*([KMGTP]?)(?:B)?$", s, re.IGNORECASE)
    if not m:
        m2 = re.match(r"^(\d+)$", s)
        if m2:
            try:
                return int(m2.group(1))
            except Exception:
                return None
        return None

    value = float(m.group(1))
    unit = (m.group(2) or "").upper()

    factor = {
        "": 1,
        "K": 1024,
        "M": 1024**2,
        "G": 1024**3,
        "T": 1024**4,
        "P": 1024**5,
    }.get(unit)

    if factor is None:
        return None

    try:
        return int(value * factor)
    except Exception:
        return None


def _ensure_dir(path: Union[str, Path]) -> Path:
    p = Path(path)
    p.mkdir(parents=True, exist_ok=True)
    return p


# =============================================================================
# Domain model
# =============================================================================

@dataclass(frozen=True)
class ArchiveInfo:
    filename: str
    station_id: str
    begin: datetime
    end: datetime
    size_bytes: Optional[int] = None

    @staticmethod
    def from_filename(filename: str, size_bytes: Optional[int] = None) -> Optional["ArchiveInfo"]:
        fn = os.path.basename(str(filename))
        m = ARCHIVE_RE.search(fn)
        if not m:
            return None

        return ArchiveInfo(
            filename=fn,
            station_id=str(m.group(1)).zfill(5),
            begin=datetime.strptime(m.group(2), "%Y%m%d"),
            end=datetime.strptime(m.group(3), "%Y%m%d"),
            size_bytes=size_bytes,
        )


# =============================================================================
# DWD index parsing + caching
# =============================================================================

class DWDArchiveIndex:
    """
    Parse the DWD directory listing (Apache autoindex HTML) and cache results as Parquet.
    """

    def __init__(
        self,
        hist_url: str,
        timeout: int = 60,
        cache_path: Union[str, Path] = "data/cache/index/dwd_rr_hist_index.parquet",
    ):
        self.hist_url = str(hist_url)
        self.timeout = int(timeout)
        self.cache_path = Path(cache_path)
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)

    def _fetch_html(self) -> str:
        r = requests.get(self.hist_url, timeout=self.timeout)
        r.raise_for_status()
        return r.text

    def _parse_archives_from_html(self, html: str) -> list[ArchiveInfo]:
        file_re = re.compile(r'href="(stundenwerte_RR_\d{5}_\d{8}_\d{8}_hist\.zip)"', re.IGNORECASE)
        file_hits = [os.path.basename(x) for x in file_re.findall(html)]
        file_hits = list(dict.fromkeys(file_hits))  # stable unique

        # Best-effort size parsing (may be absent/format-dependent)
        line_re = re.compile(
            r'href="(stundenwerte_RR_\d{5}_\d{8}_\d{8}_hist\.zip)".*?(\d+(?:\.\d+)?\s*[KMGTP]?)\s*$',
            re.IGNORECASE | re.MULTILINE,
        )
        size_map: dict[str, Optional[int]] = {}
        for fn, size_token in line_re.findall(html):
            size_map[os.path.basename(fn)] = _parse_apache_size_to_bytes(size_token)

        archives: list[ArchiveInfo] = []
        for fn in file_hits:
            info = ArchiveInfo.from_filename(fn, size_bytes=size_map.get(fn))
            if info is not None:
                archives.append(info)
        return archives

    def _write_cache(self, archives: list[ArchiveInfo]) -> None:
        df = pd.DataFrame(
            [
                {
                    "filename": a.filename,
                    "station_id": a.station_id,
                    "begin": a.begin,
                    "end": a.end,
                    "size_bytes": a.size_bytes,
                }
                for a in archives
            ]
        )
        df.to_parquet(self.cache_path, index=False)

    def _read_cache(self) -> list[ArchiveInfo]:
        df = pd.read_parquet(self.cache_path)
        out: list[ArchiveInfo] = []
        for r in df.itertuples(index=False):
            out.append(
                ArchiveInfo(
                    filename=str(r.filename),
                    station_id=str(r.station_id).zfill(5),
                    begin=pd.to_datetime(r.begin).to_pydatetime(),
                    end=pd.to_datetime(r.end).to_pydatetime(),
                    size_bytes=int(r.size_bytes) if r.size_bytes is not None else None,
                )
            )
        return out

    def list_archives(self, force_refresh: bool = False) -> list[ArchiveInfo]:
        if (not force_refresh) and self.cache_path.exists():
            return self._read_cache()

        html = self._fetch_html()
        archives = self._parse_archives_from_html(html)

        self._write_cache(archives)
        return archives


# =============================================================================
# Archive selection
# =============================================================================

class ArchiveSelector:
    """
    Selection logic:
      - Keep only NRW stations (nrw_ids).
      - If station_id is provided: select all archives for that station.
      - Else: select archives that overlap [start, end] by year range (fast pre-filter).
    """

    @staticmethod
    def select(
        archives: Iterable[Union[ArchiveInfo, dict, str, Path]],
        start: datetime,
        end: datetime,
        nrw_ids: set[str],
        station_id: Optional[str] = None,
    ) -> list[str]:
        selected: list[str] = []
        station_id_norm = _normalize_station_id(station_id)

        start_year = start.year
        end_year = end.year

        for arc in archives:
            info: Optional[ArchiveInfo] = None

            if isinstance(arc, ArchiveInfo):
                info = arc

            elif isinstance(arc, dict):
                filename = arc.get("filename") or arc.get("name") or arc.get("file") or arc.get("href")
                st_id = arc.get("station_id")
                begin = arc.get("begin")
                arc_end = arc.get("end")
                size_bytes = arc.get("size_bytes")

                if filename and st_id and begin and arc_end:
                    info = ArchiveInfo(
                        filename=os.path.basename(str(filename)),
                        station_id=str(st_id).zfill(5),
                        begin=begin if isinstance(begin, datetime) else pd.to_datetime(begin).to_pydatetime(),
                        end=arc_end if isinstance(arc_end, datetime) else pd.to_datetime(arc_end).to_pydatetime(),
                        size_bytes=int(size_bytes) if size_bytes is not None else None,
                    )
                elif filename:
                    info = ArchiveInfo.from_filename(str(filename), size_bytes=size_bytes)

            else:
                info = ArchiveInfo.from_filename(str(arc))

            if info is None:
                continue

            if info.station_id not in nrw_ids:
                continue

            if station_id_norm is not None:
                if info.station_id == station_id_norm:
                    selected.append(info.filename)
                continue

            if info.end.year < start_year or info.begin.year > end_year:
                continue

            selected.append(info.filename)

        return selected


# =============================================================================
# Downloading
# =============================================================================

class DWDDownloader:
    def __init__(
        self,
        hist_url: str,
        out_dir: Union[str, Path],
        timeout: int = 60,
        skip_existing: bool = True,
    ):
        self.hist_url = str(hist_url).rstrip("/") + "/"
        self.out_dir = Path(out_dir)
        self.timeout = int(timeout)
        self.skip_existing = bool(skip_existing)
        self.out_dir.mkdir(parents=True, exist_ok=True)

    def download(self, selected_filenames: list[str]) -> list[Path]:
        paths: list[Path] = []

        for filename in selected_filenames:
            fn = os.path.basename(str(filename))
            url = self.hist_url + fn
            path = self.out_dir / fn

            if self.skip_existing and path.exists():
                paths.append(path)
                continue

            r = requests.get(url, timeout=self.timeout)
            r.raise_for_status()
            path.write_bytes(r.content)
            paths.append(path)

        return paths


# =============================================================================
# ZIP parsing + per-ZIP Parquet cache
# =============================================================================

class RRZipReader:
    """
    Read one DWD RR ZIP archive into a raw DataFrame.
    """

    def read(self, zip_path: Union[str, Path]) -> Optional[pd.DataFrame]:
        zip_path = Path(zip_path)

        try:
            with zipfile.ZipFile(zip_path) as z:
                names = z.namelist()
                if not names:
                    return None

                data_name: Optional[str] = None
                for n in names:
                    bn = os.path.basename(n)
                    if bn.startswith("produkt_") and (bn.endswith(".txt") or bn.endswith(".csv")):
                        data_name = n
                        break

                if data_name is None:
                    for n in names:
                        bn = os.path.basename(n)
                        if bn.endswith(".txt") and "produkt" in bn.lower():
                            data_name = n
                            break

                if data_name is None:
                    return None

                with z.open(data_name) as f:
                    df = pd.read_csv(
                        f,
                        sep=";",
                        header=0,
                        encoding="latin1",
                        low_memory=False,
                    )
        except Exception:
            return None

        df.columns = df.columns.astype(str).str.strip()
        df = df.rename(columns={"Stations_id": "STATIONS_ID"})

        if "MESS_DATUM" not in df.columns or "STATIONS_ID" not in df.columns:
            return None

        df["STATIONS_ID"] = df["STATIONS_ID"].astype(str).str.strip().str.zfill(5)

        s = df["MESS_DATUM"].astype(str).str.strip()
        if s.str.len().eq(10).all():
            df["MESS_DATUM"] = pd.to_datetime(s, format="%Y%m%d%H", errors="coerce")
        elif s.str.len().eq(12).all():
            df["MESS_DATUM"] = pd.to_datetime(s, format="%Y%m%d%H%M", errors="coerce")
        else:
            df["MESS_DATUM"] = pd.to_datetime(s, errors="coerce")

        df = df.dropna(subset=["MESS_DATUM"])
        return df


class CachedRRZipReader(RRZipReader):
    """
    Cache each ZIP as a compact Parquet file (zip-level cache).
    """

    def __init__(
        self,
        parquet_dir: Union[str, Path] = "data/cache/rr_parquet",
        keep_cols: tuple[str, ...] = ("STATIONS_ID", "MESS_DATUM", "R1", "WRTR"),
    ):
        super().__init__()
        self.parquet_dir = Path(parquet_dir)
        self.parquet_dir.mkdir(parents=True, exist_ok=True)
        self.keep_cols = keep_cols

    def _parquet_path(self, zip_path: Path) -> Path:
        return self.parquet_dir / (zip_path.stem + ".parquet")

    def read(self, zip_path: Union[str, Path]) -> Optional[pd.DataFrame]:
        zip_path = Path(zip_path)
        pq_path = self._parquet_path(zip_path)

        if pq_path.exists():
            try:
                return pd.read_parquet(pq_path)
            except Exception:
                # Corrupted Parquet -> rebuild
                pass

        df = super().read(zip_path)
        if df is None or df.empty:
            return df

        cols = [c for c in self.keep_cols if c in df.columns]
        df_out = df[cols].copy()

        df_out["STATIONS_ID"] = df_out["STATIONS_ID"].astype(str).str.strip().str.zfill(5)
        df_out["MESS_DATUM"] = pd.to_datetime(df_out["MESS_DATUM"], errors="coerce")
        df_out = df_out.dropna(subset=["MESS_DATUM"])

        pq_path.parent.mkdir(parents=True, exist_ok=True)
        df_out.to_parquet(pq_path, index=False)

        return df_out


# =============================================================================
# Dataset building (from ZIPs)
# =============================================================================

class DatasetBuilder:
    def __init__(self, zip_reader: Optional[RRZipReader] = None):
        self.zip_reader = zip_reader or RRZipReader()

    @staticmethod
    def validate_date_range(start: datetime, end: datetime, max_days: Optional[int] = None) -> None:
        if start > end:
            raise ValueError("Start date must be <= end date.")

        min_dt = datetime(1995, 1, 1)
        max_dt = datetime(2024, 12, 31, 23, 59, 59)

        if start < min_dt or end > max_dt:
            raise ValueError("Allowed range is from 1995-01-01 to 2024-12-31.")

        if max_days is None:
            return

        delta_days = (end - start).days + 1
        if delta_days > max_days:
            raise ValueError(f"Range is too long. Max allowed: {max_days} days.")

    def build(self, zip_paths: list[Path], start: datetime, end: datetime) -> pd.DataFrame:
        self.validate_date_range(start, end, max_days=None)

        dfs: list[pd.DataFrame] = []
        for path in zip_paths:
            df = self.zip_reader.read(path)
            if df is None or df.empty:
                continue

            df = df[(df["MESS_DATUM"] >= start) & (df["MESS_DATUM"] <= end)].copy()
            if not df.empty:
                dfs.append(df)

        if not dfs:
            return pd.DataFrame()

        return pd.concat(dfs, ignore_index=True)


# =============================================================================
# Stations metadata (NRW subset) + caching
# =============================================================================

class StationsRepository:
    def __init__(self, stations_meta_path: Union[str, Path], cache_meta_dir: Union[str, Path] = "data/cache/meta"):
        self.stations_meta_path = Path(stations_meta_path)
        self.cache_meta_dir = Path(cache_meta_dir)
        self.cache_meta_dir.mkdir(parents=True, exist_ok=True)
        self._nrw_cache_path = self.cache_meta_dir / "nrw_stations.parquet"

    def load_metadata(self) -> pd.DataFrame:
        stations_meta = pd.read_fwf(
            self.stations_meta_path,
            skiprows=2,
            header=None,
            encoding="latin1",
        )

        if stations_meta.shape[1] > 8:
            stations_meta = stations_meta.iloc[:, :8]
        elif stations_meta.shape[1] < 8:
            raise ValueError(f"stations_metadata parsed into {stations_meta.shape[1]} columns, expected 8")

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

        stations_meta["STATIONS_ID"] = stations_meta["STATIONS_ID"].astype(str).str.strip().str.zfill(5)
        stations_meta["lat"] = pd.to_numeric(stations_meta["geoBreite"], errors="coerce")
        stations_meta["lon"] = pd.to_numeric(stations_meta["geoLaenge"], errors="coerce")
        return stations_meta

    def build_and_cache_nrw(self) -> pd.DataFrame:
        meta = self.load_metadata()
        nrw = meta[meta["Bundesland"] == "Nordrhein-Westfalen"].copy()

        keep = [
            "STATIONS_ID",
            "Stationsname",
            "Bundesland",
            "lat",
            "lon",
            "von_datum",
            "bis_datum",
            "Stationshoehe",
        ]
        nrw = nrw[[c for c in keep if c in nrw.columns]].copy()

        nrw.to_parquet(self._nrw_cache_path, index=False)
        return nrw

    def get_nrw(self, force_rebuild: bool = False) -> tuple[pd.DataFrame, set[str]]:
        if (not force_rebuild) and self._nrw_cache_path.exists():
            nrw_meta = pd.read_parquet(self._nrw_cache_path)
        else:
            nrw_meta = self.build_and_cache_nrw()

        nrw_meta["STATIONS_ID"] = nrw_meta["STATIONS_ID"].astype(str).str.strip().str.zfill(5)
        nrw_ids = set(nrw_meta["STATIONS_ID"].dropna().unique())
        return nrw_meta, nrw_ids


# =============================================================================
# Core computations
# =============================================================================

class ExtremePrecipitationAnalyzer:
    @staticmethod
    def compute_max_hourly_precipitation(df: pd.DataFrame) -> pd.DataFrame:
        if df is None or df.empty:
            return pd.DataFrame()

        if "R1" not in df.columns:
            raise ValueError("Precipitation column 'R1' not found.")

        df2 = df.copy()
        df2["STATIONS_ID"] = df2["STATIONS_ID"].astype(str).str.strip().str.zfill(5)
        df2["R1"] = pd.to_numeric(df2["R1"], errors="coerce")

        out = (
            df2.groupby("STATIONS_ID")["R1"]
            .max()
            .reset_index()
            .rename(columns={"R1": "max_hourly_precip_mm"})
        )
        return out

    @staticmethod
    def apply_wrtr_filter(df: pd.DataFrame, precip_mode: str) -> pd.DataFrame:
        """
        precip_mode:
          - "any"
          - "liquid" -> WRTR == 6
          - "solid"  -> WRTR == 7
          - "mixed"  -> WRTR == 8
        """
        if df is None or df.empty:
            return df

        if precip_mode == "any":
            return df

        if "WRTR" not in df.columns:
            return df

        df2 = df.copy()
        df2["WRTR"] = pd.to_numeric(df2["WRTR"], errors="coerce")

        wrtr_map = {"liquid": 6, "solid": 7, "mixed": 8}
        code = wrtr_map.get(precip_mode)
        if code is None:
            raise ValueError("precip_mode must be one of: any, liquid, solid, mixed")

        return df2[df2["WRTR"] == code].copy()


# =============================================================================
# Dataset-level Parquet cache (period/scope cache)
# =============================================================================

def dataset_parquet_path(
    start: datetime,
    end: datetime,
    *,
    processed_dir: Union[str, Path] = "data/processed",
    station_id: Optional[str] = None,
    precip_mode: str = "any",
) -> Path:
    """
    Build a safe cache key for a *built dataset* (not per-ZIP).
    Includes station_id (or 'all') and precip_mode to avoid cache collisions.
    """
    processed_dir = _ensure_dir(processed_dir)
    sid = _normalize_station_id(station_id) or "all"
    mode = str(precip_mode).strip().lower()
    return processed_dir / f"rr_{sid}_{start:%Y%m%d}_{end:%Y%m%d}_wrtr_{mode}.parquet"


def build_dataset_with_parquet_cache(
    zip_paths: list[Union[str, Path]],
    start: datetime,
    end: datetime,
    *,
    station_id: Optional[str] = None,
    precip_mode: str = "any",
    processed_dir: Union[str, Path] = "data/processed",
    use_zip_parquet_cache: bool = True,
) -> pd.DataFrame:
    """
    Dataset-level cache:
      - If cached dataset parquet exists -> load and return immediately
      - Else build from ZIPs, optionally using per-ZIP parquet cache, then save and return
    """
    out_path = dataset_parquet_path(
        start,
        end,
        processed_dir=processed_dir,
        station_id=station_id,
        precip_mode=precip_mode,
    )

    if out_path.exists():
        return pd.read_parquet(out_path)

    zip_paths = [Path(p) for p in zip_paths]

    reader = CachedRRZipReader() if use_zip_parquet_cache else RRZipReader()
    builder = DatasetBuilder(zip_reader=reader)

    df = builder.build(zip_paths, start, end)
    if df is None or df.empty:
        return pd.DataFrame()

    # Apply WRTR filter here so cache is consistent with precip_mode
    df = ExtremePrecipitationAnalyzer.apply_wrtr_filter(df, precip_mode=precip_mode)

    if df is not None and not df.empty:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        df.to_parquet(out_path, index=False)

    return df


# =============================================================================
# Folium utilities
# =============================================================================

class FoliumMapBuilder:
    def __init__(self, tiles: str = "CartoDB positron", zoom_start: int = 7):
        self.tiles = tiles
        self.zoom_start = int(zoom_start)

    def build(self, df_map: pd.DataFrame):
        import folium
        from branca.colormap import LinearColormap

        nrw_center = [51.4, 7.2]
        if df_map is None or df_map.empty:
            return folium.Map(location=nrw_center, zoom_start=self.zoom_start, tiles=self.tiles)

        m = folium.Map(location=nrw_center, zoom_start=self.zoom_start, tiles=self.tiles)

        vmin = float(df_map["max_hourly_precip_mm"].min())
        vmax = float(df_map["max_hourly_precip_mm"].max())

        colormap = LinearColormap(
            colors=["#ffffcc", "#c7e9b4", "#7fcdbb", "#41b6c4", "#1d91c0", "#225ea8"],
            vmin=vmin,
            vmax=vmax,
        )
        colormap.caption = "Max hourly precipitation (mm)"
        colormap.add_to(m)

        for _, row in df_map.iterrows():
            val = float(row["max_hourly_precip_mm"])
            folium.CircleMarker(
                location=[float(row["lat"]), float(row["lon"])],
                radius=6,
                color=colormap(val),
                fill=True,
                fill_color=colormap(val),
                fill_opacity=0.85,
                weight=1,
                popup=f"Station: {row['STATIONS_ID']}<br>Max: {val:.1f} mm",
            ).add_to(m)

        return m

    @staticmethod
    def save(m, out_html: Union[str, Path]) -> Path:
        out_html = Path(out_html)
        out_html.parent.mkdir(parents=True, exist_ok=True)
        m.save(str(out_html))
        return out_html


# =============================================================================
# Pipeline
# =============================================================================

class ExtremePrecipitationPipeline:
    def __init__(
        self,
        hist_url: str,
        stations_meta_path: Union[str, Path],
        download_dir: Union[str, Path],
        output_dir: Union[str, Path] = "outputs",
        max_days: Optional[int] = None,
        index_cache_path: Union[str, Path] = "data/cache/index/dwd_rr_hist_index.parquet",
        rr_parquet_dir: Union[str, Path] = "data/cache/rr_parquet",
        meta_cache_dir: Union[str, Path] = "data/cache/meta",
    ):
        self.hist_url = str(hist_url)
        self.download_dir = Path(download_dir)
        self.output_dir = Path(output_dir)
        self.max_days = max_days

        self.stations_repo = StationsRepository(stations_meta_path, cache_meta_dir=meta_cache_dir)
        self.index = DWDArchiveIndex(self.hist_url, cache_path=index_cache_path)

        self.downloader = DWDDownloader(self.hist_url, out_dir=self.download_dir)
        self.builder = DatasetBuilder(zip_reader=CachedRRZipReader(parquet_dir=rr_parquet_dir))

        self.analyzer = ExtremePrecipitationAnalyzer()
        self.map_builder = FoliumMapBuilder()

    def run(
        self,
        start: datetime,
        end: datetime,
        precip_mode: str = "any",
        station_id: Optional[str] = None,
        make_map: bool = True,
    ) -> dict:
        nrw_meta, nrw_ids = self.stations_repo.get_nrw()

        station_id_norm = _normalize_station_id(station_id)

        DatasetBuilder.validate_date_range(start, end, max_days=self.max_days)

        if station_id_norm is not None and station_id_norm not in nrw_ids:
            return {
                "df_map": pd.DataFrame(),
                "df_raw": pd.DataFrame(),
                "zip_paths": [],
                "map": None,
                "html_path": None,
                "message": f"Station {station_id_norm} is not in NRW (Nordrhein-Westfalen).",
            }

        df_coords_all = nrw_meta[["STATIONS_ID", "lat", "lon"]].dropna(subset=["lat", "lon"]).copy()

        archives = self.index.list_archives()
        selected = ArchiveSelector.select(
            archives=archives,
            start=start,
            end=end,
            nrw_ids=nrw_ids,
            station_id=station_id_norm,
        )

        if not selected:
            return {
                "df_map": pd.DataFrame(),
                "df_raw": pd.DataFrame(),
                "zip_paths": [],
                "map": None,
                "html_path": None,
                "message": "No archives selected for this period.",
            }

        zip_paths = self.downloader.download(selected)

        df = self.builder.build(zip_paths, start, end)

        if df is None or df.empty:
            return {
                "df_map": pd.DataFrame(),
                "df_raw": pd.DataFrame(),
                "zip_paths": zip_paths,
                "map": None,
                "html_path": None,
                "message": "No data found for this period.",
            }

        df_filtered = self.analyzer.apply_wrtr_filter(df, precip_mode=precip_mode)
        if df_filtered is None or df_filtered.empty:
            return {
                "df_map": pd.DataFrame(),
                "df_raw": df,
                "zip_paths": zip_paths,
                "map": None,
                "html_path": None,
                "message": "No data after WRTR filtering.",
            }

        df_extreme = self.analyzer.compute_max_hourly_precipitation(df_filtered)
        df_extreme["STATIONS_ID"] = df_extreme["STATIONS_ID"].astype(str).str.strip().str.zfill(5)

        df_map = (
            df_extreme.merge(df_coords_all, on="STATIONS_ID", how="left")
            .dropna(subset=["lat", "lon"])
            .copy()
        )

        html_path = None
        m = None
        if make_map:
            m = self.map_builder.build(df_map)
            out_html = (
                self.output_dir
                / f"map_{start.strftime('%Y%m%d')}_{end.strftime('%Y%m%d')}_{precip_mode}"
                f"{'' if station_id_norm is None else f'_{station_id_norm}'}"
                ".html"
            )
            html_path = str(self.map_builder.save(m, out_html))

        return {
            "df_map": df_map,
            "df_raw": df,  # unfiltered raw data
            "zip_paths": zip_paths,
            "map": m,
            "html_path": html_path,
            "message": None,
        }


# =============================================================================
# Backward-compatible function API
# =============================================================================

def list_historical_rr_archives(hist_url: str):
    idx = DWDArchiveIndex(hist_url, cache_path="data/cache/index/dwd_rr_hist_index.parquet")
    return [
        {
            "filename": a.filename,
            "station_id": a.station_id,
            "begin": a.begin,
            "end": a.end,
            "size_bytes": a.size_bytes,
        }
        for a in idx.list_archives()
    ]


def select_archives(archives, start, end, nrw_ids, station_id: str | None = None):
    return ArchiveSelector.select(archives, start, end, nrw_ids, station_id=station_id)


def save_folium_map(m, out_html):
    return FoliumMapBuilder.save(m, out_html)


def compute_max_hourly_precipitation(df: pd.DataFrame) -> pd.DataFrame:
    return ExtremePrecipitationAnalyzer.compute_max_hourly_precipitation(df)


def get_nrw_stations(stations_meta_path: str | Path):
    return StationsRepository(stations_meta_path).get_nrw()


def run_pipeline(
    start,
    end,
    hist_url,
    stations_meta_path,
    download_dir,
    max_days=None,
    precip_mode="any",
    station_id: str | None = None,
    output_dir="outputs",
    make_map=True,
):
    pipe = ExtremePrecipitationPipeline(
        hist_url=hist_url,
        stations_meta_path=stations_meta_path,
        download_dir=download_dir,
        output_dir=output_dir,
        max_days=max_days,
    )
    return pipe.run(
        start=start,
        end=end,
        precip_mode=precip_mode,
        station_id=station_id,
        make_map=make_map,
    )
