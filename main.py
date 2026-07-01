"""
GSC Sitemap Indexer
═════════════════════════════════════════════════════════════════
Что делает:
  1. Читает конфигурацию из .env (один или несколько сайтов)
  2. Парсит sitemap.xml (в т.ч. вложенные sitemapindex, .gz)
  3. Проверяет каждый URL через Google Search Console URL Inspection API
  4. Сохраняет JSON-отчёт с результатами (для каждого сайта отдельно)

ВАЖНО:
  - homepage_url (из _URL) используется для sitemap-парсинга
  - gsc_property (из _GSC_PROPERTY) используется для URL Inspection API
  - Google Indexing API официально предназначен только для страниц с
    JobPosting и BroadcastEvent в VideoObject, поэтому отправка обычных
    страниц в него не является надёжным способом ускорять индексацию.

ПОДГОТОВКА (один раз):
  1. https://console.cloud.google.com/ → создай проект
  2. APIs & Services → Library → включи:
         - "Google Search Console API"
  3. Credentials → Create Credentials → Service Account
     → Скачай JSON-ключ → сохрани как "service_account.json"
  4. Скопируй email сервисного аккаунта
  5. Search Console → Настройки → Пользователи → добавь email с правами "Владелец"

УСТАНОВКА:
  pip install -r requirements.txt

ЗАПУСК:
  python main.py                             # все сайты из .env
  python main.py --sites site1               # только site1
  python main.py --sites site1,site2         # только указанные
  python main.py --dry-run                   # только проверка, без отправки
  python main.py --limit 50                  # проверить только первые 50 URL
═══════════════════════════════════════════════════════════════════
"""

import json
import sqlite3
import time
import os
import sys
import argparse
from datetime import datetime

from dotenv import load_dotenv
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from usp.tree import sitemap_tree_for_homepage

# ══════════════════════════════════════════════════════════════════
#  🗄️  БАЗА ДАННЫХ ДЛЯ ОТСЛЕЖИВАНИЯ ИНДЕКСАЦИИ
# ══════════════════════════════════════════════════════════════════

DB_PATH = os.getenv("DB_PATH", "index_status.db")

VERDICT_RU = {
    "PASS": "✅ Проиндексировано",
    "FAIL": "❌ Не в индексе",
    "NEUTRAL": "⚠️  Отказ (noindex/robots)",
    "VERDICT_UNSPECIFIED": "❓ Нет данных",
}

COVERAGE_RU = {
    "Submitted and indexed": "Отправлено и проиндексировано",
    "Indexed, not submitted in sitemap": "В индексе, не из sitemap",
    "Crawled - currently not indexed": "Краул: не проиндексирован",
    "Crawled - currently indexed": "Краул: проиндексирован",
    "Discovered - currently not indexed": "Обнаружен, не проиндексирован",
    "Duplicate, submitted URL not selected as canonical": "Дубликат, не выбран каноническим",
    "Duplicate, Google chose different canonical than user": "Дубликат, другой канонический",
    "Error": "Ошибка",
    "Not in index": "Не в индексе",
    "Submitted URL has crawl only": "Только краул",
    "Submitted URL marked 'noindex'": "Отправлен с noindex",
    "Submitted URL blocked by robots.txt": "Заблокирован robots.txt",
    "Submitted URL seems to be a Soft 404": "Похоже на Soft 404",
    "Submitted URL has crawl anomaly": "Аномалия краула",
}


def init_db():
    """Создаёт таблицу для хранения статусов URL."""
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS url_status (
            url TEXT PRIMARY KEY,
            verdict TEXT,
            coverage_state TEXT,
            last_crawl TEXT,
            checked_at TEXT
        )
        """
    )
    conn.commit()
    conn.close()


def get_cached_status(url: str) -> dict | None:
    """Возвращает сохранённый статус URL из БД, если есть."""
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        "SELECT verdict, coverage_state, last_crawl, checked_at FROM url_status WHERE url = ?",
        (url,),
    )
    row = cur.fetchone()
    conn.close()
    if row:
        return {
            "verdict": row[0],
            "coverage_state": row[1],
            "last_crawl": row[2],
            "checked_at": row[3],
        }
    return None


def save_status(url: str, data: dict):
    """Сохраняет статус URL в БД."""
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        """
        INSERT OR REPLACE INTO url_status (url, verdict, coverage_state, last_crawl, checked_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (
            url,
            data.get("verdict"),
            data.get("coverage_state"),
            data.get("last_crawl"),
            datetime.now().isoformat(),
        ),
    )
    conn.commit()
    conn.close()

