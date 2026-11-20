// The same parsers as app/pipeline/parsers.py, for the Cloudflare copy of the report. They must give the same values,
// so the numbers in a post don't depend on where it was made: Python's rounding and averaging are copied on purpose.

const MIN_PRICE = 20, MAX_PRICE = 300; // a wider number is a misread value, and it would spoil the average
const MIN_NETWORKS = 3; // fewer rows mean the table has changed, not that the stations have closed
const STALE_DAYS = 3; // the table isn't updated at weekends, so Friday's numbers must survive until Monday morning
const HISTORY_DAYS = 21; // how far back a comparison may look: the table skips weekends and holidays
const KEEP_DAYS = 60; // older prices are dropped from storage
export const MISSING = "—";
export const QUIET = "quiet"; // a value that says there's nothing worth a post of its own

const FUELS = { a95: "А-95", a95_plus: "А-95 преміум", a92: "А-92", diesel: "дизель", gas: "газ" };
const NETWORKS = {
  okko: "ОККО", wog: "WOG", upg: "UPG", brsm: "БРСМ-Нафта", amic: "AMIC", marshal: "Marshal",
  factor: "Фактор", ukrnafta: "Укрнафта",
};
const TV_NAMES = { UKRNAFTA: "Укрнафта" }; // how the table spells a network, where it differs from NETWORKS
const BY_NETWORK = ["a95", "diesel", "gas"];
const WEEK_SUMMARY = { a95: "А-95", diesel: "дизель", gas: "газ" };

export const FUEL_URL = "https://24tv.ua/fuel/?city=zhytomyrska";
const FUEL_COLUMNS = ["a95_plus", "a95", "a92", "diesel", "gas"];
const FUEL_HEADER = "Оператор А 95 + А 95 А 92 ДП Газ";

export const WEATHER_URL =
  "https://api.open-meteo.com/v1/forecast?latitude=49.90&longitude=28.60&daily=weather_code,temperature_2m_max," +
  "temperature_2m_min,precipitation_probability_max,wind_speed_10m_max&timezone=Europe%2FKyiv&forecast_days=1";
export const DRIVERS_URL =
  "https://api.open-meteo.com/v1/forecast?latitude=49.90&longitude=28.60" +
  "&hourly=temperature_2m,precipitation,weather_code,wind_gusts_10m,visibility" +
  "&timezone=Europe%2FKyiv&forecast_days=1";

/** The data doesn't look as expected. The message is shown to the owner as is, and a retry won't help. */
export class ParserError extends Error {}

/** Python's f"{x:.Nf}": rounds the exact binary value, and an exact tie goes to the even digit. */
function fixed(x, digits) {
  const exact = Math.abs(x).toFixed(40);
  const point = exact.indexOf(".");
  const rest = exact.slice(point + 1 + digits);
  if (/^50*$/.test(rest)) {
    const kept = exact.slice(0, point + 1 + digits).replace(".", "");
    let n = BigInt(kept);
    if (n % 2n) n += 1n;
    const s = n.toString().padStart(digits + 1, "0");
    const out = digits ? `${s.slice(0, -digits)}.${s.slice(-digits)}` : s;
    return (x < 0 && n ? "-" : "") + out;
  }
  return x.toFixed(digits);
}

function pyRound(x, digits = 0) {
  if (digits >= 0) return Number(fixed(x, digits));
  const step = 10 ** -digits; // round(x, -1): to tens
  return Number(fixed(x / step, 0)) * step;
}

/** math.fsum: an exact sum, so an average matches Python's statistics.fmean to the last bit. */
function fsum(values) {
  const partials = [];
  for (let x of values) {
    let i = 0;
    for (let y of partials) {
      if (Math.abs(x) < Math.abs(y)) [x, y] = [y, x];
      const hi = x + y, lo = y - (hi - x);
      if (lo) partials[i++] = lo;
      x = hi;
    }
    partials.length = i;
    partials.push(x);
  }
  return partials.reduce((a, b) => a + b, 0);
}

