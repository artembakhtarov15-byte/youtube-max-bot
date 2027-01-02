# YouTube MAX Bot с Gemini

Русскоязычный бот для MAX и Telegram: поиск видео и каналов через YouTube Data API v3, данные о роликах, подписки и плейлисты через OAuth, необязательный AI-помощник на Google Gemini. Оба мессенджера используют общие обработчики, но отдельные токены, webhook и пространства идентификаторов пользователей.

Бот отправляет **ссылки на YouTube**, а не скачивает видео. Gemini получает только сообщение пользователя, ограниченную историю диалога (если она включена) и явно переданные публичные поля YouTube API. Бот не передаёт Gemini OAuth-токены или API-ключи и не предоставляет модели доступ к HTTP, shell или SQL.

## Установка и локальный запуск

Требуется Python 3.10 или новее.

```bash
git clone https://github.com/artembakhtarov15-byte/youtube-max-bot.git
cd youtube-max-bot
python -m venv .venv
source .venv/bin/activate       # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
cp .env.example .env            # если файл-пример создан; заполните только нужные значения
uvicorn bot:app --reload
```

Настройки читаются из переменных окружения и локального `.env`. Не добавляйте `.env`, ключи, OAuth-токены или пользовательскую базу в Git. Для локального polling оставьте `PUBLIC_BASE_URL` пустым и задайте `MODE=polling`; для webhook используйте публичный HTTPS URL.

## Настройка сервисов

### MAX

1. Создайте бота в официальном интерфейсе MAX и скопируйте токен в `MAX_BOT_TOKEN`.
2. В Render задайте `PUBLIC_BASE_URL` (например, `https://<имя-сервиса>.onrender.com`) и случайный `WEBHOOK_SECRET`.
3. В `ALLOWED_USER_IDS` укажите MAX user ID пользователей, которым разрешён доступ. При пустом списке доступ закрыт всем. Публичный доступ возможен только при явном `ALLOW_ALL_USERS=true`; для приватного бота так делать не рекомендуется.
4. При старте приложение регистрирует webhook `POST /webhook`. MAX должен передавать тот же secret в заголовке `X-Max-Bot-Api-Secret`.

Интерфейс использует callback-кнопки MAX и проверяет права пользователя также при callback. `/healthz` не содержит секретов и показывает готовность сервиса.

### Telegram

1. Создайте Telegram-бота через официальный `@BotFather` и задайте выданный токен в `TELEGRAM_BOT_TOKEN`.
2. Укажите `PUBLIC_BASE_URL` с публичным HTTPS-адресом Render и отдельный случайный `TELEGRAM_WEBHOOK_SECRET` (только буквы, цифры, `_` и `-`).
3. Приложение при запуске зарегистрирует Telegram webhook `POST /telegram/webhook` и будет проверять заголовок `X-Telegram-Bot-Api-Secret-Token`.
4. Добавьте числовые Telegram user ID в `ALLOWED_USER_IDS`. Для доступа к MAX добавьте туда и MAX user ID. При пустом списке доступ закрыт обоим ботам; `ALLOW_ALL_USERS=true` открывает оба интерфейса.

Telegram использует те же команды, поиск, Gemini, меню, историю и OAuth-функции. Внутренние записи Telegram-пользователей имеют префикс платформы, чтобы их настройки и история не пересекались с MAX при совпадении числовых ID. Для локального тестирования Telegram webhook нужен публичный HTTPS URL; без `TELEGRAM_BOT_TOKEN` Telegram-интеграция выключена.

### YouTube Data API v3 и поиск

1. Создайте проект в Google Cloud Console и включите YouTube Data API v3.
2. Создайте API key и добавьте его в `YOUTUBE_API_KEY`.
3. Публичный поиск работает без OAuth, но без API key отключён. Соблюдайте квоты YouTube API.

### Google OAuth для подписок и плейлистов