# ══════════════════════════════════════════════════════════════════
#  ⚙️  ЗАГРУЗКА .env
# ══════════════════════════════════════════════════════════════════

load_dotenv()

# ── Дефолтные значения ──────────────────────────────────────────
DEFAULT_DRY_RUN      = os.getenv("DRY_RUN", "false").strip().lower() == "true"
DEFAULT_LIMIT_STR    = os.getenv("LIMIT", "").strip()
DEFAULT_LIMIT        = int(DEFAULT_LIMIT_STR) if DEFAULT_LIMIT_STR else None
REQUEST_DELAY        = float(os.getenv("REQUEST_DELAY", "1.5"))
DEFAULT_SA           = os.getenv("DEFAULT_SA", "service_account.json")

# ── Парсим список сайтов из .env ────────────────────────────────
SITE_NAMES_ENV = os.getenv("SITE_NAMES", "").strip()
SITES_FROM_ENV = {}

if SITE_NAMES_ENV:
    for name in [n.strip() for n in SITE_NAMES_ENV.split(",") if n.strip()]:
        url      = os.getenv(f"{name}_URL", "").strip()
        sitemap  = os.getenv(f"{name}_SITEMAP", "").strip() or None
        gsc_prop = os.getenv(f"{name}_GSC_PROPERTY", "").strip() or None
        sa       = os.getenv(f"{name}_SA", "").strip() or DEFAULT_SA
        if url:
            SITES_FROM_ENV[name] = {
                "url": url.rstrip("/") + "/",
                "sitemap": sitemap,
                "gsc_property": gsc_prop,
                "sa": sa,
            }


# ══════════════════════════════════════════════════════════════════
#  🔐  АВТОРИЗАЦИЯ
# ══════════════════════════════════════════════════════════════════

def get_gsc_service(sa_file: str):
    if not os.path.exists(sa_file):
        print(f"❌  Файл '{sa_file}' не найден.")
        print("    Скачай JSON-ключ сервисного аккаунта из Google Cloud Console.")
        sys.exit(1)

    gsc_creds = service_account.Credentials.from_service_account_file(
        sa_file,
        scopes=["https://www.googleapis.com/auth/webmasters.readonly"],
    )

    return build("searchconsole", "v1", credentials=gsc_creds)


def get_indexing_service(sa_file: str):
    if not os.path.exists(sa_file):
        print(f"❌  Файл '{sa_file}' не найден.")
        print("    Скачай JSON-ключ сервисного аккаунта из Google Cloud Console.")
        sys.exit(0)

    gsc_creds = service_account.Credentials.from_service_account_file(
        sa_file,
        scopes=["https://www.googleapis.com/auth/indexing"],
    )

    return build("indexing", "v1", credentials=gsc_creds)


# ══════════════════════════════════════════════════════════════════
#  🗺️  ПАРСИНГ SITEMAP
# ══════════════════════════════════════════════════════════════════

def fetch_urls_from_sitemap(homepage_url: str, sitemap_url: str | None = None) -> list[str]:
    """
    Извлекает все URL из sitemap.
    Поддерживает: sitemapindex, urlset, .xml.gz, news/video/image sitemaps.
    Если sitemap_url не задан — ищет автоматически через homepage.
    """
    target = sitemap_url if sitemap_url else homepage_url

    print(f"🗺️  Парсинг sitemap: {target}")
    print("    (поддерживаются вложенные sitemapindex и .gz-форматы)\n")

    try:
        tree  = sitemap_tree_for_homepage(target)
        urls  = [page.url for page in tree.all_pages() if page.url]
        return urls
    except Exception as e:
        print(f"❌  Ошибка парсинга sitemap: {e}")
        sys.exit(1)