const fmean = (values) => fsum(values) / values.length;
const money = (value) => fixed(value, 2).replace(".", ",");
const pad = (n) => String(n).padStart(2, "0");
const dmy = (iso) => `${iso.slice(8, 10)}.${iso.slice(5, 7)}.${iso.slice(0, 4)}`; // 2026-11-03 -> 03.11.2026

function decode(text) {
  const named = { amp: "&", lt: "<", gt: ">", quot: '"', apos: "'", nbsp: " ", shy: "­" };
  return text.replace(/&(#x[0-9a-f]+|#\d+|\w+);/gi, (all, code) => {
    if (code[0] === "#") {
      const n = code[1].toLowerCase() === "x" ? parseInt(code.slice(2), 16) : parseInt(code.slice(1), 10);
      return String.fromCodePoint(n);
    }
    return named[code.toLowerCase()] ?? all;
  });
}

/** Like lxml's text_content() and then _plain(): tags vanish without a space, whitespace collapses. */
function plain(html) {
  const text = decode(html.replace(/<!--[\s\S]*?-->/g, "").replace(/<[^>]*>/g, ""));
  return text.replace(/­/g, "").replace(/\s+/g, " ").trim();
}

function price(cell) {
  const text = plain(cell);
  if (!/^[+-]?(\d+\.?\d*|\.\d+)$/.test(text)) return null;
  const value = Number(text);
  return value >= MIN_PRICE && value <= MAX_PRICE ? value : null;
}

/** The table of operators of the oblast, and the date it was updated: the page's own heading shows today's. */
function fuelTable(page, today) {
  const text = plain(page);
  const updated = text.match(/Оновлено:\s*(\d\d)\.(\d\d)\.(\d{4})/);
  if (!updated || !text.includes(FUEL_HEADER) || !text.includes("Вартість пального в Україні Житомирська")) {
    throw new ParserError("таблиця цін змінилась, схоже, сайт оновили");
  }
  const day = `${updated[3]}-${updated[2]}-${updated[1]}`;
  if ((Date.parse(today) - Date.parse(day)) / 86400000 > STALE_DAYS) {
    throw new ParserError(`таблиця цін застаріла, останнє оновлення ${dmy(day)}`);
  }
  const networks = new Map();
  for (const [row] of page.matchAll(/<a\b[^>]*grid-template-columns[\s\S]*?<\/a>/g)) {
    const alt = row.match(/<img\b[^>]*\balt="([^"]*)"/);
    const name = alt ? plain(alt[1]) : "";
    const cells = [...row.matchAll(/<div\b[^>]*>([\s\S]*?)<\/div>/g)].slice(1).map((m) => m[1]);
    if (name && cells.length === FUEL_COLUMNS.length) {
      const prices = {};
      FUEL_COLUMNS.forEach((fuel, i) => {
        const value = price(cells[i]);
        if (value !== null) prices[fuel] = value;
      });
      networks.set(TV_NAMES[name] ?? name, prices);
    }
  }
  return [day, networks];
}

/** Each network counts once: the table gives one price per network, not per station. */
export function parseFuel(page, today) {
  const [day, networks] = fuelTable(page, today);
  const full = [...networks.values()].filter((prices) => "a95" in prices && "diesel" in prices).length;
  if (full < MIN_NETWORKS) throw new ParserError("у таблиці цін замало мереж, схоже, сайт оновили");
  const values = { date: dmy(day), networks: String(networks.size), network_names: [...networks.keys()].join(", ") };
  for (const fuel of Object.keys(FUELS)) {
    const prices = [...networks].filter(([, row]) => fuel in row).map(([name, row]) => [row[fuel], name]);
    if (prices.length) {
      const [cheapest, where] = prices.reduce((a, b) => (b[0] < a[0] || (b[0] === a[0] && b[1] < a[1]) ? b : a));
      values[fuel] = money(fmean(prices.map(([value]) => value)));
      values[`${fuel}_min`] = money(cheapest);
      values[`${fuel}_min_net`] = where;
    } else {
      values[fuel] = values[`${fuel}_min`] = values[`${fuel}_min_net`] = MISSING;
    }
  }
  for (const fuel of BY_NETWORK) {
    for (const [key, name] of Object.entries(NETWORKS)) {
      const value = networks.get(name)?.[fuel];
      values[`${fuel}_${key}`] = value !== undefined ? money(value) : MISSING;
    }
  }
  return values;
}

