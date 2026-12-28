"""Official macro data with provenance. Sources: FRED, ECB, BIS, World Bank, IMF (no API keys).

Every download is cached in data/macro/ with its URL and retrieval time. Nothing is ever filled in:
a source that fails gives a DataError, or the last saved copy clearly marked as such.
Values are the latest revision, not what was known at the time.
"""
from __future__ import annotations

import io
import json
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import requests

log = logging.getLogger("macro")
CACHE = Path(__file__).resolve().parents[1] / "data" / "macro"
TTL_HOURS = 12
RETRY_SECONDS = 600     # after a failure, do not slow down every trading cycle with the same timeout
_failed: dict[str, tuple[float, str]] = {}


class DataError(RuntimeError):
    pass


@dataclass(frozen=True)
class Spec:
    name: str
    source: str
    code: str
    unit: str
    max_age_days: int   # older than this = stale
    yoy: bool = False   # index level: show as % change on a year earlier


SPECS = {
    "us_policy": Spec("US effective federal funds rate", "FRED", "DFF", "%", 10),
    "ea_policy": Spec("ECB deposit facility rate", "FRED", "ECBDFR", "%", 10),
    "us_2y": Spec("US 2-year Treasury yield", "FRED", "DGS2", "%", 10),
    "ea_2y": Spec("Euro area 2-year AAA government yield", "ECB", "YC/B.U2.EUR.4F.G_N_A.SV_C_YM.SR_2Y", "%", 10),
    "us_10y": Spec("US 10-year Treasury yield", "FRED", "DGS10", "%", 10),
    "vix": Spec("VIX volatility index", "FRED", "VIXCLS", "index", 10),
    "eurusd": Spec("USD per EUR, Federal Reserve noon rate", "FRED", "DEXUSEU", "USD per EUR", 21),
    "us_cpi": Spec("US CPI, all items", "FRED", "CPIAUCSL", "% y/y", 100, True),
    "us_core_cpi": Spec("US core CPI", "FRED", "CPILFESL", "% y/y", 100, True),
    "ea_hicp": Spec("Euro area HICP, all items", "ECB", "HICP/M.U2.N.000000.4D0.ANR", "% y/y", 100),
    "us_unemployment": Spec("US unemployment rate", "FRED", "UNRATE", "%", 100),
    "us_gdp": Spec("US real GDP", "FRED", "GDPC1", "% y/y", 250, True),
}

# ISO2 -> (World Bank / IMF code, BIS code, name)
COUNTRIES = {
    "US": ("USA", "US", "United States"), "XM": ("EMU", "XM", "Euro area"), "DE": ("DEU", "DE", "Germany"),
    "FR": ("FRA", "FR", "France"), "IT": ("ITA", "IT", "Italy"), "ES": ("ESP", "ES", "Spain"),
    "GB": ("GBR", "GB", "United Kingdom"), "CH": ("CHE", "CH", "Switzerland"), "CA": ("CAN", "CA", "Canada"),
    "MX": ("MEX", "MX", "Mexico"), "JP": ("JPN", "JP", "Japan"), "CN": ("CHN", "CN", "China"),
    "IN": ("IND", "IN", "India"), "KR": ("KOR", "KR", "South Korea"), "SG": ("SGP", "SG", "Singapore"),
    "PK": ("PAK", "PK", "Pakistan"), "BD": ("BGD", "BD", "Bangladesh"), "LK": ("LKA", "LK", "Sri Lanka"),
    "ID": ("IDN", "ID", "Indonesia"), "SA": ("SAU", "SA", "Saudi Arabia"), "AE": ("ARE", "AE", "United Arab Emirates"),
    "BR": ("BRA", "BR", "Brazil"), "AR": ("ARG", "AR", "Argentina"), "ZA": ("ZAF", "ZA", "South Africa"),
    "AU": ("AUS", "AU", "Australia"), "NZ": ("NZL", "NZ", "New Zealand"), "TR": ("TUR", "TR", "Turkey"),
}

# World Bank indicators: one harmonised source, so countries can be compared
INDICATORS = {
    "growth": ("Real GDP growth", "NY.GDP.MKTP.KD.ZG", "% y/y"),
    "inflation": ("CPI inflation", "FP.CPI.TOTL.ZG", "% y/y"),
    "unemployment": ("Unemployment (ILO model)", "SL.UEM.TOTL.ZS", "% of labour force"),
    "current_account": ("Current account", "BN.CAB.XOKA.GD.ZS", "% of GDP"),
    "reserves": ("Total reserves", "FI.RES.TOTL.MO", "months of imports"),
    "remittances": ("Remittances received", "BX.TRF.PWKR.DT.GD.ZS", "% of GDP"),
}