1. Создайте OAuth client типа Web application **в своём Google Cloud проекте**.
2. Добавьте в Authorized redirect URIs точное значение `OAUTH_REDIRECT_URI`, например `https://<имя-сервиса>.onrender.com/oauth/callback`.
3. Настройте `GOOGLE_OAUTH_CLIENT_ID`, `GOOGLE_OAUTH_CLIENT_SECRET`, `PUBLIC_BASE_URL` и `OAUTH_REDIRECT_URI`.
4. Пользователь нажимает `/connect` и самостоятельно подтверждает только read-only scope YouTube. `/disconnect` удаляет сохранённый токен из SQLite.

Device Flow с credentials стороннего клиента не используется. Если Google OAuth consent screen находится в режиме Testing, добавьте пользователей в Test users. Не вставляйте OAuth credentials в исходный код.

### Google Gemini

1. Получите API key в Google AI Studio и задайте `GEMINI_API_KEY`.
2. По умолчанию используется официальный alias `gemini-flash-latest`; при необходимости укажите доступную проекту модель в `GEMINI_MODEL`.
3. Gemini нужен только для свободного диалога и классификации неоднозначных фраз. При пустом ключе или временной ошибке поиск и функции YouTube продолжают работать.

Роутер принимает только перечисленные намерения и вызывает только заранее заданные методы YouTube API. Объяснение ролика ограничено названием, описанием и метаданными из YouTube API: бот не получает транскрипт или содержимое видео.

## Переменные окружения

| Переменная | Обязательность | Назначение / значение по умолчанию |
| --- | --- | --- |
| `MAX_BOT_TOKEN` | Да для работы с MAX | Токен MAX Bot API |
| `WEBHOOK_SECRET` | Да в режиме webhook | Секрет проверки входящих webhook |
| `TELEGRAM_BOT_TOKEN` | Нет | Токен Telegram-бота от `@BotFather`; включает Telegram webhook |
| `TELEGRAM_WEBHOOK_SECRET` | Да, если задан Telegram token | Отдельный секрет заголовка Telegram webhook; буквы, цифры, `_` и `-` |
| `PUBLIC_BASE_URL` | Да для Render webhook и OAuth | Публичный HTTPS URL без завершающего `/` |
| `MODE` | Нет | `webhook`, если задан `PUBLIC_BASE_URL`, иначе `polling` |
| `MAX_API_BASE` | Нет | `https://platform-api2.max.ru` |
| `ALLOWED_USER_IDS` | Рекомендуется; пусто = запрет всем | Разрешённые MAX и/или Telegram user ID через запятую |
| `ALLOW_ALL_USERS` | Нет, `false` | Явное разрешение любому пользователю обоих ботов; включайте только осознанно |
| `YOUTUBE_API_KEY` | Нет, но нужен для публичного поиска | Ключ YouTube Data API v3 |
| `GOOGLE_OAUTH_CLIENT_ID` | Нет; нужен для `/connect` | Client ID OAuth-клиента вашего проекта |
| `GOOGLE_OAUTH_CLIENT_SECRET` | Нет; нужен для `/connect` | Client secret OAuth-клиента вашего проекта |
| `OAUTH_REDIRECT_URI` | Нет; нужен для `/connect` | Абсолютный callback URI `/oauth/callback`, зарегистрированный в Google |
| `GEMINI_API_KEY` | Нет | Ключ Google Gen AI; без него поиск YouTube остаётся доступным |
| `GEMINI_MODEL` | Нет | `gemini-flash-latest` |
| `GEMINI_TIMEOUT_SECONDS` | Нет | Таймаут Gemini, `20` секунд (1–120) |
| `GEMINI_RETRIES` | Нет | Повторы временных ошибок Gemini, `2` (0–4) |
| `DB_PATH` | Нет | SQLite-файл; по умолчанию `data/bot.db` |
| `TOKEN_ENCRYPTION_KEY` | Нет, настоятельно рекомендуется | Ключ Fernet для шифрования refresh-токенов OAuth |
| `CONTEXT_HISTORY_LIMIT` | Нет | Максимум сообщений контекста на пользователя, `12` (2–40) |
| `MESSAGE_MAX_LENGTH` | Нет | Максимальная длина входного сообщения, `4000` |
| `WEBHOOK_MAX_BYTES` | Нет | Максимальный размер webhook body, `65536` байт |
| `RATE_LIMIT_PER_MINUTE` | Нет | Максимум событий пользователя в минуту, `20` |
| `WORKERS` | Нет | Потоки обработки, `4` |
| `MAX_PENDING_TASKS` | Нет | Верхняя граница ожидающих фоновых задач, `32` |
| `SEARCH_RESULTS` | Нет | Число результатов поиска, `5` (1–10) |

