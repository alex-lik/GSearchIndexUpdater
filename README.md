# GSC Sitemap Indexer

Скрипт для массовой проверки индексации сайта через Google Search Console URL Inspection API с автоматической отправкой непроиндексированных страниц на переиндексацию в Google Indexing API.

## Возможности

- **Multi-site** — обрабатывает несколько сайтов за один запуск (из `.env`)
- Парсит sitemap.xml (поддерживает sitemapindex, .gz, news/video/image sitemaps)
- Проверяет каждый URL через Google Search Console API
- **Автоотправка на индексацию** — непроиндексированные URL автоматически отправляются в Google Indexing API
- **База данных** — кэширует статус индексации, не проверяет повторно проиндексированные URL
- **Русские статусы** — отображает статусы индексации на русском языке
- Сохраняет JSON-отчёт для каждого сайта
- Dry-run режим (только проверка, без отправки)
- Лимит на количество URL

## Подготовка (один раз)

1. **Google Cloud Console** — https://console.cloud.google.com/
2. Создай проект или выбери существующий
3. **APIs & Services → Library** — включи:
   - `Google Search Console API`
   - `Web Search Indexing API`
4. **Credentials → Create Credentials → Service Account**
   - Скачай JSON-ключ → сохрани как `service_account.json`
5. Скопируй email сервисного аккаунта
6. **Search Console → Настройки → Пользователи**
   - Добавь email сервисного аккаунта с правами **"Владелец"** (Owner)

## Установка

```bash
git clone <repo-url>
cd GSearchIndexUpdater
pip install -r requirements.txt
```

## Конфигурация

Скопируй `.env.example` в `.env` и заполни свои данные:

```bash
cp .env.example .env
```

### Формат `.env`

```ini
# Список сайтов через запятую
SITE_NAMES=site1,site2

# Сайт site1
site1_URL=https://example.com
site1_SITEMAP=https://example.com/sitemap.xml
# site1_SA=service_account.json    # если не указан — берётся DEFAULT_SA

# Сайт site2
site2_URL=https://another-example.com
site2_SITEMAP=                      # пусто = авто-поиск через homepage
site2_SA=another_service_account.json

# Общие настройки
DEFAULT_SA=service_account.json     # SA-файл по умолчанию
REQUEST_DELAY=1.5                   # сек между запросами к GSC API
DRY_RUN=false                       # true = только проверка, без отправки
LIMIT=                              # пусто = все URL из sitemap
DB_PATH=index_status.db             # БД кэша статусов
REPORTS_DIR=reports                 # папка JSON-отчётов (в .gitignore)
CACHE_TTL_DAYS=30                   # перезаверять PASS-кэш старше N дней
GSC_DAILY_LIMIT=2000                # предохранитель квоты GSC inspect/сутки
INDEXING_DAILY_LIMIT=200            # предохранитель квоты Indexing API/сутки
```

### Правила именования переменных для сайтов

Для каждого сайта из `SITE_NAMES` нужно определить:
- `<ИМЯ>_URL` — URL сайта (как в Search Console) — **обязательно**
- `<ИМЯ>_GSC_PROPERTY` — property в Search Console (напр. `sc-domain:example.com`) — **обязательно на практике**; без него используется `<ИМЯ>_URL`
- `<ИМЯ>_SITEMAP` — URL sitemap (парсится именно этот URL; если не указан — ищется через robots.txt) — опционально
- `<ИМЯ>_SA` — путь к JSON-ключу сервисного аккаунта (если не указан — берётся `DEFAULT_SA`) — опционально

## Запуск

```bash
# Все сайты из .env
python main.py

# Только указанные сайты (из .env)
python main.py --sites site1
python main.py --sites site1,site2

# Один сайт напрямую (без .env)
python main.py --site https://example.com --sitemap https://example.com/sitemap.xml

# Dry-run (только проверка, без отправки)
python main.py --dry-run

# Лимит URL
python main.py --limit 50

# Указать service-account файл
python main.py --sa my_key.json
```

### Все аргументы CLI

| Аргумент | Описание |
|----------|----------|
| `--site` | URL одного сайта (переопределяет `.env`) |
| `--sitemap` | URL sitemap.xml (если не указан — автопоиск) |
| `--sa` | Путь к JSON-ключу сервисного аккаунта |
| `--sites` | Имена сайтов через запятую из `.env` (site1,site2) |
| `--limit` | Ограничить количество проверяемых URL |
| `--dry-run` | Только проверка, без отправки на индексацию |

## Результат

Для каждого сайта создаётся JSON-отчёт в папке `reports/` (в гитигноре) в формате:

```
reports/gsc_report_<site_name>_<YYYYMMDD_HHMMSS>.json
```

Пример структуры:

```json
{
  "site_name": "mysite",
  "site": "https://example.com/",
  "checked_at": "20260615_112700",
  "total": 150,
  "indexed": 120,
  "submitted": 25,
  "failed": 5,
  "dry_run": false,
  "urls": [
    {
      "url": "https://example.com/page",
      "verdict": "PASS",
      "coverage_state": "Submitted and indexed",
      "last_crawl": "2026-06-14T10:00:00Z",
      "action": "already_indexed"
    }
  ]
}
```

## Как работает

1. **Парсит sitemap** — заданный `_SITEMAP` парсится как есть (включая вложенные sitemapindex и .gz); без него sitemap ищется через robots.txt
2. **Проверяет кэш** — если URL уже был проиндексирован (verdict = PASS) и запись свежее `CACHE_TTL_DAYS`, берёт из базы и пропускает проверку
3. **Проверяет через GSC API** — для новых/протухших URL запрашивает статус индексации (транзитные ошибки повторяются до 2 раз)
4. **Отправляет на индексацию** — если URL не в индексе и не закрыт для индексации (noindex/robots/404/redirect/дубликат), отправляет в Google Indexing API; для «закрытых» по устаревшему краулу GSC страница дополнительно проверяется вживую
5. **Сохраняет результат** — записывает статус в БД и JSON-отчёт; в конце печатаются списки отправленных / требующих отправки / ошибочных / пропущенных URL

## Важно

- **Квота Indexing API** — 200 запросов/сутки на проект Google Cloud; скрипт ограничивает отправки локальным предохранителем `INDEXING_DAILY_LIMIT`, а при фактической ошибке quota/429 от Google останавливает отправки до следующего запуска (остальные URL попадут в список «требуют отправки»)
- **Квота GSC API** — URL Inspection: 2000 запросов/сутки на property; предохранитель — `GSC_DAILY_LIMIT`, при ошибке quota/429 проверки останавливаются до следующего запуска
- **Не для всех страниц** — Google Indexing API официально предназначен для JobPosting и BroadcastEvent, для обычных страниц результат не гарантирован
- **Dry-run режим** — `--dry-run` проверяет статус без отправки на индексацию
- Если нужно обработать больше 200 URL — разбей запуски с `--limit`
- Файлы `.env` и `service_account*.json` добавлены в `.gitignore` — они не попадут в репозиторий
- Для каждого сайта можно использовать свой service-account файл
- База данных `index_status.db` хранит кэш статусов URL — проиндексированные страницы не проверяются повторно