@dataclass
class Series:
    spec: Spec
    values: pd.Series           # as published (levels)
    url: str
    retrieved: str
    from_cache_after_error: str = ""
    warnings: list = field(default_factory=list)

    @property
    def shown(self) -> pd.Series:
        """The series in spec.unit: growth on a year earlier for indices, otherwise unchanged."""
        return yoy(self.values) if self.spec.yoy else self.values

    def fact(self, now: datetime | None = None) -> dict:
        v = self.shown.dropna()
        if v.empty:
            raise DataError(f"{self.spec.name}: too little data for {self.spec.unit}")
        age = (pd.Timestamp(now or datetime.now(timezone.utc)).tz_localize(None) - v.index[-1]).days
        return {"name": self.spec.name, "value": round(float(v.iloc[-1]), 4), "unit": self.spec.unit,
                "period": str(v.index[-1].date()), "source": f"{self.spec.source} {self.spec.code}", "url": self.url,
                "retrieved": self.retrieved, "stale": age > self.spec.max_age_days,
                "note": self.from_cache_after_error}


def yoy(s: pd.Series) -> pd.Series:
    """% change on the same period a year earlier, matched by date so gaps cannot shift it."""
    s = s.dropna()
    prev = s.reindex(s.index - pd.DateOffset(years=1))
    return pd.Series((s.to_numpy() / prev.to_numpy() - 1) * 100, index=s.index).dropna()


# ---------------------------------------------------------------- parsers (pure, tested offline)
def parse_csv(text: str, date_col: str | None = None, value_col: str | None = None) -> pd.Series:
    df = pd.read_csv(io.StringIO(text))
    if df.shape[1] < 2:
        raise DataError("unexpected reply (not a data table)")
    d, v = date_col or df.columns[0], value_col or df.columns[1]
    if d not in df or v not in df:
        raise DataError(f"unexpected columns {list(df.columns)[:6]}")
    s = pd.Series(pd.to_numeric(df[v], errors="coerce").to_numpy(), index=pd.to_datetime(df[d])).dropna().sort_index()
    if s.empty or s.index.has_duplicates:
        raise DataError("no usable observations" if s.empty else "duplicate dates")
    return s


def parse_bis(text: str) -> dict[str, pd.Series]:
    df = pd.read_csv(io.StringIO(text))
    if not {"REF_AREA", "TIME_PERIOD", "OBS_VALUE"} <= set(df.columns):
        raise DataError(f"unexpected BIS columns {list(df.columns)[:6]}")
    return {a: pd.Series(g["OBS_VALUE"].astype(float).to_numpy(), index=pd.to_datetime(g["TIME_PERIOD"])).dropna().sort_index()
            for a, g in df.groupby("REF_AREA")}


def parse_worldbank(text: str) -> dict[str, tuple[int, float]]:
    d = json.loads(text)
    if not isinstance(d, list) or len(d) < 2:
        raise DataError(f"World Bank error: {str(d)[:120]}")
    out: dict[str, tuple[int, float]] = {}
    for r in d[1] or []:
        if r["value"] is not None and int(r["date"]) > out.get(r["countryiso3code"], (0, 0))[0]:
            out[r["countryiso3code"]] = (int(r["date"]), float(r["value"]))
    return out


# ---------------------------------------------------------------- download + cache
def _download(url: str) -> str:
    r = requests.get(url, timeout=20)    # FRED and IMF refuse invented browser names; keep the default
    r.raise_for_status()
    return r.text


def _save(path: Path, text: str) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)       # never leaves a half-written file


def fetch(url: str, key: str, parse, refresh: bool = False):
    """Returns (parsed, retrieved_iso, error). A new download replaces the saved copy only if it parses."""
    body, meta = CACHE / f"{key}.txt", CACHE / f"{key}.json"
    saved = old = None
    if body.exists() and meta.exists():
        try:
            info = json.loads(meta.read_text(encoding="utf-8"))
            if info["url"] == url:
                age_h = (datetime.now(timezone.utc) - datetime.fromisoformat(info["retrieved"])).total_seconds() / 3600
                old, saved = parse(body.read_text(encoding="utf-8")), info["retrieved"]
                if age_h < TTL_HOURS and not refresh:
                    return old, saved, ""
        except Exception as e:
            log.warning("saved copy of %s is damaged, downloading again: %s", key, e)
    when, err = _failed.get(url, (0.0, ""))
    if refresh or time.monotonic() - when > RETRY_SECONDS or not err:
        try:
            text = _download(url)
            out = parse(text)
            CACHE.mkdir(parents=True, exist_ok=True)
            now = datetime.now(timezone.utc).isoformat(timespec="seconds")
            _save(body, text)
            _save(meta, json.dumps({"url": url, "retrieved": now}))
            _failed.pop(url, None)
            return out, now, ""
        except Exception as e:
            err = f"{type(e).__name__}: {str(e)[:150]}"
            _failed[url] = (time.monotonic(), err)
            log.warning("%s unavailable: %s", key, err)
    if saved:
        return old, saved, f"download failed, saved copy from {saved[:10]}"
    raise DataError(f"{key}: {err}")


