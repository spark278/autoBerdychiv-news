# Ранкове зведення на Cloudflare

Окрема копія розсилки «Автомобільний Бердичів»: пальне з 24tv, погода і дорожні ризики з Open-Meteo, динаміка цін 🔴↑/🟢↓.
Працює на Cloudflare Workers і не залежить від ПК чи сервера бота. Парсери в `src/parsers.js` повторюють
`app/pipeline/parsers.py` і дають ті самі значення, це перевірено на однакових даних.

- О 08:00 за Києвом пост іде в `CHAT_ID` через бота @berdychiv_auto_bot, без модерації.
- Якщо сайт або Telegram лежить, Worker пробує кожні 10 хвилин до 10:00.
- Якщо дані зламані (таблиця змінилась або застаріла більш ніж на 3 дні), посту не буде, а тобі прийде повідомлення ⚠️ від бота.
- Історія цін зберігається в Cloudflare KV, тому стрілки рахуються незалежно від бази бота.
- Текст поста лежить у `src/template.js`. Це копія з панелі, і ці копії між собою не синхронізуються.

Безкоштовного тарифу Workers вистачає з запасом.

## Перший запуск

У PowerShell у папці `D:\Developing\autoBerdychiv-news\cloudflare`:

1. Увійди в Cloudflare (відкриється браузер):
   ```
   npx wrangler login
   ```
2. Створи сховище і встав його `id` у `wrangler.toml` замість `PUT_KV_ID_HERE`:
   ```
   npx wrangler kv namespace create STATE
   ```
3. Перенеси історію цін, щоб стрілки працювали з першого дня:
   ```
   npx wrangler kv key put --remote --binding STATE fuel_history --path fuel-history.json
   ```
4. Додай токен бота (`BOT_TOKEN` з `.env`):
   ```
   npx wrangler secret put BOT_TOKEN
   ```
5. Опублікуй:
   ```
   npx wrangler deploy
   ```
   Wrangler покаже адресу `https://autoberdychiv-report.<твій-піддомен>.workers.dev`. Перевір пост на `…/preview`: так він виглядатиме сьогодні. Нічого не надсилається і не зберігається.

## Тест, потім канал

Спочатку `CHAT_ID` у `wrangler.toml` дорівнює твоєму Telegram ID, тож ранковий пост прийде тобі в особисті від бота. Коли переконаєшся, що все гаразд:

1. У `wrangler.toml` заміни `CHAT_ID` на `"-1001383957527"` і виконай `npx wrangler deploy`.
2. **У панелі бота вимкни розсилку «Автомобільний Бердичів»**, інакше в каналі буде два однакові пости.

## Корисне

| Що | Команда |
|---|---|
| Логи наживо | `npx wrangler tail` |
| Змінити текст | правиш `src/template.js`, потім `npx wrangler deploy` |
| Змінити час | `HOUR`/`MINUTE` у `wrangler.toml`. Cron (`*/10 5-7 * * *`, час UTC) має покривати нову годину |
| Пропустити сьогодні | `npx wrangler kv key put --remote --binding STATE last_run_on 2026-11-03` (сьогоднішня дата) |
