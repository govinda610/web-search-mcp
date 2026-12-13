"""Live numbers from keyless APIs: stock quotes (Yahoo Finance, NSE/BSE included), currency
rates (Frankfurter, ECB data), crypto prices (CoinGecko), weather (Open-Meteo), economic
indicators (World Bank, FRED), flights (Google Flights, Flightradar24), sports (Cricbuzz, ESPN,
Jolpica), weather alerts (NWS, IMD, MeteoAlarm), Spotify and Twitch."""
import asyncio
import base64
import datetime
import html as htmllib
import json
import os
import re
import time
from datetime import date as _date
from datetime import timedelta
from urllib.parse import quote

import httpx

import datasets
import providers
from net import http

WEATHER_CODES = {0: "clear", 1: "mainly clear", 2: "partly cloudy", 3: "overcast", 45: "fog", 48: "fog",
                 51: "light drizzle", 53: "drizzle", 55: "heavy drizzle", 61: "light rain", 63: "rain",
                 65: "heavy rain", 71: "light snow", 73: "snow", 75: "heavy snow", 80: "rain showers",
                 81: "rain showers", 82: "violent rain showers", 95: "thunderstorm", 96: "thunderstorm, hail",
                 99: "thunderstorm, heavy hail"}


async def stock(query: str) -> str:
    """A ticker ("RELIANCE.NS", "AAPL") or a company name, which is looked up first. A trailing
    "NSE" or "BSE" picks that exchange's listing ("reliance NSE", "tata motors BSE")."""
    exchange = re.search(r"\b(nse|bse)\b", query, re.IGNORECASE)
    name = re.sub(r"\b(nse|bse)\b", "", query, flags=re.IGNORECASE).strip()
    suffix = ".NS" if exchange and exchange.group(1).lower() == "nse" else ".BO"
    symbol = name
    if exchange and re.fullmatch(r"[A-Z0-9&-]{1,15}", name):
        symbol = name + suffix  # "RELIANCE NSE" is already a ticker
    elif not re.fullmatch(r"[A-Z0-9^.=-]{1,15}", name):
        found = (await http(f"https://query2.finance.yahoo.com/v1/finance/search?q={quote(name)}"
                            "&quotesCount=8&newsCount=0")).json().get("quotes", [])
        if not found:
            return f"No stock found for {query!r}."
        listed = [f for f in found if exchange and f["symbol"].endswith(suffix)]
        symbol = (listed or found)[0]["symbol"]
    data = (await http(f"https://query1.finance.yahoo.com/v8/finance/chart/{quote(symbol)}?range=5d&interval=1d"))
    result = data.json()["chart"]["result"][0]
    meta = result["meta"]
    closes = [c for c in result["indicators"]["quote"][0]["close"] if c]
    # the last daily bar is today's (or the last session's); chartPreviousClose is the close before the whole 5d window
    price, prev = meta.get("regularMarketPrice"), round(closes[-2], 2) if len(closes) > 1 else meta.get("chartPreviousClose")
    change = f" ({(price - prev) / prev * 100:+.2f}% vs {prev})" if price and prev else ""
    return (f"{meta.get('longName') or meta.get('shortName') or symbol} [{symbol}, {meta.get('fullExchangeName')}]\n"
            f"price: {price} {meta.get('currency')}{change}\n"
            f"day range: {meta.get('regularMarketDayLow')} - {meta.get('regularMarketDayHigh')} | "
            f"52-week: {meta.get('fiftyTwoWeekLow')} - {meta.get('fiftyTwoWeekHigh')}\n"
            f"as of {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(meta.get('regularMarketTime', 0)))} (Yahoo Finance)")


_currency_codes: set[str] | None = None


async def _valid_currency_codes() -> set[str]:
    """Frankfurter's currency list, fetched once and cached, so words like "how" aren't
    mistaken for ISO codes."""
    global _currency_codes
    if _currency_codes is None:
        data = (await http("https://api.frankfurter.dev/v1/currencies")).json()
        _currency_codes = set(data.keys())
    return _currency_codes


async def currency(query: str) -> str:
    """"USD INR", "100 EUR to USD" or "USD" (against INR, EUR, GBP, JPY)."""
    amount = re.search(r"\d+(?:\.\d+)?", query)
    valid = await _valid_currency_codes()
    codes = [c.upper() for c in re.findall(r"\b[A-Za-z]{3}\b", query.replace(" to ", " "))
             if c.upper() in valid]
    if not codes:
        return "Give currency codes, e.g. \"USD INR\" or \"100 EUR to USD\"."
    base, targets = codes[0], ",".join(codes[1:]) or "INR,EUR,GBP,JPY,USD"
    data = (await http(f"https://api.frankfurter.dev/v1/latest?base={base}&symbols={targets}")).json()
    n = float(amount.group(0)) if amount else 1.0
    lines = [f"{n:g} {base} = {rate * n:,.4f} {code}" for code, rate in data.get("rates", {}).items()]
    return "\n".join(lines) + f"\nrates of {data.get('date')} (Frankfurter, European Central Bank data)"


async def crypto(query: str) -> str:
    coins = (await http(f"https://api.coingecko.com/api/v3/search?query={quote(query)}")).json().get("coins", [])
    if not coins:
        return f"No coin found for {query!r}."
    coin = coins[0]
    price = (await http(f"https://api.coingecko.com/api/v3/simple/price?ids={coin['id']}&vs_currencies=usd,inr"
                        "&include_24hr_change=true&include_market_cap=true")).json()[coin["id"]]
    change = price.get("usd_24h_change")
    change_str = f"{change:+.2f}% in 24h" if change is not None else "24h change unknown"
    return (f"{coin['name']} ({coin['symbol']}), market-cap rank {coin.get('market_cap_rank')}\n"
            f"price: ${price['usd']:,} / ₹{price['inr']:,} ({change_str})\n"
            f"market cap: ${price.get('usd_market_cap', 0):,.0f} (CoinGecko)")


_UA = "web-search-mcp/1.0 (+https://github.com/govinda610/web-search-mcp)"  # for APIs that want a named client


def _json_from(s: str, i: int):
    """The JSON array or object starting at s[i] (a '[' or '{'), found by balanced brackets, so a
    value embedded in a page can be lifted out without parsing the whole page."""
    depth, j, instr = 0, i, False
    while j < len(s):
        c = s[j]
        if instr:
            if c == "\\":
                j += 1
            elif c == '"':
                instr = False
        elif c == '"':
            instr = True
        elif c in "[{":
            depth += 1
        elif c in "}]":
            depth -= 1
            if depth == 0:
                return json.loads(s[i:j + 1])
        j += 1
    raise ValueError("unbalanced JSON")


def _keyed(s: str, key: str):
    """The first JSON array or object after a '"key":' in a page's embedded data (skipping Next.js
    references like "$L2a"), or None."""
    for m in re.finditer(rf'"{key}":(?=[\[{{])', s):
        try:
            return _json_from(s, m.end())
        except ValueError:
            continue
    return None


async def _geocode(place: str) -> dict | None:
    """Open-Meteo's geocoder: the most populous of its first five matches, so "Bangalore" is Bengaluru,
    not the Pakistani village it lists first."""
    results = (await http(f"https://geocoding-api.open-meteo.com/v1/search?name={quote(place)}&count=5")).json().get("results")
    best = max(results, key=lambda r: r.get("population") or 0) if results else None
    if best and (best.get("population") or 0) >= 20000:
        return best
    # Open-Meteo knows cities by one name ("Bengaluru"): for "Bangalore" its only match is a village.
    # OpenStreetMap knows the other names; use it when Open-Meteo found nothing sizeable.
    try:
        osm = (await http(f"https://nominatim.openstreetmap.org/search?q={quote(place)}&format=jsonv2&limit=1"
                          "&addressdetails=1&accept-language=en", headers={"User-Agent": datasets._OSM_UA})).json()
    except Exception:  # noqa: BLE001 - keep Open-Meteo's answer, if any
        osm = []
    if not osm:
        return best
    a = osm[0].get("address", {})
    return {"name": osm[0].get("name") or place, "latitude": float(osm[0]["lat"]), "longitude": float(osm[0]["lon"]),
            "admin1": a.get("state", ""), "country": a.get("country", ""),
            "country_code": a.get("country_code", "").upper()}


async def weather(query: str) -> str:
    p = await _geocode(query)
    if not p:
        return f"No place found for {query!r}."
    data = (await http(f"https://api.open-meteo.com/v1/forecast?latitude={p['latitude']}&longitude={p['longitude']}"
                       "&current=temperature_2m,apparent_temperature,relative_humidity_2m,wind_speed_10m,weather_code"
                       "&daily=temperature_2m_max,temperature_2m_min,precipitation_probability_max,weather_code"
                       "&timezone=auto&forecast_days=4")).json()
    now, day = data["current"], data["daily"]
    lines = [f"{p['name']}, {p.get('admin1', '')}, {p.get('country', '')} (local time {now['time']})",
             f"now: {now['temperature_2m']}°C (feels {now['apparent_temperature']}°C), "
             f"{WEATHER_CODES.get(now['weather_code'], 'code ' + str(now['weather_code']))}, "
             f"humidity {now['relative_humidity_2m']}%, wind {now['wind_speed_10m']} km/h"]
    for i, date in enumerate(day["time"]):
        lines.append(f"{date}: {day['temperature_2m_min'][i]}-{day['temperature_2m_max'][i]}°C, "
                     f"{WEATHER_CODES.get(day['weather_code'][i], '?')}, rain chance {day['precipitation_probability_max'][i]}%")
    return "\n".join(lines) + "\n(Open-Meteo)"


# indicator word -> World Bank code; longest phrase checked first so "gdp growth" beats "gdp"
WB_INDICATORS = {"gdp growth": "NY.GDP.MKTP.KD.ZG", "gdp": "NY.GDP.MKTP.CD", "inflation": "FP.CPI.TOTL.ZG",
                 "cpi": "FP.CPI.TOTL.ZG", "unemployment": "SL.UEM.TOTL.ZS", "population": "SP.POP.TOTL",
                 "debt": "GC.DOD.TOTL.GD.ZS"}
