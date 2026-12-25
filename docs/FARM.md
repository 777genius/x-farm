# x-farm: пачки с подтверждением и свои посты по расписанию

Сначала о рисках.

- **VPN проверяется при старте браузера и перед записью, но обрыв посреди действия не ловится.** Включите kill switch в самом VPN, иначе трафик пойдет с домашнего адреса.
- Автоматические лайки и ответы могут нарушать правила X даже с подтверждением. Лимиты снижают риск, но не убирают его.
- Посты с `generate` никто не читает до публикации: модель может выдумать факт или написать неуместное.
- Верстка X меняется. Тесты идут на подставном браузере и не доказывают, что действия работают на живом сайте.

Подготовка самих аккаунтов (английский интерфейс, прокси или VPN, вход): [ACCOUNT_SETUP.md](ACCOUNT_SETUP.md). Как расходовать меньше трафика: [TRAFFIC.md](TRAFFIC.md).

## Каталог данных

Все настройки и состояние лежат в `X_USE_HOME`: это абсолютный путь **вне репозитория**.

```bash
export X_USE_HOME="/absolute/path/x-farm"
uv sync --locked --group profiles
uv run x-farm check
```

```
config/settings.json      llm, queue, mcp, farm
config/accounts.json      account_id, profile_id, self_handles
config/targets.json       темы и профили
config/flows/<имя>.json   флоу
config/prompts/*.md       промпты
config/posts.json         свои посты по расписанию (можно не заводить)
.env                      ключи и переменные менеджера профилей
data/                     пачки, тексты постов, очередь, журнал действий
cpm/data/profiles.db      база Camoufox Profile Manager (farm.profiles_data_dir)
```

`.env`: ключ LLM и те же переменные окружения, с которыми запускается ваш менеджер профилей. Без `XDG_*` будет взят чужой или пустой каталог браузера.

```
OPENAI_API_KEY=...
XDG_CACHE_HOME=/absolute/path/x-farm/runtime/cache
XDG_CONFIG_HOME=/absolute/path/x-farm/runtime/config
CAMOUCAT_TELEMETRY=0
```

Если у профилей есть зашифрованные прокси, добавьте и `CPM_SECRET_KEY` менеджера.

## Конфиги

`config/accounts.json`:

```json
[{"account_id": "main", "profile_id": "profile-id-from-manager", "self_handles": ["example_me"]}]
```

`config/settings.json` (все блоки необязательны, показаны значения по умолчанию для `farm`):

```json
{
  "llm": {"model": "model-name"},
  "queue": {"min_delay_seconds": 90, "daily_caps": {"post": 5, "reply": 15, "like": 30}},
  "mcp": {"safety": {"write_interval_seconds": 90}},
  "farm": {"profiles_data_dir": "cpm/data", "poll_seconds": 30, "max_late_hours": 2,
           "approval_ttl_hours": 24, "max_unknown_outcomes": 3, "max_post_chars": 280,
           "e2e_text": "Automated check of my own posting tool"}
}
```

Интервал между действиями очереди всегда постоянный и равен `queue.min_delay_seconds`.

`config/targets.json`:

```json
{"topics": ["first topic", "second topic"], "profiles": ["example_one", "example_two"]}
```

`config/flows/daily.json` (`max_likes` и `max_replies` - на каждый аккаунт; `run_at` можно оставить пустым и запускать вручную):

```json
{
  "accounts": ["main"],
  "run_at": ["09:00"],
  "timezone": "Europe/Berlin",
  "steps": [
    {"type": "collect", "posts_per_profile": 5, "max_age_hours": 48},
    {"type": "score", "prompt_file": "score.md", "min_score": 0.6},
    {"type": "choose", "max_likes": 5, "max_replies": 3},
    {"type": "draft", "prompt_file": "reply.md", "max_chars": 260, "allow_links": false},
    {"type": "propose"}
  ]
}
```

`config/posts.json` (`at` обязательно с часовым поясом; в записи ровно одно из `text` и `generate`):

```json
[
  {"id": "post-001", "account": "main", "at": "2030-01-15T10:00:00+01:00", "text": "Text"},
  {"id": "post-002", "account": "main", "at": "2030-01-16T10:00:00+01:00",
   "generate": {"prompt_file": "post.md", "topic": "what to write about", "max_chars": 260}}
]
```

Готовый `text` не может быть пустым, содержать невидимые управляющие символы (в том числе табуляцию и `\r`) или быть длиннее `farm.max_post_chars` (по умолчанию 280, обычный лимит X). Считаются символы, а не вес по правилам X: ссылка идет полной длиной, а эмодзи и иероглифы, которые X считает за два, - за один.

Промпт - это инструкция целиком, подстановок в нем нет. Данные программа добавляет сама.

`config/prompts/score.md`:

```
You pick posts worth reacting to for a software engineer. For every post give a score from 0 to 1
for how relevant it is to the topics, say whether to like it and whether a reply would add something,
and give a short reason.
```

`config/prompts/reply.md`:

```
Write a short reply in the language of the post. Add one concrete thought or question.
No flattery, no hashtags, no links, no mentions.
```

`config/prompts/post.md`:

```
Write one post about the given topic in plain English. Share one practical observation.
Do not invent facts, numbers or events. No hashtags, links or mentions.
```

## Проверка без настоящей LLM (заглушка)

Локальная заглушка отвечает в формате OpenAI API, слушает только `127.0.0.1` и на один и тот же запрос дает один и тот же ответ.