def load(key: str, refresh: bool = False) -> Series:
    sp = SPECS[key]
    if sp.source == "FRED":
        url, parse = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={sp.code}", parse_csv
    else:
        url = f"https://data-api.ecb.europa.eu/service/data/{sp.code}?format=csvdata"
        parse = lambda t: parse_csv(t, "TIME_PERIOD", "OBS_VALUE")
    values, when, err = fetch(url, key, parse, refresh)
    return Series(sp, values, url, when, err)


def load_many(keys, refresh: bool = False) -> tuple[dict[str, Series], dict[str, str]]:
    """Returns (series, errors by key)."""
    def one(k):
        try:
            return k, load(k, refresh), None
        except Exception as e:
            return k, None, str(e)
    with ThreadPoolExecutor(max_workers=4) as pool:
        res = list(pool.map(one, keys))
    return {k: s for k, s, _ in res if s is not None}, {k: e for k, _, e in res if e}


def policy_rates(codes, refresh: bool = False) -> tuple[dict[str, pd.Series], str]:
    """Month-end central bank policy rates (BIS). Countries the BIS does not cover are left out."""
    url = "https://stats.bis.org/api/v1/data/WS_CBPOL/M." + "+".join(sorted(COUNTRIES[c][1] for c in COUNTRIES)) \
        + "?startPeriod=2000-01&format=csv"
    out, when, _ = fetch(url, "bis_policy_rates", parse_bis, refresh)
    return {c: out[COUNTRIES[c][1]] for c in codes if COUNTRIES[c][1] in out}, when


def country_table(codes, refresh: bool = False) -> tuple[list[dict], dict[str, str]]:
    """One row per country and indicator. Missing figures are absent, never estimated."""
    codes = [c.upper() for c in codes]
    unknown = [c for c in codes if c not in COUNTRIES]
    if unknown:
        raise ValueError(f"unknown country {unknown}; choose from {' '.join(COUNTRIES)}")
    rows, errors = [], {}
    iso = ";".join(sorted(v[0] for v in COUNTRIES.values()))

    def wb(item):
        k, (name, code, unit) = item
        url = f"https://api.worldbank.org/v2/country/{iso}/indicator/{code}?format=json&per_page=2000&mrnev=1"
        try:
            return k, name, unit, f"World Bank {code}", fetch(url, f"wb_{k}", parse_worldbank, refresh)
        except Exception as e:
            return k, name, unit, "", str(e)

    def debt(_):
        name, unit = "General government gross debt", "% of GDP"
        url = "https://www.imf.org/external/datamapper/api/v1/GGXWDG_NGDP"
        year = datetime.now(timezone.utc).year - 1

        def parse(t):
            v = json.loads(t)["values"]["GGXWDG_NGDP"]
            return {c: max((int(y), float(x)) for y, x in d.items() if int(y) <= year)
                    for c, d in v.items() if any(int(y) <= year for y in d)}
        try:
            return "debt", name, unit, "IMF WEO (may be an estimate)", fetch(url, "imf_debt", parse, refresh)
        except Exception as e:
            return "debt", name, unit, "", str(e)

    with ThreadPoolExecutor(max_workers=4) as pool:
        jobs = [pool.submit(wb, i) for i in INDICATORS.items()] + [pool.submit(debt, None)]
        results = [j.result() for j in jobs]
    for k, name, unit, source, got in results:
        if isinstance(got, str):
            errors[k] = got
            continue
        for c in codes:
            if COUNTRIES[c][0] in got[0]:
                y, v = got[0][COUNTRIES[c][0]]
                rows.append({"country": c, "key": k, "indicator": name, "value": round(v, 2), "unit": unit,
                             "period": str(y), "source": source})
    try:
        rates, _ = policy_rates(codes, refresh)
        for c, s in rates.items():
            if len(s):
                rows.append({"country": c, "key": "policy_rate", "indicator": "Policy rate", "value": round(float(s.iloc[-1]), 2),
                             "unit": "%", "period": f"{s.index[-1]:%Y-%m}", "source": "BIS WS_CBPOL"})
    except Exception as e:
        errors["policy_rate"] = str(e)
    return rows, errors