WB_ALIASES = {"us": "united states", "usa": "united states", "america": "united states", "uk": "united kingdom"}

_wb_countries: dict[str, str] | None = None


async def _wb_get(url: str, tries: int = 2) -> dict:
    """The World Bank's API is slow and flaky; a longer timeout and one retry get most calls through."""
    for attempt in range(tries):
        try:
            return (await http(url, timeout=30)).json()
        except Exception:  # a timeout here is transient
            if attempt + 1 == tries:
                raise
            await asyncio.sleep(1.5)


async def _wb_country_codes() -> dict[str, str]:
    """World Bank's own country/aggregate list, name -> id, fetched once and cached. The IMF's
    country list is the fallback when the World Bank is slow."""
    global _wb_countries
    if _wb_countries is None:
        try:
            data = await _wb_get("https://api.worldbank.org/v2/country?format=json&per_page=400")
            _wb_countries = {c["name"].lower(): c["id"] for c in data[1]}
        except Exception:  # noqa: BLE001 - the IMF publishes the same names and ISO3 codes
            countries = (await http("https://www.imf.org/external/datamapper/api/v1/countries",
                                    timeout=30)).json().get("countries", {})
            _wb_countries = {c["label"].lower(): code for code, c in countries.items()}
    return _wb_countries


_MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September",
           "October", "November", "December"]
MOSPI = "https://api.mospi.gov.in/api"


async def _mospi_rows(path: str, **params) -> list[dict]:
    qs = "&".join(f"{k}={v}" for k, v in params.items())
    return (await http(f"{MOSPI}/{path}?{qs}")).json().get("data") or []


async def _mospi(query: str) -> str:
    """India's monthly CPI, IIP (industrial production) and WPI, from MoSPI's eSankhyiki API."""
    words = query.lower()
    if re.search(r"\biip\b|industrial", words):
        latest = (await _mospi_rows("iip/getIIPMonthly"))[0]
        year, month, rows = latest["year"], _MONTHS.index(latest["month"]) + 1, [latest]
        for _ in range(2):  # the two months before it
            year, month = (year, month - 1) if month > 1 else (year - 1, 12)
            rows += (await _mospi_rows("iip/getIIPMonthly", year=year, month_code=month))[:1]
        lines = [f"India Index of Industrial Production, general (base {latest['base_year']}):"]
        lines += [f"{r['month']} {r['year']}: index {r['index']}, {r['growth_rate']}% year on year" for r in rows]
        return "\n".join(lines) + "\n(MoSPI)"
    if re.search(r"\bwpi\b|wholesale", words):
        latest = (await _mospi_rows("wpi/getWpiRecords"))[0]
        year, month = latest["year"], _MONTHS.index(latest["month"]) + 1
        before = (await _mospi_rows("wpi/getWpiRecords", year=year - 1, month_code=month))[0]
        change = (float(latest["index_value"]) / float(before["index_value"]) - 1) * 100
        return (f"India Wholesale Price Index, all commodities (base {latest['base_year']}):\n"
                f"{latest['month']} {year}: {latest['index_value']} ({change:+.1f}% on {before['month']} {year - 1}: "
                f"{before['index_value']})\n(MoSPI)")
    for year in (time.gmtime().tm_year, time.gmtime().tm_year - 1):  # newest first; this year may have no data yet
        rows = await _mospi_rows("cpi/getCPIIndex", year=year, state_code=99, sector_code=3, series="Current",
                                 base_year=2012, division_code=0, group_code=0)
        if rows:
            break
    else:
        raise RuntimeError("MoSPI returned no CPI rows")
    lines = ["India Consumer Price Index, all items, all-India combined (2012 base series):"]
    lines += [f"{r['month']} {r['year']}: index {r['index']}, {r['inflation']}% year on year" for r in rows[:6]]
    return "\n".join(lines) + "\n(MoSPI; this API serves the 2012 series, so the latest month may lag the press release)"


FRED_SERIES = {"fed funds": ("FEDFUNDS", "Effective federal funds rate, %"),
               "federal funds": ("FEDFUNDS", "Effective federal funds rate, %"),
               "10 year": ("DGS10", "10-year Treasury yield, %"), "10-year": ("DGS10", "10-year Treasury yield, %"),
               "yield curve": ("T10Y2Y", "10-year minus 2-year Treasury spread, %"),
               "mortgage": ("MORTGAGE30US", "30-year fixed mortgage rate, %"),
               "unemployment": ("UNRATE", "US unemployment rate, %"),
               "cpi": ("CPIAUCSL", "US consumer price index, all urban consumers (1982-84 = 100)"),
               "inflation": ("CPIAUCSL", "US consumer price index, all urban consumers (1982-84 = 100)"),
               "gdp": ("GDPC1", "US real GDP, billions of chained 2017 dollars"),
               "payrolls": ("PAYEMS", "US nonfarm payrolls, thousands"),
               "m2": ("M2SL", "US M2 money stock, billions of dollars")}


async def _fred(query: str) -> str:
    """With FRED_API_KEY: search by name. Without: a series id in the query (UNRATE, DGS10) or
    a common phrase (fed funds, 10 year, mortgage...), read from FRED's keyless CSV download."""
    key = os.environ.get("FRED_API_KEY")
    if key:
        found = (await http(f"https://api.stlouisfed.org/fred/series/search?search_text={quote(query)}"
                            f"&api_key={key}&file_type=json&limit=1")).json().get("seriess") or []
        if not found:
            return f"No FRED series found for {query!r}."
        series = found[0]
        obs = (await http(f"https://api.stlouisfed.org/fred/series/observations?series_id={series['id']}"
                          f"&api_key={key}&file_type=json&sort_order=desc&limit=8")).json().get("observations", [])
        lines = [f"{series['title']} ({series['id']}, {series.get('units', '')}, {series.get('frequency', '')})"]
        lines += [f"{o['date']}: {o['value']}" for o in reversed(obs)]
        return "\n".join(lines) + "\n(FRED, Federal Reserve Bank of St. Louis)"
    series_id = next(iter(re.findall(r"\b[A-Z][A-Z0-9]{3,}\b", query)), None)
    label = ""
    if not series_id:
        phrase = next((p for p in sorted(FRED_SERIES, key=len, reverse=True) if p in query.lower()), None)
        if not phrase:
            raise ValueError('No World Bank or FRED match. Ask e.g. "India GDP growth" (indicators: gdp, gdp growth, '
                             'inflation/cpi, unemployment, population, debt), or for FRED give a series id ("UNRATE", "DGS10", "T10Y2Y"; ids are in the '
                             "URL of any series at fred.stlouisfed.org) or a phrase such as \"fed funds rate\", "
                             '"US 10 year yield", "mortgage rate". Searching by arbitrary name needs FRED_API_KEY.')
        series_id, label = FRED_SERIES[phrase]
    r = await http(f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}")
    rows = [line.split(",") for line in r.text.strip().splitlines()[1:]]
    rows = [row for row in rows if len(row) == 2 and row[1] not in ("", ".")][-8:]
    if not rows:
        raise ValueError(f"FRED has no data for series id {series_id!r}.")
    return "\n".join([f"{label or series_id} ({series_id})"] + [f"{d}: {v}" for d, v in rows]) + "\n(FRED)"


IMF_INDICATORS = {"gdp growth": "NGDP_RPCH", "gdp per capita": "NGDPDPC", "gdp": "NGDPD", "inflation": "PCPIPCH",
                  "cpi": "PCPIPCH", "unemployment": "LUR", "current account": "BCA_NGDPD", "debt": "GGXWDG_NGDP",
                  "deficit": "GGXCNL_NGDP", "population": "LP"}


async def _imf(query: str) -> str:
    """World Economic Outlook annual series with forecasts, from the IMF DataMapper API."""
    words = query.lower()
    name = next((n for n in sorted(IMF_INDICATORS, key=len, reverse=True) if n in words), None)
    countries = await _wb_country_codes()
    country = next((c for c in sorted(countries, key=len, reverse=True) if re.search(rf"\b{re.escape(c)}\b", words)),
                   WB_ALIASES.get(next((a for a in WB_ALIASES if re.search(rf"\b{a}\b", words)), "")))
    if not name or not country:
        raise ValueError('IMF needs a country and an indicator, e.g. "IMF India gdp growth". Indicators: '
                         + ", ".join(IMF_INDICATORS) + ".")
    code = IMF_INDICATORS[name]
    iso = countries[country]
    meta = (await http("https://www.imf.org/external/datamapper/api/v1/indicators", timeout=25)).json()["indicators"][code]
    values = (await http(f"https://www.imf.org/external/datamapper/api/v1/{code}/{iso}",
                         timeout=25)).json()["values"][code]
    series = values.get(iso)
    if not series:
        raise ValueError(f"The IMF has no {name} series for {country.title()} ({iso}).")
    this_year = time.gmtime().tm_year
    window = [(y, v) for y, v in sorted(series.items()) if this_year - 4 <= int(y) <= this_year + 3]
    lines = [f"{country.title()}: {meta['label'].strip()} ({(meta.get('unit') or '').strip()})"]
    lines += [f"{y}: {v:,.2f}" + (" (projection)" if int(y) >= this_year else "") for y, v in window]
    return "\n".join(lines) + "\n(IMF World Economic Outlook, DataMapper)"


# dataflow, series key ({c} = ISO3 country), description
OECD_SERIES = {"inflation": ("OECD.SDD.TPS,DSD_PRICES@DF_PRICES_ALL,1.0", "{c}.M.N.CPI.PA._T.N.GY",
                             "consumer price inflation, annual % change, all items"),
               "unemployment": ("OECD.SDD.TPS,DSD_LFS@DF_IALFS_UNE_M,1.0", "{c}.UNE_LF_M.PT_LF_SUB._Z.Y._T.Y_GE15._Z.M",
                                "unemployment rate, % of labour force, seasonally adjusted")}