```bash
uv run python -m xuse.farm.stub_llm --port 8765   # в отдельном терминале, Ctrl+C - остановить
```

`config/settings.json`:

```json
{"llm": {"base_url": "http://127.0.0.1:8765/v1", "api_key": "stub", "model": "stub"}}
```

- `OPENAI_API_KEY`, `OPENAI_BASE_URL` и `OPENAI_MODEL` из окружения и `.env` сильнее `settings.json`. Для заглушки `OPENAI_BASE_URL` должен быть не задан.
- Все тексты начинаются с `[STUB]`. **Farm никогда не отправляет такой текст в X**: запись сразу отменяется, это видно в `x-farm status`.
- **Лайки из пачки, собранной с заглушкой, настоящие**, а оценки у них выдуманные: перед подтверждением вычеркните лишнее или не подтверждайте пачку совсем.
- Пост с `generate`, получивший текст заглушки, уже не опубликуется: после перехода на настоящую LLM дайте ему новый `id`.
- Пост, попавший в пачку, повторно не предлагается.

Настоящая LLM: в `config/settings.json` укажите в `llm` свои `base_url` (для OpenAI уберите ключ `base_url`) и `model`, уберите `api_key`, а ключ впишите в `$X_USE_HOME/.env` как `OPENAI_API_KEY=...`.

## Ежедневная работа

```bash
uv run x-farm serve          # расписание, подтвержденное, очередь, флоу по run_at
uv run x-farm batches        # какие пачки ждут
uv run x-farm review <id>    # вычеркнуть лишнее и подтвердить один раз
uv run x-farm status         # очередь, исходы, паузы
```

| Команда | Что делает | Открывает X |
|---|---|---|
| `check` | проверяет конфиги | нет |
| `run <flow>` | собирает пачку сейчас | чтение |
| `work` | один проход и выход | да |
| `e2e --account <id> --live` | проверка на своем контенте | да |

`run`, `work`, `resolve`, `resume`, `e2e` не работают, пока запущен `serve` или MCP-сервер с тем же каталогом. `review` можно делать при работающем сервисе. Коды выхода: 0 успех, 1 сбой, 2 неверный ввод или конфиг. Логи идут в stderr.

Как это устроено:

- Чужое лайкается и комментируется только из подтвержденной пачки, дословно. Неподтвержденное за `approval_ttl_hours` отменяется.
- Пачка без `decision` просто ждет. Один чужой пост попадает в пачки один раз для всех аккаунтов.
- Свой пост уходит без подтверждения, пока он есть в `posts.json` с тем же `id`, аккаунтом и текстом. Опоздавшие больше чем на `max_late_hours` не публикуются.
- **Чтобы изменить пост, уже попавший в очередь, дайте ему новый `id`.** Старая запись отменится, а тот же `id` второй раз в очередь не ставится.
- Останавливать сервис лучше так: `kill <pid процесса x-farm>` (SIGTERM). Текущее действие завершится, новые не начнутся. Ctrl+C в терминале получает и браузер, поэтому действие в этот момент может остаться с неизвестным исходом.

## Сбои

**`unknown`: действие могло произойти.** Само оно никогда не повторяется. Откройте X, посмотрите, есть ли лайк, ответ или пост, и запишите увиденное командой из `x-farm status`:

```bash
uv run x-farm resolve <account> <action_id> sent       # в X это есть
uv run x-farm resolve <account> <action_id> not-sent   # в X этого нет
```

Ошибочное `not-sent` может привести к дублю. Три неразобранных исхода останавливают очередь аккаунта.

**Пауза.** X показал проверку, лимит, блокировку или страницу входа. Пауза постоянная: сама она не снимается. Откройте профиль в менеджере, разберитесь вручную, закройте браузер, затем:

```bash
uv run x-farm resume <account>
```

| Что случилось | Что происходит |
|---|---|
| Выключен VPN, не английский | Проход аккаунта не начинается, записи ждут; повтор через 15 минут |
| Нет входа | Постоянная пауза, повтора нет: войдите вручную и выполните `x-farm resume <account>` |
| VPN пропал между действиями | Текущая запись становится `failed` и повторно не ставится (своему посту нужен новый `id`), остальные ждут; повтор через 15 минут |
| X отклонил запрос (`rejected_by_x`) | Эта запись `failed`, остальные ждут; повтор через 15 минут |
| Не прочитан ни один профиль | Флоу падает, пачка не создается |
| Конфиг испорчен при работе | Проходы пропускаются, пока его не исправят |
| LLM недоступна | Пачка не создается; на `generate` не больше трех попыток за запуск сервиса. Готовые посты и очередь работают |
| Профиль не закрылся | Сервис останавливается с кодом 1. Закройте браузер и запустите снова |
| Флоу упал по расписанию | Этот слот в том же процессе не повторяется; можно `x-farm run <flow>` |
| Испорчен файл пачки | Подтвержденное не ставится в очередь и флоу не идут, пока файл не убран из `data/batches` |

## E2E на своем контенте

Без `--live` команда только печатает план. С `--live` она публикует пост с `e2e_text` и меткой запуска, лайкает его, отвечает на него, затем удаляет ответ и пост. Из-за интервала записи прогон занимает несколько минут. Нужен остаток дневного лимита: 3 `post`, 1 `reply`, 1 `like`. Что не удалилось, будет напечатано ссылками.