# ══════════════════════════════════════════════════════════════════
#  🔍  ПРОВЕРКА ИНДЕКСАЦИИ
# ══════════════════════════════════════════════════════════════════

def check_indexing_status(gsc_service, site_url: str, inspect_url: str) -> dict:
    """
    Проверяет статус URL через GSC URL Inspection API.

    verdict:
      PASS    → проиндексирован
      FAIL    → не в индексе
      NEUTRAL → noindex / мета-тег / robots
      VERDICT_UNSPECIFIED → нет данных
    """
    try:
        response = gsc_service.urlInspection().index().inspect(
            body={"inspectionUrl": inspect_url, "siteUrl": site_url}
        ).execute()

        idx = response.get("inspectionResult", {}).get("indexStatusResult", {})

        return {
            "ok":             True,
            "is_indexed":     idx.get("verdict") == "PASS",
            "verdict":        idx.get("verdict", "VERDICT_UNSPECIFIED"),
            "coverage_state": idx.get("coverageState", "—"),
            "last_crawl":     idx.get("lastCrawlTime"),
            "robots_txt":     idx.get("robotsTxtState", "—"),
            "indexing_state": idx.get("indexingState", "—"),
        }

    except HttpError as e:
        msg = json.loads(e.content).get("error", {}).get("message", str(e))
        return {"ok": False, "is_indexed": False, "error": msg}
    except Exception as e:
        return {"ok": False, "is_indexed": False, "error": str(e)}


# ══════════════════════════════════════════════════════════════════
#  📊  ПРОГРЕСС-БАР
# ══════════════════════════════════════════════════════════════════

def submit_url_for_indexing(indexing_service, url: str) -> dict:
    """
    Отправляет URL на индексацию через Google Indexing API.
    Поддерживаются типы: URL_UPDATED, URL_DELETED.
    """
    try:
        body = {
            "url": url,
            "type": "URL_UPDATED",
        }
        response = indexing_service.urlNotifications().publish(body=body).execute()
        return {"ok": True, "response": response}
    except HttpError as e:
        msg = json.loads(e.content).get("error", {}).get("message", str(e))
        return {"ok": False, "error": msg}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def progress_bar(current: int, total: int, width: int = 30) -> str:
    filled = int(width * current / total) if total else 0
    bar    = "█" * filled + "░" * (width - filled)
    pct    = int(100 * current / total) if total else 0
    return f"[{bar}] {pct}% ({current}/{total})"


# ══════════════════════════════════════════════════════════════════
#  🚀  ОСНОВНАЯ ЛОГИКА (один сайт)
# ══════════════════════════════════════════════════════════════════