async def _oecd(query: str) -> str:
    words = query.lower()
    kind = "unemployment" if "unemployment" in words else "inflation" if re.search(r"inflation|cpi|prices", words) else None
    countries = await _wb_country_codes()
    country = next((c for c in sorted(countries, key=len, reverse=True) if re.search(rf"\b{re.escape(c)}\b", words)),
                   WB_ALIASES.get(next((a for a in WB_ALIASES if re.search(rf"\b{a}\b", words)), "")))
    if not kind or not country:
        raise ValueError('OECD needs a country and "inflation" (or cpi) or "unemployment", e.g. "OECD Japan inflation".')
    flow, key, label = OECD_SERIES[kind]
    r = await http(f"https://sdmx.oecd.org/public/rest/data/{flow}/{key.format(c=countries[country])}"
                   "?lastNObservations=8&format=jsondata", timeout=40)
    if r.text.lstrip().startswith("NoResultsFound") or "dataSets" not in r.text:
        raise ValueError(f"OECD has no {kind} series for {country.title()} (it covers OECD members and partners).")
    data = r.json()["data"]
    periods = data["structure"]["dimensions"]["observation"][0]["values"]
    obs = next(iter(data["dataSets"][0]["series"].values()))["observations"]
    lines = [f"{country.title()}: {label}"]
    lines += sorted(f"{periods[int(i)]['id']}: {v[0]:.2f}" for i, v in obs.items())
    return "\n".join(lines) + "\n(OECD)"


EU_GEO = {"euro area": "EA20", "eurozone": "EA20", "european union": "EU27_2020", "germany": "DE", "france": "FR",
          "italy": "IT", "spain": "ES", "netherlands": "NL", "belgium": "BE", "austria": "AT", "portugal": "PT",
          "ireland": "IE", "greece": "EL", "finland": "FI", "poland": "PL", "sweden": "SE", "denmark": "DK"}
# dataset, fixed filters, description
EUROSTAT_SERIES = {"inflation": ("prc_hicp_manr", "coicop=CP00", "HICP inflation, annual % change"),
                   "unemployment": ("une_rt_m", "s_adj=SA&age=TOTAL&unit=PC_ACT&sex=T",
                                    "unemployment rate, % of active population, seasonally adjusted"),
                   "gdp": ("namq_10_gdp", "s_adj=SCA&unit=CLV_PCH_PRE&na_item=B1GQ",
                           "real GDP, % change on the previous quarter, seasonally adjusted")}


async def _eurostat(query: str) -> str:
    words = query.lower()
    kind = "unemployment" if "unemployment" in words else "gdp" if "gdp" in words else \
        "inflation" if re.search(r"inflation|cpi|hicp|prices", words) else None
    place = next((p for p in sorted(EU_GEO, key=len, reverse=True) if re.search(rf"\b{p}\b", words)), "euro area")
    if not kind:
        raise ValueError('Eurostat needs "inflation", "unemployment" or "gdp" and optionally an EU country or '
                         '"euro area" (default), e.g. "Eurostat Germany unemployment".')
    dataset, filters, label = EUROSTAT_SERIES[kind]
    async with httpx.AsyncClient(timeout=30) as client:  # curl_cffi can't verify Eurostat's certificate chain
        r = await client.get("https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data/"
                             f"{dataset}?geo={EU_GEO[place]}&{filters}&lastTimePeriod=8")
    r.raise_for_status()
    data = r.json()
    if "error" in data or not data.get("value"):
        raise ValueError(f"Eurostat has no {kind} data for {place.title()}.")
    periods = sorted(data["dimension"]["time"]["category"]["index"].items(), key=lambda x: x[1])
    lines = [f"{place.title()}: {label}"]
    lines += [f"{period}: {data['value'][str(pos)]}" for period, pos in periods if str(pos) in data["value"]]
    return "\n".join(lines) + f"\n(Eurostat, updated {data.get('updated', '')[:10]})"


async def economy(query: str) -> str:
    """"India GDP growth", "US CPI", "world population". Indicators: gdp, gdp growth,
    inflation/cpi, unemployment, population, debt, via the World Bank. Name a source to use it
    instead: "mospi" (India monthly CPI/IIP/WPI), "imf", "oecd", "eurostat", "fred"."""
    words = query.lower()
    if re.search(r"\bmospi\b|\b(iip|wpi)\b", words) or (re.search(r"\bindia\b", words) and "monthly" in words):
        return await _mospi(query)
    if re.search(r"\bimf\b", words):
        return await _imf(query)
    if re.search(r"\boecd\b", words):
        return await _oecd(query)
    if re.search(r"\beurostat\b|\beuro ?area\b|\beurozone\b|\beuropean union\b", words):
        return await _eurostat(query)
    if re.search(r"\bfred\b", words):
        return await _fred(re.sub(r"\bfred\b", "", query, flags=re.IGNORECASE).strip())
    indicator = next((code for name, code in sorted(WB_INDICATORS.items(), key=lambda x: -len(x[0]))
                      if re.search(rf"\b{re.escape(name)}\b", words)), None)
    countries = await _wb_country_codes()
    country = next((name for name in sorted(countries, key=len, reverse=True)
                    if re.search(rf"\b{re.escape(name)}\b", words)), None)
    if not country:
        alias = next((a for a in WB_ALIASES if re.search(rf"\b{a}\b", words)), None)
        country = WB_ALIASES.get(alias)
    if indicator and country:
        code_id = countries[country]
        try:
            data = await _wb_get(f"https://api.worldbank.org/v2/country/{code_id}/indicator/{indicator}"
                                  "?format=json&per_page=20")
        except Exception as e:  # noqa: BLE001 - the IMF's World Economic Outlook has the same series
            try:
                return await _imf(query)
            except Exception:  # noqa: BLE001 - say what went wrong with the World Bank too
                raise RuntimeError(f"The World Bank's API did not answer ({e}); the IMF's DataMapper neither.") from e
        points = [p for p in data[1] if p.get("value") is not None][:8] if len(data) > 1 else []
        if not points:
            return f"No World Bank data for {country.title()} / {indicator}."
        lines = [f"{points[0]['country']['value']}: {points[0]['indicator']['value']}"]
        for p in reversed(points):
            lines.append(f"{p['date']}: {p['value']:,.2f}")
        return "\n".join(lines) + "\n(World Bank)"
    return await _fred(query)


# ---------------------------------------------------------------- flights

_WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
_FLIGHT_STOP = re.compile(r"^(?:on|return|one|round|next|this|today|tomorrow|\d|mon|tue|wed|thu|fri|sat|sun"
                          r"|jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)")


def _date_in(text: str) -> str | None:
    """The first date in text as YYYY-MM-DD: ISO, "today", "tomorrow", "next friday", "20 dec", "december 20"."""
    words = text.lower()
    m = re.search(r"\b\d{4}-\d{2}-\d{2}\b", words)
    if m:
        return m.group(0)
    today = _date.today()
    if "today" in words:
        return today.isoformat()
    if "tomorrow" in words:
        return (today + timedelta(days=1)).isoformat()
    m = (re.search(r"\b(next|this) (monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b", words)
         or re.search(r"\b(monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b", words))
    if m:
        ahead = (_WEEKDAYS.index(m.group(2) or m.group(1)) - today.weekday()) % 7
        return (today + timedelta(days=ahead + 7 if ahead == 0 and m.group(1) == "next" else ahead)).isoformat()
    for pattern in (r"\b(\d{1,2}) ([a-z]+)\b", r"\b([a-z]+) (\d{1,2})\b"):
        m = re.search(pattern, words)
        if m:
            name, day = (m.group(2), m.group(1)) if m.group(1).isdigit() else m.group(1, 2)
            month = next((i for i, mon in enumerate(_MONTHS) if len(name) <= 9 and name.startswith(mon[:3].lower())), None)
            if month is not None and 1 <= int(day) <= 31:
                d = _date(today.year, month + 1, int(day))
                return (d if d >= today else d.replace(year=today.year + 1)).isoformat()
    return None


def _local(ts: float, offset: int) -> str:
    """A UTC epoch in a place's own clock (offset in seconds): "08 Dec 11:05"."""
    return time.strftime("%d %b %H:%M", time.gmtime(ts + offset)) if ts else "-"


async def _flight_status(code: str) -> str:
    """One flight number's live status (Flightradar24's public list), else FlightAware's page,
    else the route the number is filed for (adsbdb)."""
    try:
        data = (await http(f"https://api.flightradar24.com/common/v1/flight/list.json?query={code}"
                            "&fetchBy=flight&page=1&limit=10")).json()["result"]["response"]["data"] or []
    except Exception:  # noqa: BLE001 - any failure here just means falling through to the slower sources
        data = []
    flights = [x["flight"] for x in data if x.get("flight")]
    now = time.time()
    live = [f for f in flights if f["status"].get("live")]
    ahead = sorted((f for f in flights if (f["time"]["scheduled"]["departure"] or 0) > now - 7200),
                   key=lambda f: f["time"]["scheduled"]["departure"])
    past = sorted((f for f in flights if f not in ahead),
                  key=lambda f: -(f["time"]["real"]["departure"] or f["time"]["scheduled"]["departure"] or 0))
    if not (live or ahead or past):
        return await _flight_status_slow(code)
    lines = [f"{code} (Flightradar24)"]
    for f in (live + ahead + past)[:2]:
        ap, tm, st = f["airport"], f["time"], f["status"]["text"]
        o, d = ap["origin"], ap["destination"]
        dep = tm["real"]["departure"] or tm["estimated"]["departure"] or tm["scheduled"]["departure"]
        arr = tm["real"]["arrival"] or tm["estimated"]["arrival"] or tm["scheduled"]["arrival"]
        scheduled = f" (scheduled {_local(tm['scheduled']['departure'], o['timezone']['offset'])} → {_local(tm['scheduled']['arrival'], d['timezone']['offset'])})" if (tm["real"]["departure"] or tm["estimated"]["departure"]) else ""
        plane = f" · {(f.get('aircraft') or {}).get('model', {}).get('code') or ''}" if (f.get("aircraft") or {}).get("model", {}).get("code") else ""
        lines.append(f"{f['identification']['number']['default']}: {o['code']['iata']} {o['position']['region']['city']} → "
                     f"{d['code']['iata']} {d['position']['region']['city']} · {st}{plane}\n"
                     f"  dep {_local(dep, o['timezone']['offset'])} → arr {_local(arr, d['timezone']['offset'])} (local times){scheduled}")
    return "\n".join(lines)


