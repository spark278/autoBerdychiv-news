"""Ready-made parsers for scheduled reports. A parser reads a known address and returns named values, which go into
the owner's text by placeholders like {a95}. The numbers don't pass through an AI, so they stay exact.
A report may use several parsers at once, so the names of values must differ between parsers.

To add a parser: write a function from the page or the API answer to its values and describe it in PARSERS.
"""
import json
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from statistics import fmean
from typing import Awaitable, Callable

from lxml import html
from sqlalchemy import select

from app.db import Session
from app.models import FuelPrice
from app.pipeline.scheduling import to_local, utcnow

Reader = Callable[[str], Awaitable[str]]

MIN_PRICE, MAX_PRICE = 20, 300  # a wider number is a misread value, and it would spoil the average
MIN_NETWORKS = 3  # fewer rows mean the table has changed, not that the stations have closed
STALE_DAYS = 3  # the table isn't updated at weekends, so Friday's numbers must survive until Monday morning
MISSING = "—"

FUELS = {"a95": "А-95", "a95_plus": "А-95 преміум", "a92": "А-92", "diesel": "дизель", "gas": "газ"}
NETWORKS = {
    "okko": "ОККО", "wog": "WOG", "upg": "UPG", "brsm": "БРСМ-Нафта", "amic": "AMIC", "marshal": "Marshal",
    "factor": "Фактор", "ukrnafta": "Укрнафта",
}
TV_NAMES = {"UKRNAFTA": "Укрнафта"}  # how the table spells a network, where it differs from NETWORKS
BY_NETWORK = ("a95", "diesel", "gas")  # the rest would only clutter the list of values
WEEK_SUMMARY = {"a95": "А-95", "diesel": "дизель", "gas": "газ"}
HISTORY_DAYS = 21  # how far back a comparison may look: the table skips weekends and holidays
QUIET = "quiet"  # a value that says there's nothing worth a post of its own

FUEL_URL = "https://24tv.ua/fuel/?city=zhytomyrska"
FUEL_COLUMNS = ("a95_plus", "a95", "a92", "diesel", "gas")
FUEL_HEADER = "Оператор А 95 + А 95 А 92 ДП Газ"


class ParserError(Exception):
    """The data doesn't look as expected. The message is shown to the user as is."""


def _money(value: float) -> str:
    return f"{value:.2f}".replace(".", ",")


def _plain(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("\xad", "")).strip()


def _price(text: str) -> float | None:
    try:
        price = float(_plain(text))
    except ValueError:
        return None
    return price if MIN_PRICE <= price <= MAX_PRICE else None


def _fuel_table(page: str, today: date) -> tuple[date, dict[str, dict[str, float]]]:
    """The table of operators of the oblast, and the date it was updated: the page's own heading shows today's."""
    tree = html.fromstring(page)
    text = _plain(tree.text_content())
    updated = re.search(r"Оновлено:\s*(\d\d)\.(\d\d)\.(\d{4})", text)
    if updated is None or FUEL_HEADER not in text or "Вартість пального в Україні Житомирська" not in text:
        raise ParserError("таблиця цін змінилась, схоже, сайт оновили")
    day = date(int(updated[3]), int(updated[2]), int(updated[1]))
    if today - day > timedelta(days=STALE_DAYS):
        raise ParserError(f"таблиця цін застаріла, останнє оновлення {day:%d.%m.%Y}")
    networks = {}
    for row in tree.xpath("//a[contains(@style, 'grid-template-columns')]"):
        name = _plain(row.xpath("string(.//img/@alt)"))
        cells = row.xpath("./div[position() > 1]")
        if name and len(cells) == len(FUEL_COLUMNS):
            prices = {fuel: _price(cell.text_content()) for fuel, cell in zip(FUEL_COLUMNS, cells)}
            networks[TV_NAMES.get(name, name)] = {fuel: price for fuel, price in prices.items() if price is not None}
    return day, networks


def parse_fuel(page: str, today: date | None = None) -> dict[str, str]:
    """Each network counts once: the table gives one price per network, not per station."""
    day, networks = _fuel_table(page, today or to_local(utcnow()).date())
    if sum("a95" in prices and "diesel" in prices for prices in networks.values()) < MIN_NETWORKS:
        raise ParserError("у таблиці цін замало мереж, схоже, сайт оновили")
    values = {"date": f"{day:%d.%m.%Y}", "networks": str(len(networks)), "network_names": ", ".join(networks)}
    for fuel in FUELS:
        prices = [(row[fuel], name) for name, row in networks.items() if fuel in row]
        if prices:
            cheapest, where = min(prices)
            values[fuel] = _money(fmean(price for price, _ in prices))
            values[f"{fuel}_min"], values[f"{fuel}_min_net"] = _money(cheapest), where
        else:
            values[fuel] = values[f"{fuel}_min"] = values[f"{fuel}_min_net"] = MISSING
    for fuel in BY_NETWORK:
        for key, name in NETWORKS.items():
            price = networks.get(name, {}).get(fuel)
            values[f"{fuel}_{key}"] = _money(price) if price is not None else MISSING
    return values