def process_site(
    site_name: str,
    homepage_url: str,
    sitemap_url: str | None,
    gsc_property: str | None,
    sa_file: str,
    dry_run: bool,
    limit: int | None,
):
    print(f"\n{'═'*62}")
    print(f"  🌐 Сайт: {site_name}  ({homepage_url})")
    if gsc_property:
        print(f"  🔍 GSC Property: {gsc_property}")
    print(f"{'═'*62}\n")

    init_db()
    gsc_service = get_gsc_service(sa_file)
    all_urls = fetch_urls_from_sitemap(homepage_url, sitemap_url)

    indexing_service = None
    if not dry_run:
        try:
            indexing_service = get_indexing_service(sa_file)
        except Exception as e:
            print(f"⚠️  Indexing API недоступен: {e}")
            print("    Переключаюсь в режим только проверки.")

    if not all_urls:
        print("⚠️  Sitemap не содержит URL. Пропускаем.")
        return

    urls  = all_urls[:limit] if limit else all_urls
    total = len(urls)
    indexed = failed = submitted = 0
    report = []

    print(f"{'═'*62}")
    print(f"  GSC Sitemap Indexer  |  {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"  Сайт: {homepage_url}")
    print(f"  SA-файл: {sa_file}")
    print(f"  Найдено URL в sitemap: {len(all_urls)}")
    if limit:  print(f"  Лимит: первые {limit} URL")
    print(f"{'═'*62}\n")

    for i, url in enumerate(urls, 1):
        print(progress_bar(i - 1, total))
        print(f"[{i:>{len(str(total))}}/{total}] {url}")

        # Проверяем кэш: если страница уже проиндексирована — пропускаем
        cached = get_cached_status(url)
        if cached and cached.get("verdict") == "PASS":
            print(f"         {VERDICT_RU.get('PASS', '✅ Проиндексировано')} (из кэша)")
            entry = {
                "url": url,
                "verdict": cached["verdict"],
                "coverage_state": cached["coverage_state"],
                "last_crawl": cached["last_crawl"],
                "action": "already_indexed",
                "from_cache": True,
            }
            report.append(entry)
            indexed += 1
            print()
            time.sleep(REQUEST_DELAY)
            continue

        status = check_indexing_status(gsc_service, gsc_property or homepage_url, url)

        if not status["ok"]:
            err = status.get("error", "unknown error")
            print(f"         ⚠️  Ошибка: {err}\n")
            failed += 1
            report.append({"url": url, "action": "check_error", "error": err})
            time.sleep(REQUEST_DELAY)
            continue

        verdict_ru = VERDICT_RU.get(status["verdict"], status["verdict"])
        coverage_ru = COVERAGE_RU.get(status["coverage_state"], status["coverage_state"])

        v_icon = "✅" if status["is_indexed"] else "❌"
        print(f"         {v_icon} {verdict_ru:<28} {coverage_ru}")
        if status["last_crawl"]:
            print(f"         🕷️  Краул: {status['last_crawl']}")

        entry = {
            "url":            url,
            "verdict":        status["verdict"],
            "coverage_state": status["coverage_state"],
            "last_crawl":     status["last_crawl"],
        }

        if not status["is_indexed"]:
            entry["action"] = "not_indexed"
            # Отправляем на индексацию, если не dry-run
            if indexing_service:
                print("         📤 Отправка на переиндексацию...")
                submit_result = submit_url_for_indexing(indexing_service, url)
                if submit_result["ok"]:
                    print(f"         ✅ Отправлено на индексацию")
                    entry["submitted"] = True
                    submitted += 1
                else:
                    err = submit_result.get("error", "unknown error")
                    print(f"         ⚠️  Ошибка отправки: {err}")
                    entry["submit_error"] = err
        else:
            entry["action"] = "already_indexed"
            indexed += 1

        report.append(entry)
        print()

        # Сохраняем результат в БД, чтобы не проверять повторно
        save_status(url, entry)
        time.sleep(REQUEST_DELAY)

    print(progress_bar(total, total))
    print(f"\n{'═'*62}")
    print(f"  📊 Итоговый результат — {site_name}:")
    print(f"     Всего URL проверено:   {total}")
    print(f"     ✅ Проиндексировано:   {indexed}")
    print(f"     ❌ Не в индексе:       {total - indexed - failed - submitted}")
    print(f"     📤 Отправлено:         {submitted}")
    print(f"     ⚠️  Ошибки:             {failed}")
    print(f"{'═'*62}\n")

    ts   = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = f"gsc_report_{site_name}_{ts}.json"
    with open(path, "w", encoding="utf-8") as f:
        json.dump(
            {
                "site_name": site_name,
                "site": homepage_url,
                "gsc_property": gsc_property,
                "sa_file": sa_file,
                "checked_at": ts,
                "total": total,
                "indexed": indexed,
                "submitted": submitted,
                "failed": failed,
                "urls": report,
            },
            f, ensure_ascii=False, indent=2, default=str,
        )
    print(f"💾 Отчёт сохранён: {path}\n")


# ══════════════════════════════════════════════════════════════════
#  🚀  ЗАПУСК ПО ВСЕМ САЙТАМ
# ══════════════════════════════════════════════════════════════════

def run_all(sites: dict, dry_run: bool, limit: int | None):
    if not sites:
        print("⚠️  Нет сайтов для обработки.")
        print("   Укажи SITE_NAMES в .env или используй --sites.")
        sys.exit(0)

    print(f"{'█'*62}")
    print(f"  МУЛЬТИ-САЙТ ЗАПУСК | {len(sites)} сайт(ов)")
    print(f"{'█'*62}")

    for name, cfg in sites.items():
        process_site(
            site_name   = name,
            homepage_url = cfg["url"],
            sitemap_url  = cfg["sitemap"],
            gsc_property = cfg.get("gsc_property"),
            sa_file     = cfg["sa"],
            dry_run     = dry_run,
            limit       = limit,
        )

    print(f"\n{'█'*62}")
    print(f"  ✅ ВСЕ САЙТЫ ОБРАБОТАНЫ")
    print(f"{'█'*62}\n")


# ══════════════════════════════════════════════════════════════════
#  CLI
# ══════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description=(
            "Парсит sitemap, проверяет индексацию, "
            "отправляет непроиндексированные URL в Google. "
            "Читает настройки из .env (если не указаны аргументы)."
        )
    )
    parser.add_argument("--site",
        help="URL одного сайта (переопределяет .env)")
    parser.add_argument("--sitemap",
        help="URL sitemap.xml (если не указан — ищется автоматически)")
    parser.add_argument("--sa",
        help="Путь к JSON-ключу сервисного аккаунта")
    parser.add_argument("--sites",
        help="Имена сайтов через запятую (из .env), напр. site1,site2")
    parser.add_argument("--limit",   type=int,
        help="Ограничить количество проверяемых URL")
    parser.add_argument("--dry-run", action="store_true",
        help="Только проверить, НЕ отправлять на индексацию")

    args = parser.parse_args()

    # ── Приоритет: CLI → .env → дефолты ──────────────────────────
    dry_run = args.dry_run or DEFAULT_DRY_RUN
    limit   = args.limit if args.limit is not None else DEFAULT_LIMIT

    # ── Сценарий 1: передан --site (один сайт из CLI) ────────────
    if args.site:
        site_url = args.site.rstrip("/") + "/"
        sa_file  = args.sa or DEFAULT_SA
        sitemap  = args.sitemap
        run_all(
            sites = {"cli_site": {"url": site_url, "sitemap": sitemap, "gsc_property": None, "sa": sa_file}},
            dry_run = dry_run,
            limit   = limit,
        )
        sys.exit(0)

    # ── Сценарий 2: передан --sites (фильтр по именам из .env) ───
    if args.sites:
        names = [n.strip() for n in args.sites.split(",") if n.strip()]
        sites = {}
        for name in names:
            if name in SITES_FROM_ENV:
                cfg = SITES_FROM_ENV[name].copy()
                if args.sa:
                    cfg["sa"] = args.sa
                if args.sitemap:
                    cfg["sitemap"] = args.sitemap
                sites[name] = cfg
            else:
                print(f"⚠️  Сайт '{name}' не найден в .env. Пропускаем.")
        if not sites:
            print("❌  Нет сайтов для обработки. Проверь --sites или .env")
            sys.exit(1)
        run_all(sites, dry_run=dry_run, limit=limit)
        sys.exit(0)

    # ── Сценарий 3: сайты из .env (ни --site, ни --sites не заданы)
    if not SITES_FROM_ENV:
        print("⚠️  Нет сайтов для обработки.")
        print("   Укажи SITE_NAMES в .env или используй --site / --sites.")
        sys.exit(0)

    sites = {}
    for name, cfg in SITES_FROM_ENV.items():
        cfg = cfg.copy()
        if args.sa:
            cfg["sa"] = args.sa
        if args.sitemap:
            cfg["sitemap"] = args.sitemap
        sites[name] = cfg

    run_all(sites, dry_run=dry_run, limit=limit)