async def _flight_status_slow(code: str) -> str:
    """FlightAware's public page (by ICAO ident), then adsbdb's filed route for the number."""
    airline = code[:2]
    fa_error = ""
    try:
        info = (await http(f"https://api.adsbdb.com/v0/airline/{airline}")).json()["response"]["airline"]
    except Exception:  # noqa: BLE001 - the IATA code is a usable fallback
        info = {}
    icao = f"{info.get('icao', airline)}{code[2:]}"
    try:
        page = (await http(f"https://www.flightaware.com/live/flight/{icao}", timeout=25)).text
        i = page.find("var trackpollBootstrap = ")
        if i < 0:
            raise RuntimeError("no flight data on the page")
        f = next(iter(_json_from(page, i + 23)["flights"].values()), None)
        o, d = f["origin"], f["destination"]
        times = f.get("runwayDepartureTimes") or f.get("gateDepartureTimes") or {}
        arr = f.get("runwayArrivalTimes") or f.get("gateArrivalTimes") or {}
        status = {"arrived": "Landed", "scheduled": "Scheduled", "enroute": "En route", "departed": "Departed",
                 "cancelled": "Cancelled", "diverted": "Diverted"}.get(f.get("flightStatus"), f.get("flightStatus", "?"))
        aircraft = (f.get("aircraft") or {}).get("type")
        return (f"{code} ({f.get('friendlyIdent') or icao}) · {o.get('iata')} {o.get('friendlyLocation')} → "
                f"{d.get('iata')} {d.get('friendlyLocation')} · {status}"
                + (f" · {aircraft}" if aircraft else "") + "\n"
                f"  dep {time.strftime('%d %b %H:%M', time.gmtime(times['actual'] or times['estimated'] or times['scheduled'])) if times else '-'} UTC"
                f" → arr {time.strftime('%d %b %H:%M', time.gmtime(arr['actual'] or arr['estimated'] or arr['scheduled'])) if arr.get('scheduled') else '-'} UTC"
                f" · gate {f.get('destination', {}).get('gate') or '-'}{'' if not f.get('diverted') else ' · diverted'} (FlightAware)")
    except Exception as e:  # noqa: BLE001
               fa_error = str(e)
    try:
        route = (await http(f"https://api.adsbdb.com/v0/callsign/{icao}")).json()["response"]["flightroute"]
        return (f"{code} ({route['airline']['name']}) is filed as {route['origin']['iata_code']} {route['origin']['municipality']} → "
                f"{route['destination']['iata_code']} {route['destination']['municipality']}; no live data right now (adsbdb)")
    except Exception as e:
        raise RuntimeError(f"No live data for {code} (Flightradar24, FlightAware: {fa_error}; adsbdb: {e})") from e


def _ds_blocks(page: str) -> list:
    """The data of every AF_initDataCallback block in a Google page."""
    blocks = []
    for m in re.finditer(r"key: 'ds:\d+', hash: '\w+', data:", page):
        try:
            blocks.append(_json_from(page, m.end()))
        except ValueError:
            pass
    return blocks


def _flight_options(page: str) -> list[dict]:
    """Itineraries from a Google Flights results page's embedded data, in Google's order.
    Each: airline, legs (Google's per-leg arrays), stops, minutes, layovers, price (INR)."""
    for block in _ds_blocks(page):
        try:
            itins = block[3][0]
            grp = itins[0][0]
            shaped = (isinstance(grp[0], str) and isinstance(grp[2], list) and isinstance(grp[2][0], list)
                      and len(grp[2][0]) > 22 and isinstance(itins[0][1], list))
        except (IndexError, TypeError, KeyError):
            shaped = False
        if not shaped:
            continue
        out = []
        for it in itins:
            grp = it[0]
            legs = grp[2]
            try:
                price = it[1][0][1]
                shaped = isinstance(grp[9], int) and all(isinstance(leg[8], list) and isinstance(leg[10], list) for leg in legs)
            except (IndexError, TypeError):
                shaped = False
            if shaped:
                out.append({"airline": grp[1][0], "legs": legs, "stops": len(legs) - 1,
                            "minutes": grp[9], "layovers": grp[13] or [], "price": price if isinstance(price, int) else None})
        if out:
            return out
    raise RuntimeError("Google Flights returned no flight data")


def _format_options(options: list[dict], limit: int = 8) -> str:
    """One line per itinerary: "IndiGo 6E 2313 · BLR 06:45 → DEL 09:35 · 2h 50m · non-stop · ₹11,847"."""
    seen, lines = set(), []
    for o in options:
        try:
            first, last = o["legs"][0], o["legs"][-1]
            nums = "/".join(f"{leg[22][0]}{leg[22][1]}" for leg in o["legs"])
            dep = f"{first[8][0]:02d}:{first[8][1]:02d}"
            arr = f"{last[10][0]:02d}:{last[10][1]:02d}" + (f"+{last[9]}d" if last[9] else "")
        except (IndexError, TypeError, ValueError):  # a half-filled entry (Google hides some times): not one to show
            continue
        if o["price"] is None or (nums, o["price"]) in seen:
            continue
        seen.add((nums, o["price"]))
        stops = "non-stop" if not o["stops"] else f"{o['stops']} stop" + ("s" if o["stops"] > 1 else "")
        if o["stops"] and o["layovers"]:
            stops += " in " + ", ".join(f"{lay[1]} ({lay[0] // 60}h {lay[0] % 60:02d}m)" for lay in o["layovers"])
        lines.append(f"{o['airline']} {nums} · {first[3]} {dep} → {last[6]} {arr} · {o['minutes'] // 60}h {o['minutes'] % 60:02d}m · {stops} · ₹{o['price']:,}")
        if len(lines) >= limit:
            break
    if not lines:
        raise RuntimeError("no bookable itineraries")
    priced = [o for o in options if o["price"] is not None]
    cheapest = min(priced, key=lambda o: o["price"])
    if f"₹{cheapest['price']:,}" not in "\n".join(lines):
        lines.append(f"cheapest listed: ₹{cheapest['price']:,} ({cheapest['airline']})")
    return "\n".join(lines)


_amadeus: tuple[float, str] | None = None


async def _amadeus_flights(origin: str, dest: str, day: str, ret: str | None, adults: int) -> str:
    """Amadeus self-service test API (AMADEUS_CLIENT_ID/SECRET): flight offers, IATA codes."""
    global _amadeus
    if not _amadeus or _amadeus[0] < time.time():
        data = (await http("https://test.api.amadeus.com/v1/security/oauth2/token",
                           form={"grant_type": "client_credentials", "client_id": os.environ["AMADEUS_CLIENT_ID"],
                                 "client_secret": os.environ["AMADEUS_CLIENT_SECRET"]})).json()
        _amadeus = (time.time() + data.get("expires_in", 1799) - 60, data["access_token"])
    auth = {"Authorization": f"Bearer {_amadeus[1]}"}

    async def iata(place: str) -> str:
        if re.fullmatch(r"[A-Z]{3}", place):
            return place
        found = (await http(f"https://test.api.amadeus.com/v1/reference-data/locations?subType=CITY&keyword={quote(place)}",
                            headers=auth)).json().get("data") or []
        if not found:
            raise RuntimeError(f"Amadeus has no airport for {place!r}")
        return found[0]["iataCode"]

    params = f"originLocationCode={await iata(origin)}&destinationLocationCode={await iata(dest)}&departureDate={day}&adults={adults}&max=10&currencyCode=INR"
    if ret:
        params += f"&returnDate={ret}"
    offers = (await http(f"https://test.api.amadeus.com/v2/shopping/flight-offers?{params}", headers=auth)).json().get("data") or []
    lines = []
    for o in offers:
        segs = o["itineraries"][0]["segments"]
        nums = "/".join(f"{s['carrierCode']}{s['number']}" for s in segs)
        dep, arr = segs[0]["departure"], segs[-1]["arrival"]
        lines.append(f"{nums} · {dep['iataCode']} {dep['at'][11:16]} → {arr['iataCode']} {arr['at'][11:16]} · "
                     f"{len(segs) - 1} stop{'s' if len(segs) > 2 else ''} · ₹{float(o['price']['grandTotal']):,.0f}")
    if not lines:
        raise RuntimeError("Amadeus test environment has no offers for that route and date")
    return "\n".join(lines[:8]) + "\n(Amadeus test environment, prices in INR)"