def _move(now: float, before: float | None) -> str:
    """Dearer is the bad news: red up, green down. Unicode has no coloured arrows, so a circle carries the colour."""
    change = round(now - before, 2) if before is not None else 0
    if not change:
        return ""  # a price that stayed the same says nothing, so its line stays clean
    return f"🔴↑ +{_money(change)}" if change > 0 else f"🟢↓ -{_money(-change)}"


async def add_dynamics(values: dict[str, str]) -> dict[str, str]:
    """Remembers today's averages and compares them with the previous table and with a week ago."""
    day = datetime.strptime(values["date"], "%d.%m.%Y").date()
    prices = {fuel: float(values[fuel].replace(",", ".")) for fuel in FUELS if values[fuel] != MISSING}
    async with Session() as s:
        for fuel, price in prices.items():
            await s.merge(FuelPrice(day=day, fuel=fuel, price=price))
        rows = (await s.scalars(
            select(FuelPrice).where(FuelPrice.day < day, FuelPrice.day >= day - timedelta(days=HISTORY_DAYS))
        )).all()
        await s.commit()
    history = {(row.day, row.fuel): row.price for row in rows}
    days = sorted({row.day for row in rows})
    previous = days[-1] if days else None
    week_ago = next((d for d in reversed(days) if d <= day - timedelta(days=7)), None)
    for fuel in FUELS:
        now = prices.get(fuel)
        values[f"{fuel}_day"] = _move(now, history.get((previous, fuel))) if now is not None else ""
        values[f"{fuel}_week"] = _move(now, history.get((week_ago, fuel))) if now is not None else ""
    week = [f"{label} {values[f'{fuel}_week']}" for fuel, label in WEEK_SUMMARY.items() if values[f"{fuel}_week"]]
    values["week_summary"] = "📊 За тиждень: " + " · ".join(week) if week else ""
    return values


async def collect_fuel(read: Reader) -> dict[str, str]:
    return await add_dynamics(parse_fuel(await read(FUEL_URL)))


FUEL_FIELDS = {"date": "Дата цін", "networks": "Скільки мереж", "network_names": "Назви мереж"}
FUEL_FIELDS |= {fuel: f"{label}, середня" for fuel, label in FUELS.items()}
FUEL_FIELDS |= {f"{fuel}_day": f"{label}, зміна зі стрілкою" for fuel, label in FUELS.items()}
FUEL_FIELDS |= {f"{fuel}_week": f"{label}, за тиждень" for fuel, label in FUELS.items()}
FUEL_FIELDS["week_summary"] = "Підсумок за тиждень"
FUEL_FIELDS |= {f"{fuel}_min": f"{label}, найдешевше" for fuel, label in FUELS.items()}
FUEL_FIELDS |= {f"{fuel}_min_net": f"{label}, де найдешевше" for fuel, label in FUELS.items()}
FUEL_FIELDS |= {f"{fuel}_{key}": f"{FUELS[fuel]}, {name}" for fuel in BY_NETWORK for key, name in NETWORKS.items()}

FUEL_TEMPLATE = """<b>⛽ Ціни на пальне на Житомирщині</b>
Станом на {date} · <a href="https://24tv.ua/fuel/?city=zhytomyrska">24 Канал</a>

• А-95: <b>{a95} грн</b> {a95_day}
• А-95 преміум: <b>{a95_plus} грн</b> {a95_plus_day}
• А-92: <b>{a92} грн</b> {a92_day}
• Дизель: <b>{diesel} грн</b> {diesel_day}
• Газ: <b>{gas} грн</b> {gas_day}

{week_summary}"""

RATES = {"usd": "USD", "eur": "EUR", "pln": "PLN"}
RATE_FIELDS = {"rates_date": "Дата курсу", "usd": "Долар", "eur": "Євро", "pln": "Злотий"}
RATES_TEMPLATE = """<b>💵 Курс НБУ на {rates_date}</b>
Долар: {usd} грн
Євро: {eur} грн
Злотий: {pln} грн"""


