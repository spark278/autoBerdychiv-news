// The daily report "Автомобільний Бердичів" on Cloudflare: it reads the same sources as the bot's report and posts
// to the channel by itself, so the post goes out while the PC is off. Cron wakes it every 10 minutes in the morning,
// and the post goes out once, at env.HOUR:env.MINUTE Kyiv time or soon after.
import {
  DRIVERS_URL, FUEL_URL, ParserError, QUIET, WEATHER_URL, addDynamics, fill, parseDrivers, parseFuel, parseWeather,
  placeholders,
} from "./parsers.js";
import { REPORT_NAME, TEMPLATE } from "./template.js";

const CATCH_UP_MINUTES = 120; // the same as the bot: a post two hours late is still the morning post
const RETRY_MINUTES = 10; // the cron step
const TELEGRAM_LIMIT = 4096;
const OWN_LINK = /href="(https?:\/\/t\.me\/[^"]+)"/;

/** A source that is down: the next cron run tries again. */
class Outage extends Error {}

/** Local time in Kyiv, whatever the summer time. */
function kyiv(at) {
  const parts = Object.fromEntries(
    new Intl.DateTimeFormat("en-CA", {
      timeZone: "Europe/Kyiv", year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit",
      minute: "2-digit", hourCycle: "h23",
    }).formatToParts(at).map((p) => [p.type, p.value]),
  );
  return { date: `${parts.year}-${parts.month}-${parts.day}`, hour: Number(parts.hour), minute: Number(parts.minute) };
}

async function read(url) {
  let response;
  try {
    response = await fetch(url, { headers: { "User-Agent": "Mozilla/5.0 (compatible; autoBerdychiv-report)" } });
  } catch (e) {
    throw new Outage("сайт недоступний");
  }
  if ([401, 403, 429].includes(response.status)) {
    throw new ParserError("сайт не дозволяє автоматичний доступ або потрібен ключ API");
  }
  if (response.status >= 500) throw new Outage(`сайт відповів помилкою ${response.status}`);
  if (response.status >= 400) throw new ParserError(`сайт відповів помилкою ${response.status}`);
  return response.text();
}

async function labelled(label, collect) {
  try {
    return await collect();
  } catch (e) {
    if (e instanceof ParserError || e instanceof Outage) e.message = `${label}: ${e.message}`;
    throw e;
  }
}

/** All or nothing: a post with half of its numbers missing would look finished but say less than promised. */
async function compose(env, now, save) {
  const history = (await env.STATE.get("fuel_history", "json")) ?? {};
  const [fuel, drivers, weather] = await Promise.all([
    labelled("Ціни на пальне: Житомирщина", async () => addDynamics(parseFuel(await read(FUEL_URL), now.date), history)),
    labelled("Погода для водіїв: Бердичів", async () => parseDrivers(await read(DRIVERS_URL), now)),
    labelled("Погода: Бердичів", async () => parseWeather(await read(WEATHER_URL))),
  ]);
  if (save) await env.STATE.put("fuel_history", JSON.stringify(history));
  const values = { ...fuel, ...drivers, ...weather };
  delete values[QUIET]; // three parsers make a post even on a calm day, like in the bot
  const unknown = [...placeholders(TEMPLATE)].filter((name) => !(name in values)).sort();
  if (unknown.length) throw new ParserError("немає значень для " + unknown.map((name) => `{${name}}`).join(", "));
  return fill(TEMPLATE, values);
}

async function telegram(env, method, body) {
  let response;
  try {
    response = await fetch(`https://api.telegram.org/bot${env.BOT_TOKEN}/${method}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
  } catch (e) {
    throw new Outage("Telegram недоступний");
  }
  const answer = await response.json().catch(() => ({ ok: false, description: `HTTP ${response.status}` }));
  if (!answer.ok) {
    const error = response.status >= 500 || response.status === 429 ? Outage : Error;
    throw new error(`Telegram: ${answer.description}`);
  }
  return answer.result;
}

/** Telegram makes the card from the first link; a report opens with its data sources, so the card is our t.me link. */
async function publish(env, text) {
  text = text.slice(0, TELEGRAM_LIMIT);
  const own = text.match(OWN_LINK);
  const body = {
    chat_id: env.CHAT_ID, text, parse_mode: "HTML",
    link_preview_options: own ? { url: own[1].replaceAll("&amp;", "&") } : {},
  };
  try {
    await telegram(env, "sendMessage", body);
  } catch (e) {
    if (!String(e.message).includes("parse entities")) throw e;
    const plain = text.replace(/<[^>]+>/g, "").replaceAll("&lt;", "<").replaceAll("&gt;", ">").replaceAll("&amp;", "&");
    await telegram(env, "sendMessage", { ...body, text: plain, parse_mode: undefined });
  }
}

async function notifyOwner(env, reason) {
  try {
    await telegram(env, "sendMessage", {
      chat_id: env.OWNER_ID, text: `⚠️ Розсилка «${REPORT_NAME}» (Cloudflare) не вийшла: ${reason}`,
    });
  } catch (e) {
    console.error("can't notify the owner", e);
  }
}

async function runIfDue(env, at) {
  const now = kyiv(at);
  const start = Number(env.HOUR) * 60 + Number(env.MINUTE);
  const minutes = now.hour * 60 + now.minute;
  if (minutes < start || minutes >= start + CATCH_UP_MINUTES) return;
  if ((await env.STATE.get("last_run_on")) === now.date) return;
  const lastTry = minutes + RETRY_MINUTES >= start + CATCH_UP_MINUTES;
  let text;
  try {
    text = await compose(env, now, true);
  } catch (e) {
    console.error(e);
    if (e instanceof Outage && !lastTry) return; // the next cron run tries again
    await env.STATE.put("last_run_on", now.date);
    await notifyOwner(env, e.message);
    return;
  }
  await env.STATE.put("last_run_on", now.date); // first, so an overlapping run can't post it twice
  try {
    await publish(env, text);
  } catch (e) {
    console.error(e);
    if (e instanceof Outage && !lastTry) {
      await env.STATE.delete("last_run_on"); // a timeout may still have reached the channel, but that's rare
      return;
    }
    await notifyOwner(env, e.message);
  }
}

export default {
  async scheduled(event, env, ctx) {
    ctx.waitUntil(runIfDue(env, new Date(event.scheduledTime)));
  },

  /** /preview shows today's post without sending it or saving prices: only public data, so no password. */
  async fetch(request, env) {
    if (new URL(request.url).pathname !== "/preview") return new Response("Not found", { status: 404 });
    try {
      const text = await compose(env, kyiv(new Date()), false);
      return new Response(text, { headers: { "Content-Type": "text/plain; charset=utf-8" } });
    } catch (e) {
      return new Response(`Помилка: ${e.message}`, { status: 502, headers: { "Content-Type": "text/plain; charset=utf-8" } });
    }
  },
};