async def flights(query: str) -> str:
    """"BLR to DEL 2026-12-20", "Bangalore to Goa next friday", optionally "return 2026-12-27"
    and "2 adults" (one way unless a return is given). A flight number ("6E 2131", "AI101 status")
    gives its live status."""
    code = re.search(r"\b([A-Z0-9]{2}) ?(\d{1,4})\b", query) or re.search(r"\b([a-z0-9]{2}) ?(\d{1,4})\b", query)
    if code and not re.search(r"[A-Za-z]", code.group(1)) and not re.search(r"flight|status", query, re.IGNORECASE):
        code = None  # "2026" in a date is not an airline code
    if code and " to " not in query.lower():
        return await _flight_status(code.group(1).upper() + code.group(2))
    route = re.search(r"(?:flights?\s+)?(?:from\s+)?(.+?)\s+to\s+(.+)$", query.strip(), re.IGNORECASE)
    if not route:
        raise ValueError('Give a route, e.g. "BLR to DEL 2026-12-20" or "Bangalore to Goa next friday" (optional '
                         '"return 2026-12-27", "2 adults"), or a flight number such as "6E 2131" for its status.')
    origin = re.sub(r"^(flights?\s+)?(from\s+)?", "", route.group(1).strip(), flags=re.IGNORECASE)
    dest = ""
    for token in route.group(2).split():
        if _FLIGHT_STOP.match(token):
            break
        dest += " " + token
    dest = dest.strip()
    rest = route.group(2)[len(dest):].strip() if dest else ""
    returning = re.search(r"return\w*\s+(.+)", rest, re.IGNORECASE)
    day, ret = _date_in(rest[:returning.start()] if returning else rest), _date_in(returning.group(1)) if returning else None
    adults = int(m.group(1)) if (m := re.search(r"(\d+)\s+adults?", rest, re.IGNORECASE)) else 1
    if not day:
        raise ValueError('Give a departure date, e.g. "BLR to DEL 2026-12-20" or "Bangalore to Goa next friday".')
    head = (f"{origin} → {dest}, {day}" + (f" to {ret}" if ret else "")
            + f", {adults} adult{'s' if adults > 1 else ''}, {'round trip, prices are totals' if ret else 'one way'}")
    q = (f"{'round trip' if ret else 'one way'} flights from {origin} to {dest} on {day}"
         + (f" returning {ret}" if ret else "") + (f" for {adults} adults" if adults > 1 else ""))
    url = f"https://www.google.com/travel/flights?q={quote(q)}&hl=en&curr=INR"
    why = []
    try:
        page = (await http(url, timeout=30)).text
        title = re.search(r"<title>(.*?)</title>", page, re.DOTALL)
        if not title or "Google Flights" not in title.group(1):
            raise RuntimeError(f"Google Flights did not answer ({title.group(1).strip()[:60] if title else 'no title'})")
        return head + "\n" + _format_options(_flight_options(page)) + "\n(Google Flights, prices in INR, times local)"
    except Exception as e:  # noqa: BLE001 - each source is optional; the next one gets a turn
        why.append(f"Google Flights: {e}")
    if os.environ.get("AMADEUS_CLIENT_ID") and os.environ.get("AMADEUS_CLIENT_SECRET"):
        try:
            return head + "\n" + await _amadeus_flights(origin, dest, day, ret, adults)
        except Exception as e:  # noqa: BLE001
            why.append(f"Amadeus: {e}")
    try:
        import chrome
        _, html, scripts = await chrome.render(url, settle=3, js="[...document.scripts].map(s => s.textContent).join('\\n')")
        return (head + "\n" + _format_options(_flight_options(scripts or html))
                + "\n(Google Flights via the agent Chrome, prices in INR, times local)")
    except Exception as e:  # noqa: BLE001 - each source is optional; the next one gets a turn
        why.append(f"Chrome: {e}")
    raise RuntimeError("; ".join(why))


# ---------------------------------------------------------------- sports

ESPN = "https://site.api.espn.com/apis/site/v2/sports"
# league name -> ESPN sport and league slug
ESPN_LEAGUES = {"premier league": ("soccer", "eng.1"), "epl": ("soccer", "eng.1"), "la liga": ("soccer", "esp.1"),
                "champions league": ("soccer", "uefa.champions"), "serie a": ("soccer", "ita.1"), "bundesliga": ("soccer", "ger.1"),
                "ligue 1": ("soccer", "fra.1"), "indian super league": ("soccer", "ind.1"), "isl": ("soccer", "ind.1"),
                "mls": ("soccer", "usa.1"), "fa cup": ("soccer", "eng.fa"), "europa league": ("soccer", "uefa.europa"),
                "world cup": ("soccer", "fifa.world"), "euro": ("soccer", "uefa.euro"), "copa america": ("soccer", "copa.america"),
                "nba": ("basketball", "nba"), "nfl": ("football", "nfl"), "f1": ("racing", "f1"), "formula 1": ("racing", "f1")}
_CRICKET = {"india": "india", "australia": "australia", "england": "england", "pakistan": "pakistan", "sri lanka": "sri lanka",
            "bangladesh": "bangladesh", "new zealand": "new zealand", "south africa": "south africa", "west indies": "west indies",
            "afghanistan": "afghanistan", "zimbabwe": "zimbabwe", "ireland": "ireland", "ipl": "indian premier league",
            "wpl": "women's premier league", "aus": "australia", "eng": "england", "nz": "new zealand", "sa": "south africa",
            "wi": "west indies", "pak": "pakistan", "sl": "sri lanka", "ban": "bangladesh", "afg": "afghanistan", "ind": "india"}
_IST = 19800  # seconds: Cricbuzz and Jolpica times are shown in IST, like the rest of this file's India defaults


def _ist(epoch_ms_or_s: float, scale: float = 1) -> str:
    return time.strftime("%a %d %b %H:%M", time.gmtime(epoch_ms_or_s / scale + _IST)) + " IST"


async def _cricbuzz(path: str) -> str:
    """A Cricbuzz page with its Next.js data payload decoded and joined: the JSON the page renders from."""
    page = (await http("https://www.cricbuzz.com" + path, timeout=25)).text
    chunks = []
    for m in re.finditer(r'self\.__next_f\.push\(\[1,("(?:[^"\\]|\\.)*")\]\)', page):
        try:
            chunks.append(json.loads(m.group(1)))
        except ValueError:
            pass
    return "".join(chunks)


def _innings(team_score: dict | None) -> str:
    if not team_score:
        return "-"
    inns = [team_score[k] for k in sorted(team_score)]
    parts = [f"{i['runs']}" + (f"/{i['wickets']}" if i["wickets"] < 10 else "") + ("d" if i.get("isDeclared") else "") for i in inns]
    return " & ".join(parts) + (f" ({inns[-1]['overs']})" if len(inns) == 1 else "")


def _match_line(m: dict) -> str:
    info, score = m["matchInfo"], m.get("matchScore") or {}
    t1, t2 = info["team1"]["teamSName"], info["team2"]["teamSName"]
    where = (info.get("venueInfo") or {}).get("city", "")
    if info["state"] in ("Upcoming", "Preview"):
        return f"{info['matchDesc']}: {t1} v {t2} · {_ist(int(info['startDate']), 1000)} · {where}"
    return (f"{info['matchDesc']}: {t1} {_innings(score.get('team1Score'))} v {t2} {_innings(score.get('team2Score'))} · "
            f"{info['status']} · {where}")


_cb_series: tuple[float, list] | None = None


async def _cricbuzz_series() -> list[dict]:
    """Cricbuzz's index of coming series (id, name, startDt, endDt), cached for an hour."""
    global _cb_series
    if not _cb_series or time.time() - _cb_series[0] > 3600:
        groups = _keyed(await _cricbuzz("/cricket-schedule/series/all"), "seriesScheduleData") or []
        _cb_series = (time.time(), [dict(s) for g in groups for s in g["series"]])
    return _cb_series[1]


async def _cricket(query: str) -> str:
    words = re.sub(r"\b(cricket|score|scores|live|today|match|matches|schedule|fixtures|table|standings|points|next)\b", "", query.lower())
    tokens = [_CRICKET.get(t, t) for t in re.findall(r"[a-z']+|\d{4}", words) if t not in ("vs", "v", "versus", "and", "at")]
    tokens = [t for t in tokens if t not in ("vs", "v", "versus", "and", "at")]
    now = time.time() * 1000
    hits = [s for s in await _cricbuzz_series() if tokens and all(t in s["name"].lower() for t in tokens)]
    if not hits:
        if tokens:
            raise ValueError(f"No coming cricket series matches {query!r} (Cricbuzz lists {len(await _cricbuzz_series())} series; try a team, "
                             "'IPL' or a year).")
        data = await _cricbuzz("/")
        matches = [m["match"] for m in (_keyed(data, "matchesList") or {}).get("matches", [])]
        return ("Today's cricket (Cricbuzz, times IST):\n" + "\n".join(_match_line(m) for m in matches)) if matches else \
            "No cricket matches listed for today (Cricbuzz)."
    s = min(hits, key=lambda s: (0 if int(s["startDt"]) <= now <= int(s["endDt"]) else 1 if int(s["startDt"]) > now else 2,
                                 abs(int(s["startDt"]) - now)))
    slug = re.sub(r"[^a-z0-9]+", "-", s["name"].lower()).strip("-")
    data = await _cricbuzz(f"/cricket-series/{s['id']}/{slug}/matches")
    matches = [m for d in (_keyed(data, "matchesData") or {}).get("matchDetails", []) for m in d["matchDetailsMap"]["match"]]
    lines = [f"{s['name']}: {_ist(int(s['startDt']), 1000)[:11]} to {_ist(int(s['endDt']), 1000)[:11]}"]
    if re.search(r"table|standings|points", query, re.IGNORECASE) or not matches:
        table = _keyed(await _cricbuzz(f"/cricket-series/{s['id']}/{slug}/points-table"), "pointsTable") or []
        for group in table:
            rows = sorted(group["pointsTableInfo"], key=lambda r: -r["points"])
            lines.append(group["groupName"] + ": " + " | ".join(
                f"{r['teamName']} {r['matchesPlayed']}pl {r['matchesWon']}W {r['matchesLost']}L {r['points']}pts NRR {r['nrr']}" for r in rows))
    played = [m for m in matches if m["matchInfo"]["state"] not in ("Upcoming", "Preview")]
    upcoming = [m for m in matches if m["matchInfo"]["state"] in ("Upcoming", "Preview")]
    lines += [_match_line(m) for m in played[-3:]] + [_match_line(m) for m in upcoming[:5]]
    if not matches:
        lines.append("Fixtures not announced yet." + ("" if len(lines) > 1 else f" See cricbuzz.com/cricket-series/{s['id']}"))
    return "\n".join(lines) + "\n(Cricbuzz, times IST)"


def _espn_line(e: dict) -> str:
    comp = e["competitions"][0]
    home = next(c for c in comp["competitors"] if c["homeAway"] == "home")
    away = next(c for c in comp["competitors"] if c["homeAway"] == "away")
    status = e["status"]["type"]
    when = _ist(_epoch(e["date"])) if status["state"] == "pre" else status["shortDetail"]
    teams = f"{away['team']['abbreviation']} @ {home['team']['abbreviation']}" if status["state"] == "pre" else         f"{home['team']['abbreviation']} {home.get('score', '')} - {away.get('score', '')} {away['team']['abbreviation']}"
    return f"{teams} · {when}"


def _epoch(iso: str) -> float:
    return datetime.datetime.fromisoformat(iso).timestamp()


