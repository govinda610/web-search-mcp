"""Live numbers from keyless APIs: stock quotes (Yahoo Finance, NSE/BSE included), currency
rates (Frankfurter, ECB data), crypto prices (CoinGecko), weather (Open-Meteo) and economic
indicators (World Bank, FRED)."""
import os
import re
import time
from urllib.parse import quote

import httpx

from media import http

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


async def weather(query: str) -> str:
    places = (await http(f"https://geocoding-api.open-meteo.com/v1/search?name={quote(query)}&count=1")).json()
    if not places.get("results"):
        return f"No place found for {query!r}."
    p = places["results"][0]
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


async def _wb_country_codes() -> dict[str, str]:
    """World Bank's own country/aggregate list, name -> id, fetched once and cached."""
    global _wb_countries
    if _wb_countries is None:
        data = (await http("https://api.worldbank.org/v2/country?format=json&per_page=400")).json()
        _wb_countries = {c["name"].lower(): c["id"] for c in data[1]}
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
    meta = (await http("https://www.imf.org/external/datamapper/api/v1/indicators")).json()["indicators"][code]
    values = (await http(f"https://www.imf.org/external/datamapper/api/v1/{code}/{iso}")).json()["values"][code]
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
        data = (await http(f"https://api.worldbank.org/v2/country/{code_id}/indicator/{indicator}"
                           "?format=json&per_page=20")).json()
        points = [p for p in data[1] if p.get("value") is not None][:8] if len(data) > 1 else []
        if not points:
            return f"No World Bank data for {country.title()} / {indicator}."
        lines = [f"{points[0]['country']['value']}: {points[0]['indicator']['value']}"]
        for p in reversed(points):
            lines.append(f"{p['date']}: {p['value']:,.2f}")
        return "\n".join(lines) + "\n(World Bank)"
    return await _fred(query)


KINDS = {"stock": stock, "currency": currency, "crypto": crypto, "weather": weather, "economy": economy}