Создайте отдельный Fernet-ключ для `TOKEN_ENCRYPTION_KEY` и сохраните его в secret manager Render. Потеря/замена ключа сделает уже сохранённые зашифрованные refresh-токены нечитаемыми; пользователям потребуется подключить аккаунт заново. Без ключа OAuth-токены хранятся в SQLite без шифрования.

История поиска ограничена последними 50 запросами на пользователя; размер сохранённого контекста диалога задаётся `CONTEXT_HISTORY_LIMIT`.

## Деплой в Render

1. Подключите репозиторий и используйте `render.yaml` (build: `pip install -r requirements.txt`, start: `uvicorn bot:app --host 0.0.0.0 --port $PORT`).
2. В Render Dashboard задайте secret values: `MAX_BOT_TOKEN`, `WEBHOOK_SECRET`, `PUBLIC_BASE_URL`, `ALLOWED_USER_IDS`, а для Telegram также `TELEGRAM_BOT_TOKEN` и `TELEGRAM_WEBHOOK_SECRET`. При необходимости добавьте `YOUTUBE_API_KEY`, `GEMINI_API_KEY`, OAuth credentials и `TOKEN_ENCRYPTION_KEY`.
3. В Google OAuth Console зарегистрируйте тот же callback URI.
4. Дождитесь успешного deploy и проверьте `https://<имя-сервиса>.onrender.com/healthz`. В режиме webhook сервис будет `degraded` (HTTP 503), если не заданы `MAX_BOT_TOKEN`, `WEBHOOK_SECRET` или `PUBLIC_BASE_URL`.

SQLite на файловой системе бесплатного Render web service может быть эфемерной. Для сохранения пользовательских токенов и истории между перезапусками настройте постоянный диск в поддерживаемом тарифе и направьте `DB_PATH` на mount path. В `render.yaml` disk намеренно не включён автоматически, чтобы не менять тариф/стоимость проекта.

## Проверки и диагностика

```bash
pytest -q
ruff check .
python -m compileall -q .
```

- `403` webhook: для MAX проверьте `WEBHOOK_SECRET`; для Telegram — `TELEGRAM_WEBHOOK_SECRET` и заголовок, который выставляет Telegram.
- Telegram webhook не регистрируется: проверьте `TELEGRAM_BOT_TOKEN`, `TELEGRAM_WEBHOOK_SECRET` и публичный HTTPS `PUBLIC_BASE_URL`.
- Нет доступа: проверьте MAX user ID и `ALLOWED_USER_IDS`; пустое значение никого не допускает.
- Не ищутся ролики: настройте `YOUTUBE_API_KEY`, проверьте включённый API и квоту.
- Подписки/плейлисты недоступны: настройте OAuth client, redirect URI и consent screen; пользователь должен выполнить `/connect`.
- AI отключён: задайте `GEMINI_API_KEY` и проверьте доступность модели в `GEMINI_MODEL`; поиск YouTube работает отдельно.
- OAuth-токен не читается после смены окружения: восстановите прежний `TOKEN_ENCRYPTION_KEY` или выполните `/disconnect` и `/connect` заново.
- Для локального polling задайте `MODE=polling`. Для Render укажите публичный HTTPS адрес и `MODE=webhook`.

Обычные тесты используют моки и не обращаются к MAX, Google или YouTube.