async def _espn(sport: str, league: str, query: str) -> str:
    words = query.lower()
    base = f"{ESPN}/{sport}/{league}"
    if re.search(r"table|standings|points", words):
        data = (await http(f"https://site.api.espn.com/apis/v2/sports/{sport}/{league}/standings")).json()
        lines = []
        for group in data.get("children") or []:
            if len(data["children"]) > 1:
                lines.append(group["name"] + ":")
            for e in group["standings"]["entries"]:
                st = {x["name"]: x.get("displayValue", "") for x in e["stats"]}
                parts = [f"{st[k]} {v}" for k, v in (("rank", ""), ("wins", "W"), ("losses", "L"), ("ties", "D" if sport == "soccer" else "T"), ("points", "pts"), ("winPercent", ""), ("streak", ""), ("gamesPlayed", "pl")) if st.get(k)]
                rank, rest = parts[0] if parts else "", " ".join(parts[1:])
                lines.append(f"{rank}. {e['team']['displayName']} {rest}".replace(" .", ".").strip())
        return "\n".join([data["name"]] + lines) + "\n(ESPN)"
    today = (await http(base + "/scoreboard")).json()
    name = (today.get("leagues") or [{}])[0].get("name") or league
    events = today.get("events") or []
    if not events or re.search(r"fixtures|schedule|upcoming|next", words):
        month = (await http(base + f"/scoreboard?dates={time.strftime('%Y%m')}&limit=500")).json().get("events") or []
        now = time.time()
        upcoming = [e for e in month if _epoch(e["date"]) > now]
        events = upcoming[:6] if re.search(r"fixtures|schedule|upcoming|next", words) else \
            [e for e in month if _epoch(e["date"]) <= now][-4:] + upcoming[:4]
    if not events:
        return f"No {name} games today or later this month (ESPN)."
    return f"{name} (ESPN, times IST):\n" + "\n".join(_espn_line(e) for e in events)


async def _espn_team_match(teams: list[str]) -> str:
    """A club match today, yesterday or tomorrow, across every league ESPN covers."""
    for day in (0, -1, 1):
        events = (await http(f"{ESPN}/soccer/all/scoreboard?dates={time.strftime('%Y%m%d', time.gmtime(time.time() + day * 86400))}")).json().get("events") or []
        found = [e for e in events if all(t in e["name"].lower() for t in teams)]
        if found:
            return "\n".join(f"{e['competitions'][0].get('altGameNote', '')}: {_espn_line(e)}" for e in found) + "\n(ESPN, times IST)"
    raise ValueError("No football match today, yesterday or tomorrow between " + " and ".join(teams) + " (ESPN, all leagues).")


async def _f1(query: str) -> str:
    base = "https://api.jolpi.ca/ergast/f1/current"
    if re.search(r"standing|table|championship", query.lower()):
        drivers = (await http(base + "/driverStandings.json?limit=10", impersonate=None)).json()["MRData"]["StandingsTable"]["StandingsLists"][0]["DriverStandings"]
        teams = (await http(base + "/constructorStandings.json?limit=6", impersonate=None)).json()["MRData"]["StandingsTable"]["StandingsLists"][0]["ConstructorStandings"]
        return ("Drivers: " + ", ".join(f"{d['position']} {d['Driver']['familyName']} {d['points']}" for d in drivers) + "\n"
                "Constructors: " + ", ".join(f"{c['position']} {c['Constructor']['name']} {c['points']}" for c in teams) + "\n(Jolpica-Ergast)")
    nxt = (await http(base + "/next.json", impersonate=None)).json()["MRData"]["RaceTable"]["Races"]
    last = (await http(base + "/last/results.json?limit=5", impersonate=None)).json()["MRData"]["RaceTable"]["Races"][0]
    lines = [f"Last: {last['raceName']} (round {last['round']}, {last['date']}): " + ", ".join(
        f"{r['position']} {r['Driver']['familyName']}" + (f" {r['Time']['time']}" if r.get("Time") else "") for r in last["Results"])]
    if nxt:
        race = nxt[0]
        lines.append(f"Next: round {race['round']}, {race['raceName']} at {race['Circuit']['circuitName']} ({race['Circuit']['Location']['locality']}), "
                     f"{datetime.datetime.fromisoformat(race['date'] + 'T' + race.get('time', '00:00:00Z').replace('Z', '+00:00')).astimezone().strftime('%a %d %b %H:%M %Z')}")
    else:
        champ = (await http(base + "/driverStandings.json?limit=1", impersonate=None)).json()["MRData"]["StandingsTable"]["StandingsLists"][0]["DriverStandings"][0]
        lines.append(f"Season over; champion: {champ['Driver']['givenName']} {champ['Driver']['familyName']} ({champ['points']} pts)")
    return "\n".join(lines) + "\n(Jolpica-Ergast)"


async def sports(query: str) -> str:
    """Cricket ("IPL", "india vs australia", "today"), football ("premier league table", "arsenal vs chelsea"),
    "nba scores", "nfl", "f1 standings"."""
    words = query.lower()
    is_cricket = re.fullmatch(r"(today|live|scores?|schedule|fixtures)?", words.strip()) is not None or re.search(r"\bcricket\b", words) or any(re.search(rf"\b{re.escape(k)}\b", words) for k in _CRICKET)
    league = None if is_cricket else next((v for k, v in sorted(ESPN_LEAGUES.items(), key=lambda x: -len(x[0]))
                                             if re.search(rf"\b{re.escape(k)}\b", words)), None)
    if league:
        sport, slug = league
        return await _f1(query) if sport == "racing" else await _espn(sport, slug, query)
    if is_cricket and not re.search(r"football|soccer|fifa", words):
        return await _cricket(query)
    pair = re.split(r"\s+(?:vs\.?|v|versus)\s+", words)
    if len(pair) == 2:
        return await _espn_team_match([re.sub(r"[^a-z ]", "", p).strip() for p in pair])
    raise ValueError('Give a league (premier league, la liga, champions league, serie a, bundesliga, ligue 1, ISL, NBA, NFL, F1), '
                     'a cricket team or series ("india vs australia", "IPL"), or two football clubs ("arsenal vs chelsea").')


# ---------------------------------------------------------------- weather alerts

# ISO2 -> MeteoAlarm's feed slug (its 39 member services; the list is on feeds.meteoalarm.org)
_METEOALARM = {"AD": "andorra", "AT": "austria", "BE": "belgium", "BA": "bosnia-herzegovina", "BG": "bulgaria",
               "HR": "croatia", "CY": "cyprus", "CZ": "czechia", "DK": "denmark", "EE": "estonia", "FI": "finland",
               "FR": "france", "DE": "germany", "GR": "greece", "HU": "hungary", "IS": "iceland", "IE": "ireland",
               "IL": "israel", "IT": "italy", "LV": "latvia", "LT": "lithuania", "LU": "luxembourg", "MT": "malta",
               "MD": "moldova", "ME": "montenegro", "NL": "netherlands", "NO": "norway", "PL": "poland", "PT": "portugal",
               "MK": "republic-of-north-macedonia", "RO": "romania", "RS": "serbia", "SK": "slovakia", "SI": "slovenia",
               "ES": "spain", "SE": "sweden", "CH": "switzerland", "UA": "ukraine", "GB": "united-kingdom"}
_SEVERITY = {"red": 4, "orange": 3, "yellow": 2, "green": 1}
IMD_WARNINGS = {2: "heavy rain", 3: "heavy snow", 4: "thunderstorms, lightning, squall", 5: "hailstorm", 6: "dust storm",
                7: "dust-raising winds", 8: "strong surface winds", 9: "heat wave", 10: "hot day", 11: "warm night",
                12: "cold wave", 13: "cold day", 14: "ground frost", 15: "fog", 16: "very heavy rain", 17: "extremely heavy rain"}


def _in_ring(lat: float, lon: float, ring: list) -> bool:
    """Ray casting: is (lat, lon) inside one polygon ring ([[lon, lat], ...])?"""
    inside = False
    for i in range(len(ring) - 1):
        (x1, y1), (x2, y2) = ring[i], ring[i + 1]
        if (y1 > lat) != (y2 > lat) and lon < (x2 - x1) * (lat - y1) / (y2 - y1) + x1:
            inside = not inside
    return inside


def _in_geometry(lat: float, lon: float, geom: dict) -> bool:
    polygons = geom["coordinates"] if geom["type"] == "MultiPolygon" else [geom["coordinates"]]
    return any(_in_ring(lat, lon, ring) for poly in polygons for ring in poly)


async def _nws_alerts(lat: float, lon: float, name: str) -> str:
    data = (await http(f"https://api.weather.gov/alerts/active?point={lat:.4f},{lon:.4f}", headers={"User-Agent": _UA},
                       timeout=20)).json()
    feats = data.get("features") or []
    if not feats:
        return f"No active NWS alerts for {name} (api.weather.gov)."
    lines = [f"{len(feats)} active NWS alert{'s' if len(feats) > 1 else ''} for {name}:"]
    for f in feats[:8]:
        p = f["properties"]
        lines.append(f"{p.get('event')} ({p.get('severity')}, {p.get('urgency')}) · {p.get('headline', '')} · "
                     f"until {(p.get('expires') or '?')[:16].replace('T', ' ')} UTC · {p.get('areaDesc', '')[:80]}")
    return "\n".join(lines)


async def _imd_alerts(lat: float, lon: float, name: str) -> str:
    """IMD's district warning map (the GeoServer layer its own site draws), fetched for a small box around the point."""
    box = f"{lat - 0.15:.3f},{lon - 0.15:.3f},{lat + 0.15:.3f},{lon + 0.15:.3f}"  # WFS 1.1.0 bbox is lat,lon
    data = (await http("https://reactjs.imd.gov.in/geoserver/ows?service=WFS&version=1.1.0&request=GetFeature"
                        "&typename=imd:district_warnings_india&srsname=EPSG:4326&outputFormat=application/json&bbox=" + box,
                        timeout=40)).json()
    feats = data.get("features") or []
    hit = next((f for f in feats if _in_geometry(lat, lon, f["geometry"])), feats[0] if feats else None)
    if not hit:
        return f"IMD's district warning map has no district at {name}."
    p = hit["properties"]
    updated = (p.get("updated_at") or "")[:10]
    lines = [f"IMD district warnings for {p['District'].title()} (map updated {updated} UTC), next 5 days:"]
    for day in range(1, 6):
        codes = [int(c) for c in str(p.get(f"Day_{day}") or "1").split(",") if c.strip().isdigit()]
        text = (p.get(f"Day{day}_text") or "").strip()
        what = ", ".join(IMD_WARNINGS[c] for c in codes if c in IMD_WARNINGS) or "no warning"
        lines.append(f"day {day}: {what}" + (f" - {text[:120]}" if text and codes != [1] else ""))
    return "\n".join(lines) + "\n(IMD)"