def parse_rates(page: str) -> dict[str, str]:
    try:
        rows = {row["cc"]: row for row in json.loads(page)}
        values = {name: _money(float(rows[code]["rate"])) for name, code in RATES.items()}
        values["rates_date"] = rows["USD"]["exchangedate"]
    except (ValueError, TypeError, KeyError) as e:
        raise ParserError("НБУ відповів не так, як очікувалось") from e
    return values


WEATHER_KINDS = (  # WMO weather codes: the last code of a group and its name
    (0, "ясно"), (2, "мінлива хмарність"), (3, "хмарно"), (48, "туман"), (57, "мряка"), (67, "дощ"),
    (77, "сніг"), (82, "злива"), (86, "снігопад"), (99, "гроза"),
)
WEATHER_FIELDS = {
    "weather_date": "Дата погоди", "weather": "Погода словами", "temp_min": "Температура, мінімум",
    "temp_max": "Температура, максимум", "rain_chance": "Ймовірність опадів", "wind": "Вітер",
}
WEATHER_TEMPLATE = """<b>🌤 Погода в Бердичеві на {weather_date}</b>
{weather}, від {temp_min}° до {temp_max}°
Ймовірність опадів: {rain_chance}%
Вітер: до {wind} км/год"""


def _degrees(value: float) -> str:
    rounded = round(value)
    return f"+{rounded}" if rounded > 0 else str(rounded)


def parse_weather(page: str) -> dict[str, str]:
    try:
        daily = json.loads(page)["daily"]
        code = int(daily["weather_code"][0])
        return {
            "weather_date": f"{date.fromisoformat(daily['time'][0]):%d.%m.%Y}",
            "weather": next(name for last, name in WEATHER_KINDS if code <= last).capitalize(),
            "temp_min": _degrees(float(daily["temperature_2m_min"][0])),
            "temp_max": _degrees(float(daily["temperature_2m_max"][0])),
            "rain_chance": str(int(daily["precipitation_probability_max"][0])),
            "wind": str(round(float(daily["wind_speed_10m_max"][0]))),
        }
    except (ValueError, TypeError, KeyError, IndexError, StopIteration) as e:
        raise ParserError("сервіс погоди відповів не так, як очікувалось") from e


DRIVERS_URL = (
    "https://api.open-meteo.com/v1/forecast?latitude=49.90&longitude=28.60"
    "&hourly=temperature_2m,precipitation,weather_code,wind_gusts_10m,visibility"
    "&timezone=Europe%2FKyiv&forecast_days=1"
)
ICE_AT = 1  # a road freezes before the air at two metres does
GUSTS_FROM = 60
HEAVY_RAIN_FROM = 4  # mm an hour
POOR_VISIBILITY = 1000  # metres
SNOW = (71, 73, 75, 77, 85, 86)
FREEZING = (56, 57, 66, 67)
DRIVERS_FIELDS = {
    "drive_date": "Дата прогнозу", "drive_min": "Мінімум на дорозі", "drive_max": "Максимум на дорозі",
    "road_risks": "Ризики на дорозі",
}
DRIVERS_TEMPLATE = """<b>🚗 Обережно на дорозі, Бердичів</b>
{drive_date}, від {drive_min}° до {drive_max}°

{road_risks}"""


def _road_risks(hours: list[dict], wet_before: bool) -> list[str]:
    """Each danger once, with the hour it starts. `wet_before`: rain earlier today, which can still freeze."""
    def first(condition, line):
        found = next((hour for hour in hours if condition(hour)), None)
        return [line(found)] if found else []

    at = lambda hour: f"з {hour['time']:%H}:00"  # noqa: E731
    risks = first(
        lambda h: h["code"] in FREEZING or (h["rain"] > 0 and h["temp"] <= ICE_AT and h["code"] not in SNOW),
        lambda h: f"🧊 Ожеледиця {at(h)}: опади при {_degrees(h['temp'])}°",
    )
    risks += first(lambda h: h["code"] in SNOW, lambda h: f"❄️ Сніг {at(h)}: слизька дорога")
    if not risks:
        wet = wet_before
        for hour in hours:
            if wet and hour["temp"] <= 0:
                risks.append(f"🧊 Мокра дорога може підмерзнути {at(hour)}")
                break
            wet = wet or hour["rain"] > 0
    risks += first(
        lambda h: h["code"] in (45, 48) or h["visibility"] < POOR_VISIBILITY,
        lambda h: f"🌫 Туман {at(h)}: видимість до {round(min(x['visibility'] for x in hours), -1):.0f} м",
    )
    risks += first(lambda h: h["rain"] >= HEAVY_RAIN_FROM, lambda h: f"🌧 Сильний дощ {at(h)}")
    risks += first(lambda h: h["code"] >= 95, lambda h: f"⛈ Гроза {at(h)}")
    risks += first(
        lambda h: h["gust"] >= GUSTS_FROM,
        lambda h: f"💨 Пориви вітру {at(h)}: до {round(max(x['gust'] for x in hours))} км/год",
    )
    return risks