/** Dearer is the bad news: red up, green down. Unicode has no coloured arrows, so a circle carries the colour. */
function move(now, before) {
  const change = before !== undefined ? pyRound(now - before, 2) : 0;
  if (!change) return ""; // a price that stayed the same says nothing, so its line stays clean
  return change > 0 ? `🔴↑ +${money(change)}` : `🟢↓ -${money(-change)}`;
}

/**
 * Compares today's averages with the previous table and with a week ago. `history` is {"2026-11-02": {a95: 89.55}}
 * and gets today's prices; the caller saves it, a preview doesn't.
 */
export function addDynamics(values, history) {
  const [d, m, y] = values.date.split(".");
  const day = `${y}-${m}-${d}`;
  const dayMs = Date.parse(day);
  const prices = {};
  for (const fuel of Object.keys(FUELS)) {
    if (values[fuel] !== MISSING) prices[fuel] = Number(values[fuel].replace(",", "."));
  }
  const days = Object.keys(history)
    .filter((other) => other < day && dayMs - Date.parse(other) <= HISTORY_DAYS * 86400000)
    .sort();
  const previous = days.at(-1);
  const weekAgo = [...days].reverse().find((other) => dayMs - Date.parse(other) >= 7 * 86400000);
  for (const fuel of Object.keys(FUELS)) {
    const now = prices[fuel];
    values[`${fuel}_day`] = now !== undefined ? move(now, history[previous]?.[fuel]) : "";
    values[`${fuel}_week`] = now !== undefined ? move(now, history[weekAgo]?.[fuel]) : "";
  }
  const week = Object.entries(WEEK_SUMMARY)
    .filter(([fuel]) => values[`${fuel}_week`])
    .map(([fuel, label]) => `${label} ${values[`${fuel}_week`]}`);
  values.week_summary = week.length ? "📊 За тиждень: " + week.join(" · ") : "";

  history[day] = { ...history[day], ...prices };
  for (const other of Object.keys(history)) {
    if (dayMs - Date.parse(other) > KEEP_DAYS * 86400000) delete history[other];
  }
  return values;
}

const WEATHER_KINDS = [ // WMO weather codes: the last code of a group and its name
  [0, "ясно"], [2, "мінлива хмарність"], [3, "хмарно"], [48, "туман"], [57, "мряка"], [67, "дощ"],
  [77, "сніг"], [82, "злива"], [86, "снігопад"], [99, "гроза"],
];

function degrees(value) {
  const rounded = pyRound(value);
  return rounded > 0 ? `+${rounded}` : String(rounded === 0 ? 0 : rounded);
}

function number(value) {
  if (typeof value !== "number" || !Number.isFinite(value)) throw new TypeError("not a number");
  return value;
}

export function parseWeather(page) {
  try {
    const daily = JSON.parse(page).daily;
    const code = Math.trunc(number(daily.weather_code[0]));
    const kind = WEATHER_KINDS.find(([last]) => code <= last);
    if (!kind) throw new TypeError("unknown weather code");
    return {
      weather_date: dmy(daily.time[0]),
      weather: kind[1][0].toUpperCase() + kind[1].slice(1),
      temp_min: degrees(number(daily.temperature_2m_min[0])),
      temp_max: degrees(number(daily.temperature_2m_max[0])),
      rain_chance: String(Math.trunc(number(daily.precipitation_probability_max[0]))),
      wind: String(pyRound(number(daily.wind_speed_10m_max[0]))),
    };
  } catch (e) {
    throw new ParserError("сервіс погоди відповів не так, як очікувалось");
  }
}

const ICE_AT = 1; // a road freezes before the air at two metres does
const GUSTS_FROM = 60;
const HEAVY_RAIN_FROM = 4; // mm an hour
const POOR_VISIBILITY = 1000; // metres
const SNOW = [71, 73, 75, 77, 85, 86];
const FREEZING = [56, 57, 66, 67];