_feeds: dict[str, tuple[float, str]] = {}


async def _meteoalarm(iso: str, name: str, region: str, country: str) -> str:
    """The country's Atom feed of current warnings (cached 15 minutes: Germany's is 3 MB), entries
    naming the place (or its region) first."""
    if iso not in _feeds or time.time() - _feeds[iso][0] > 900:
        _feeds[iso] = (time.time(), (await http(f"https://feeds.meteoalarm.org/feeds/meteoalarm-legacy-atom-{_METEOALARM[iso]}",
                                                timeout=90)).text)
    feed = _feeds[iso][1]

    def field(entry: str, tag: str) -> str:
        m = re.search(rf"<cap:{tag}>(.*?)</cap:{tag}>", entry, re.DOTALL)
        return htmllib.unescape(m.group(1)).strip() if m else ""

    rows = [(field(e, "areaDesc"), field(e, "event"), field(e, "severity"), field(e, "urgency"), field(e, "expires"))
            for e in re.findall(r"<entry>(.*?)</entry>", feed, re.DOTALL)]
    rows = [r for r in rows if r[4][:16] >= time.strftime("%Y-%m-%dT%H:%M", time.gmtime())]  # the feed keeps expired ones
    names = [n.lower() for n in (name, region) if n]
    mine = [r for r in rows if any(n in r[0].lower() for n in names)]
    if mine:
        lines = [f"{len(mine)} MeteoAlarm warning{'s' if len(mine) > 1 else ''} naming {name} ({country}):"]
    elif rows:
        mine = sorted(rows, key=lambda r: -_SEVERITY.get(r[2].lower(), 0))[:5]
        lines = [f"No MeteoAlarm warning names {name} or {region or 'its region'}; {len(rows)} active in {country}, most severe:"]
    else:
        lines = [f"No active MeteoAlarm warnings in {country}."]
    lines += [f"{sev} {event} ({urg}) · {area[:80]} · until {exp[:16].replace('T', ' ')}" for area, event, sev, urg, exp in mine[:8]]
    return "\n".join(lines) + "\n(MeteoAlarm; areas are matched by name, so local-language district names may be missed)"


async def weather_alerts(query: str) -> str:
    """Active warnings for a place: US (NWS alerts by point), India (IMD district warnings), MeteoAlarm countries
    in Europe. Says so when no source covers the place."""
    p = await _geocode(query)
    if not p:
        return f"No place found for {query!r}."
    name, country = p["name"], p.get("country") or ""
    iso = p.get("country_code") or ""
    if iso == "US":
        return await _nws_alerts(p["latitude"], p["longitude"], name)
    if iso == "IN":
        return await _imd_alerts(p["latitude"], p["longitude"], name)
    if iso in _METEOALARM:
        return await _meteoalarm(iso, name, p.get("admin1", ""), country)
    return (f"No alert source here covers {name}, {country}: Open-Meteo has no warnings. Covered are the US (NWS), "
            f"India (IMD) and the {len(_METEOALARM)} MeteoAlarm countries of Europe.")


# ---------------------------------------------------------------- spotify

_SPOTIFY_URL = re.compile(r"open\.spotify\.com/(?:intl-[a-z]+/)?(track|album|playlist|artist|show|episode)/([A-Za-z0-9]+)")
_spotify_token: tuple[float, str] | None = None


def _hms(ms: int) -> str:
    seconds = int(ms) // 1000
    return f"{seconds // 60}:{seconds % 60:02d}" if seconds < 3600 else f"{seconds // 3600}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"


async def _spotify_get(path: str) -> dict:
    """Spotify Web API with client credentials (SPOTIFY_CLIENT_ID/SECRET): one cached token, then GETs."""
    global _spotify_token
    if not _spotify_token or _spotify_token[0] < time.time():
        auth = base64.b64encode(f"{os.environ['SPOTIFY_CLIENT_ID']}:{os.environ['SPOTIFY_CLIENT_SECRET']}".encode()).decode()
        data = (await http("https://accounts.spotify.com/api/token", form={"grant_type": "client_credentials"},
                           headers={"Authorization": f"Basic {auth}"})).json()
        _spotify_token = (time.time() + data.get("expires_in", 3600) - 60, data["access_token"])
    return (await http("https://api.spotify.com/v1" + path, headers={"Authorization": f"Bearer {_spotify_token[1]}"})).json()


def _spotify_tracks(tracks: list, artist_key: str = "artists", name_key: str = "name") -> list[str]:
    return [f"{t[name_key]} · {', '.join(a['name'] for a in t.get(artist_key, []))} · {_hms(t['duration_ms'])}" for t in tracks]


async def _spotify_embed(kind: str, id_: str) -> dict | None:
    """The public embed player's data: title, subtitle (artist, show or owner), duration and the track list."""
    page = (await http(f"https://open.spotify.com/embed/{kind}/{id_}", timeout=20)).text
    m = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', page, re.DOTALL)
    if not m:
        return None
    return json.loads(m.group(1))["props"]["pageProps"]["state"]["data"]["entity"]


async def _spotify_item(kind: str, id_: str) -> str:
    url = f"https://open.spotify.com/{kind}/{id_}"
    if os.environ.get("SPOTIFY_CLIENT_ID") and os.environ.get("SPOTIFY_CLIENT_SECRET"):
        d = await _spotify_get(f"/{kind}s/{id_}")
        if kind == "track":
            return f"{d['name']} · {', '.join(a['name'] for a in d['artists'])} · {_hms(d['duration_ms'])} · album {d['album']['name']} ({d['album']['release_date']}) · popularity {d['popularity']}/100\n{url}"
        if kind == "album":
            return (f"{d['name']} · {', '.join(a['name'] for a in d['artists'])} · {d['release_date']} · {d['total_tracks']} tracks\n"
                    + "\n".join(_spotify_tracks(d["tracks"]["items"])[:30]) + f"\n{url}")
        if kind == "playlist":
            tracks = [i["track"] for i in d["tracks"]["items"] if i.get("track")]
            return (f"{d['name']} · by {d['owner']['display_name']} · {d['followers']['total']:,} followers · {len(tracks)} tracks\n"
                    + "\n".join(_spotify_tracks(tracks)[:30]) + f"\n{url}")
        if kind == "artist":
            return f"{d['name']} · {d['followers']['total']:,} followers · genres: {', '.join(d['genres']) or '-'} · popularity {d['popularity']}/100\n{url}"
        if kind == "show":
            return f"{d['name']} · {d['publisher']} · {d['total_episodes']} episodes · latest: {d.get('latest_episode', {}).get('name', '-')}\n{url}"
        return f"{d['name']} · {d['show']['name']} · {d['release_date']} · {_hms(d['duration_ms'])}\n{(d.get('description') or '')[:200]}\n{url}"
    if kind == "artist":
        d = (await http(f"https://open.spotify.com/oembed?url={url}")).json()
        return f"{d.get('title', '').replace(' | Spotify', '')} · artist\n{url}"
    e = await _spotify_embed(kind, id_)
    if not e or e.get("title") is None:
        raise RuntimeError(f"Spotify has no {kind} at that URL")
    head = f"{e['title']}" + (f" · {e['subtitle']}" if e.get("subtitle") else "")
    head += f" · {_hms(e['duration'])}" if e.get("duration") else ""
    head += f" · {e['releaseDate']['isoString'][:10]}" if (e.get("releaseDate") or {}).get("isoString") else ""
    head += " · explicit" if e.get("isExplicit") else ""
    tracks = e.get("trackList") or []
    lines = [head] + [f"{t['title']}" + (f" · {t['subtitle']}" if t.get("subtitle") else "") + f" · {_hms(t['duration'])}" for t in tracks[:30]]
    return "\n".join(lines) + f"\n{url}"


async def _spotify_search(query: str) -> str:
    wanted = next((k for k in ("track", "album", "playlist", "artist", "podcast", "show", "episode") if re.search(rf"\b{k}s?\b", query.lower())), None)
    words = re.sub(r"\b(track|album|playlist|artist|podcast|show|episode|song)s?\b", "", query, flags=re.IGNORECASE).strip()
    if os.environ.get("SPOTIFY_CLIENT_ID") and os.environ.get("SPOTIFY_CLIENT_SECRET"):
        types = wanted.rstrip("s") if wanted else "track,album,artist,playlist"
        types = "show" if types == "podcast" else types
        found = await _spotify_get(f"/search?q={quote(words)}&type={types}&limit=5")
        lines = []
        for kind, items in found.items():
            for it in items.get("items", [])[:5]:
                who = ", ".join(a["name"] for a in it.get("artists", [])) or it.get("owner", {}).get("display_name") or it.get("publisher", "") or it.get("show", {}).get("name", "")
                lines.append(f"{kind[:-1]}: {it['name']}" + (f" · {who}" if who else "") + (f" · {_hms(it['duration_ms'])}" if it.get("duration_ms") else "") + f" · {it['external_urls']['spotify']}")
        return "\n".join(lines[:12]) + "\n(Spotify Web API)" if lines else f"Spotify has no {wanted or 'results'} for {words!r}."
    hits = await providers.search_searxng(f"site:open.spotify.com {words}", 12, os.environ, 15)
    seen, lines = set(), []
    for hit in hits:
        m = _SPOTIFY_URL.search(hit["url"])
        if not m or (wanted and m.group(1) != wanted.rstrip("s") and not (wanted == "podcast" and m.group(1) == "show")) or m.group(2) in seen:
            continue
        seen.add(m.group(2))
        kind, id_ = m.group(1), m.group(2)
        try:
            lines.append(" · ".join((await _spotify_item(kind, id_)).splitlines()[0:1]) + f" · {kind} · https://open.spotify.com/{kind}/{id_}")
        except Exception as e:  # noqa: BLE001 - one bad link must not sink the search
            lines.append(f"{hit['title']} · {kind} · {hit['url']} ({e})")
        if len(lines) >= 6:
            break
    if not lines:
        return f"No Spotify {wanted or 'tracks, albums, artists or playlists'} found for {words!r}."
    return "\n".join(lines) + "\n(Spotify links via SearXNG, details from Spotify's embed pages; SPOTIFY_CLIENT_ID/SECRET enable real search)"