def parse_drivers(page: str, now: datetime | None = None) -> dict[str, str]:
    """Only the hours ahead count: a morning post shouldn't warn about the night that has passed."""
    now = now or to_local(utcnow()).replace(tzinfo=None)
    try:
        hourly = json.loads(page)["hourly"]
        rows = [
            {"time": datetime.fromisoformat(time), "temp": float(temp), "rain": float(rain), "code": int(code),
             "gust": float(gust), "visibility": float(visibility)}
            for time, temp, rain, code, gust, visibility in zip(
                hourly["time"], hourly["temperature_2m"], hourly["precipitation"], hourly["weather_code"],
                hourly["wind_gusts_10m"], hourly["visibility"], strict=True,
            )
        ]
    except (ValueError, TypeError, KeyError) as e:
        raise ParserError("сервіс погоди відповів не так, як очікувалось") from e
    hours = [hour for hour in rows if hour["time"] >= now.replace(minute=0, second=0, microsecond=0)]
    if not hours:
        raise ParserError("у прогнозі немає годин наперед")
    wet_before = any(hour["rain"] > 0 for hour in rows if hour not in hours)
    risks = _road_risks(hours, wet_before)
    return {
        "drive_date": f"{hours[0]['time']:%d.%m.%Y}",
        "drive_min": _degrees(min(hour["temp"] for hour in hours)),
        "drive_max": _degrees(max(hour["temp"] for hour in hours)),
        "road_risks": "\n".join(risks) or "Небезпечних умов на дорозі не очікується",
        QUIET: "" if risks else "1",
    }


def _one_page(url: str, parse: Callable[[str], dict[str, str]]) -> Callable[[Reader], Awaitable[dict[str, str]]]:
    async def collect(read: Reader) -> dict[str, str]:
        return parse(await read(url))
    return collect


@dataclass(frozen=True)
class Parser:
    label: str
    description: str
    url: str  # where a post links to
    fields: dict[str, str]
    template: str
    collect: Callable[[Reader], Awaitable[dict[str, str]]]


WEATHER_URL = (
    "https://api.open-meteo.com/v1/forecast?latitude=49.90&longitude=28.60&daily=weather_code,temperature_2m_max,"
    "temperature_2m_min,precipitation_probability_max,wind_speed_10m_max&timezone=Europe%2FKyiv&forecast_days=1"
)
RATES_URL = "https://bank.gov.ua/NBUStatService/v1/statdirectory/exchange?json"

PARSERS = {
    "fuel_zhytomyr": Parser(
        "Ціни на пальне: Житомирщина",
        "Ціни всіх мереж АЗС області з таблиці 24 Каналу: середня на кожне пальне, зміна стрілочками, найдешевша мережа.",
        FUEL_URL, FUEL_FIELDS, FUEL_TEMPLATE, collect_fuel,
    ),
    "nbu_rates": Parser(
        "Курс НБУ",
        "Офіційний курс долара, євро й злотого від Національного банку.",
        RATES_URL, RATE_FIELDS, RATES_TEMPLATE, _one_page(RATES_URL, parse_rates),
    ),
    "drivers_berdychiv": Parser(
        "Погода для водіїв: Бердичів",
        "Ожеледиця, сніг, туман, злива, сильний вітер на годинах наперед. Без ризиків окремий пост не виходить.",
        DRIVERS_URL, DRIVERS_FIELDS, DRIVERS_TEMPLATE, _one_page(DRIVERS_URL, parse_drivers),
    ),
    "weather_berdychiv": Parser(
        "Погода: Бердичів",
        "Прогноз на сьогодні: температура, опади, вітер. Дані Open-Meteo.",
        WEATHER_URL, WEATHER_FIELDS, WEATHER_TEMPLATE, _one_page(WEATHER_URL, parse_weather),
    ),
}


def placeholders(text: str) -> set[str]:
    return set(re.findall(r"\{(\w+)\}", text))


def fill(text: str, values: dict[str, str]) -> str:
    """A plain replacement rather than str.format: the text is written by a user, and may contain other braces."""
    filled = re.sub(r"\{(\w+)\}", lambda m: html_escape(values.get(m[1], m[0])), text)
    return re.sub(r"\n{3,}", "\n\n", filled).strip()  # a value may be empty, like the week before there is a week


def html_escape(value: str) -> str:
    return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