/** Each danger once, with the hour it starts. `wetBefore`: rain earlier today, which can still freeze. */
function roadRisks(hours, wetBefore) {
  const first = (condition, line) => {
    const found = hours.find(condition);
    return found ? [line(found)] : [];
  };
  const at = (hour) => `з ${hour.time.slice(11, 13)}:00`;
  const risks = first(
    (h) => FREEZING.includes(h.code) || (h.rain > 0 && h.temp <= ICE_AT && !SNOW.includes(h.code)),
    (h) => `🧊 Ожеледиця ${at(h)}: опади при ${degrees(h.temp)}°`,
  );
  risks.push(...first((h) => SNOW.includes(h.code), (h) => `❄️ Сніг ${at(h)}: слизька дорога`));
  if (!risks.length) {
    let wet = wetBefore;
    for (const hour of hours) {
      if (wet && hour.temp <= 0) {
        risks.push(`🧊 Мокра дорога може підмерзнути ${at(hour)}`);
        break;
      }
      wet = wet || hour.rain > 0;
    }
  }
  risks.push(...first(
    (h) => h.code === 45 || h.code === 48 || h.visibility < POOR_VISIBILITY,
    (h) => `🌫 Туман ${at(h)}: видимість до ${fixed(pyRound(Math.min(...hours.map((x) => x.visibility)), -1), 0)} м`,
  ));
  risks.push(...first((h) => h.rain >= HEAVY_RAIN_FROM, (h) => `🌧 Сильний дощ ${at(h)}`));
  risks.push(...first((h) => h.code >= 95, (h) => `⛈ Гроза ${at(h)}`));
  risks.push(...first(
    (h) => h.gust >= GUSTS_FROM,
    (h) => `💨 Пориви вітру ${at(h)}: до ${pyRound(Math.max(...hours.map((x) => x.gust)))} км/год`,
  ));
  return risks;
}

/** Only the hours ahead count: a morning post shouldn't warn about the night that has passed. `now` is local. */
export function parseDrivers(page, now) {
  let rows;
  try {
    const hourly = JSON.parse(page).hourly;
    const columns = [hourly.time, hourly.temperature_2m, hourly.precipitation, hourly.weather_code,
      hourly.wind_gusts_10m, hourly.visibility];
    if (columns.some((column) => !Array.isArray(column) || column.length !== hourly.time.length)) {
      throw new TypeError("columns differ");
    }
    rows = hourly.time.map((time, i) => ({
      time: String(time), temp: number(hourly.temperature_2m[i]), rain: number(hourly.precipitation[i]),
      code: Math.trunc(number(hourly.weather_code[i])), gust: number(hourly.wind_gusts_10m[i]),
      visibility: number(hourly.visibility[i]),
    }));
  } catch (e) {
    throw new ParserError("сервіс погоди відповів не так, як очікувалось");
  }
  const from = `${now.date}T${pad(now.hour)}:00`;
  const ahead = rows.findIndex((hour) => hour.time >= from);
  if (ahead < 0) throw new ParserError("у прогнозі немає годин наперед");
  const hours = rows.slice(ahead);
  const wetBefore = rows.slice(0, ahead).some((hour) => hour.rain > 0);
  const risks = roadRisks(hours, wetBefore);
  return {
    drive_date: dmy(hours[0].time),
    drive_min: degrees(Math.min(...hours.map((hour) => hour.temp))),
    drive_max: degrees(Math.max(...hours.map((hour) => hour.temp))),
    road_risks: risks.join("\n") || "Небезпечних умов на дорозі не очікується",
    [QUIET]: risks.length ? "" : "1",
  };
}

export function placeholders(text) {
  return new Set([...text.matchAll(/\{(\w+)\}/g)].map((m) => m[1]));
}

const htmlEscape = (value) => value.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");

/** A plain replacement rather than a template engine: the text is written by a user, and may contain other braces. */
export function fill(text, values) {
  const filled = text.replace(/\{(\w+)\}/g, (all, name) => (name in values ? htmlEscape(values[name]) : all));
  return filled.replace(/\n{3,}/g, "\n\n").trim(); // a value may be empty, like the week before there is a week
}