async def spotify(query: str) -> str:
    """A Spotify URL (track, album, playlist, artist, show, episode) with its details and track list, or a
    search ("track bohemian rhapsody", "album dark side of the moon", "playlist lofi")."""
    m = _SPOTIFY_URL.search(query)
    if m:
        return await _spotify_item(m.group(1), m.group(2))
    if not query.strip():
        raise ValueError("Give a Spotify URL or something to search for.")
    return await _spotify_search(query)


# ---------------------------------------------------------------- twitch

TWITCH_GQL = "https://gql.twitch.tv/gql"
TWITCH_HEADERS = {"Client-Id": "kimne78kx3ncx6brgo4mv6wki5h1ko"}  # the public web player's client id
_twitch_token: tuple[float, str] | None = None


async def _twitch_gql(query: str, variables: dict) -> dict:
    """Twitch's GraphQL, the way its web player calls it, without a login."""
    data = (await http(TWITCH_GQL, json_body={"query": query, "variables": variables}, headers=TWITCH_HEADERS)).json()
    if data.get("errors"):
        raise RuntimeError(data["errors"][0].get("message", "Twitch GraphQL error"))
    return data["data"]


async def _twitch_helix(path: str) -> dict:
    """The Helix API with an app token (TWITCH_CLIENT_ID/SECRET)."""
    global _twitch_token
    if not _twitch_token or _twitch_token[0] < time.time():
        data = (await http("https://id.twitch.tv/oauth2/token", form={
            "client_id": os.environ["TWITCH_CLIENT_ID"], "client_secret": os.environ["TWITCH_CLIENT_SECRET"],
            "grant_type": "client_credentials"})).json()
        _twitch_token = (time.time() + data.get("expires_in", 3600) - 60, data["access_token"])
    return (await http("https://api.twitch.tv/helix" + path, headers={
        "Client-Id": os.environ["TWITCH_CLIENT_ID"], "Authorization": f"Bearer {_twitch_token[1]}"})).json().get("data") or []


def _has_helix() -> bool:
    return bool(os.environ.get("TWITCH_CLIENT_ID") and os.environ.get("TWITCH_CLIENT_SECRET"))


def _vod_line(v: dict) -> str:
    length = v.get("lengthSeconds")
    duration = f"{length // 3600}h{(length % 3600) // 60:02d}m · " if length else ""
    return f"{v['title'][:70]} · {v['publishedAt'][:10]} · {duration}{v.get('viewCount') or v.get('view_count') or 0:,} views"


async def _twitch_channel(login: str, media: str | None) -> str:
    """A channel's live status, title, game and viewers, or its recent VODs / clips."""
    login = re.sub(r"[^a-z0-9_]", "", login.lower())
    url = f"https://www.twitch.tv/{login}"
    if _has_helix():
        users = await _twitch_helix(f"/users?login={login}")
        if not users:
            raise ValueError(f"Twitch has no channel {login!r}.")
        user = users[0]
        stream = (await _twitch_helix(f"/streams?user_login={login}&first=1")) or [None]
        if stream[0]:
            st = stream[0]
            return (f"{user['display_name']} is LIVE · {st['title']} · {st.get('game_name') or 'no category'} · "
                    f"{st['viewer_count']:,} viewers · started {st['started_at'][:16].replace('T', ' ')} UTC\n{url}")
        head = f"{user['display_name']} is offline · {user.get('description', '')[:120]}"
        if media == "clips":
            rows = await _twitch_helix(f"/clips?broadcaster_id={user['id']}&first=6&sort=views")
            return head + "\n" + "\n".join(f"{c['title'][:70]} · {c['created_at'][:10]} · {c['view_count']:,} views · {c['url']}" for c in rows)
        if media:
            rows = await _twitch_helix(f"/videos?user_id={user['id']}&first=6&sort=time")
            return head + "\n" + "\n".join(_vod_line(v) for v in rows)
        return head + f"\n{url}"
    user = (await _twitch_gql(
        "query($login:String){user(login:$login){id login displayName description profileImageURL(width:70) "
        "stream{id title viewersCount type createdAt game{displayName name boxArtURL} language} followers{totalCount} "
        "videos(first:1){totalCount}}}", {"login": login})).get("user")
    if not user:
        found = (await _twitch_gql("query($q:String!){searchUsers(userQuery:$q){edges{node{id login displayName followers{totalCount} "
                                   "stream{viewersCount title game{displayName}}}}}}", {"q": login})).get("searchUsers", {}).get("edges") or []
        if not found:
            game = await _twitch_game(login)
            return game
        top = found[0]["node"]
        return f"Twitch has no channel {login!r}. Closest: {top['login']} ({top['displayName']}, {top['followers']['totalCount']:,} followers) - try that."
    stream = user.get("stream")
    head = (f"{user['displayName']} ({user['login']}) is LIVE · {stream['title']} · {stream['game']['displayName'] if stream.get('game') else 'no category'}"
            f" · {stream['viewersCount']:,} viewers · {stream.get('language') or ''}" if stream else f"{user['displayName']} ({user['login']}) is offline")
    head += f" · {user['followers']['totalCount']:,} followers"
    if media == "clips":
        head += " · top clips of all time"
        edges = (await _twitch_gql(
            "query($creatorID:ID!,$first:Int!){user(id:$creatorID){clips(first:$first){edges{node{id title viewCount createdAt durationSeconds url "
            "curator{displayName}}}}}}", {"creatorID": user["id"], "first": 6}))["user"]["clips"]["edges"]
        return head + "\n" + "\n".join(f"{e['node']['title'][:70]} · {e['node']['createdAt'][:10]} · {e['node']['viewCount']:,} views · {e['node']['url']}" for e in edges)
    if media:
        edges = (await _twitch_gql(
            "query($channelOwnerID:ID!,$limit:Int!,$broadcastType:BroadcastType!,$sort:VideoSort!){user(id:$channelOwnerID){"
            "videos(first:$limit, type:$broadcastType, sort:$sort){edges{node{id title publishedAt lengthSeconds viewCount game{displayName}}}}}}",
            {"channelOwnerID": user["id"], "limit": 6, "broadcastType": "HIGHLIGHT" if "highlight" in media else "ARCHIVE", "sort": "TIME"}))["user"]["videos"]["edges"]
        lines = [head] + [_vod_line(e["node"]) + f" · https://www.twitch.tv/videos/{e['node']['id']}" for e in edges]
        return "\n".join(lines) if lines else head + f"\nNo recent {'highlights' if 'highlight' in media else 'VODs'}.\n{url}"
    return head + (f"\n{user['description'][:120]}" if user.get("description") else "") + f"\n{url}"


async def _twitch_game(name: str) -> str:
    """The top live streams for a game ("streams just chatting")."""
    if _has_helix():
        games = await _twitch_helix(f"/games?name={quote(name)}")
        if not games:
            raise ValueError(f"Twitch has no game or category named {name!r}.")
        rows = await _twitch_helix(f"/streams?game_id={games[0]['id']}&first=8")
        lines = [f"{s['user_name']} · {s['title'][:70]} · {s['viewer_count']:,} viewers · {s.get('language', '')} · https://www.twitch.tv/{s['user_login']}" for s in rows]
        return f"Top live streams in {games[0]['name']} ({len(rows)} shown, Helix):\n" + "\n".join(lines) if lines else f"Nobody is streaming {games[0]['name']} live now."
    data = await _twitch_gql("query($name:String!,$limit:Int!){game(name:$name){id displayName viewersCount streams(first:$limit){edges{node{id "
                             "title viewersCount broadcaster{id login displayName language}}}}}}", {"name": name, "limit": 8})
    game = data.get("game")
    if not game:
        edges = (await _twitch_gql("query($q:String!){searchStreams(userQuery:$q){edges{node{title viewersCount broadcaster{login displayName} "
                                   "game{displayName name}}}}}", {"q": name})).get("searchStreams", {}).get("edges") or []
        if not edges:
            raise ValueError(f"Twitch has no game or category named {name!r} and no live stream matches it.")
        return await _twitch_game(edges[0]["node"]["game"]["name"])
    edges = game["streams"]["edges"]
    lines = [f"{e['node']['broadcaster']['displayName']} · {e['node']['title'][:70]} · {e['node']['viewersCount']:,} viewers · "
             f"{e['node']['broadcaster'].get('language', '')} · https://www.twitch.tv/{e['node']['broadcaster']['login']}" for e in edges]
    return (f"Top live streams in {game['displayName']} · {game['viewersCount']:,} watching now:\n" + "\n".join(lines)) if lines else \
        f"Nobody is streaming {game['displayName']} live now (Twitch)."


async def twitch(query: str) -> str:
    """A channel ("lck": live status, title, game, viewers), its "videos" or "clips" ("lck clips"), or the top
    live streams for a game ("streams just chatting", "top league of legends")."""
    words = query.lower().strip()
    media = next((k for k in ("highlights", "clips", "vod", "vods", "videos") if re.search(rf"\b{k}\b", words)), None)
    game_mode = bool(re.search(r"\b(game|games|streams?|top|directory|playing)\b", words))
    m = re.search(r"twitch\.tv/([a-z0-9_]+)", words)
    name = re.sub(r"\b(vods?|videos?|clips?|highlights?|streams?|top|game|games|directory|playing|for|live|status|of|channel|twitch)\b", "", words).strip(" :@-")
    name = re.sub(r"https?://(www\.)?twitch\.tv/[a-z0-9_]+", "", name).strip()
    if game_mode and name:
        return await _twitch_game(name)
    if not name:
        raise ValueError('Give a channel ("lck"), its "videos" or "clips", or a game ("top streams for just chatting").')
    return await _twitch_channel(m.group(1) if m else name, media)


KINDS = {"stock": stock, "currency": currency, "crypto": crypto, "weather": weather, "economy": economy, "flights": flights,
         "sports": sports, "weather_alerts": weather_alerts, "spotify": spotify, "twitch": twitch}
