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
         - "Google Search Console API"  (проверка статуса)
         - "Web Search Indexing API"   (отправка URL на переиндексацию)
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
import re
import sqlite3
import time
import os
import sys
import argparse
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta

from dotenv import load_dotenv
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from usp.fetch_parse import SitemapFetcher
from usp.objects.sitemap import InvalidSitemap
from usp.tree import sitemap_tree_for_homepage

# ══════════════════════════════════════════════════════════════════
#  🗄️  БАЗА ДАННЫХ ДЛЯ ОТСЛЕЖИВАНИЯ ИНДЕКСАЦИИ
# ══════════════════════════════════════════════════════════════════

load_dotenv()

DB_PATH = os.getenv("DB_PATH", "index_status.db")
REPORTS_DIR = os.getenv("REPORTS_DIR", "reports")


def _env_int_or_none(name: str) -> int | None:
    raw = os.getenv(name, "").strip()
    if not raw:
        return None
    try:
        value = int(raw)
    except ValueError:
        print(f"⚠️  {name}={raw!r} не является числом, игнорирую.")
        return None
    if value <= 0:
        print(f"⚠️  {name}={value} должно быть положительным, игнорирую.")
        return None
    return value


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        print(f"⚠️  {name}={raw!r} не является числом, беру {default}.")
        return default


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        print(f"⚠️  {name}={raw!r} не является числом, беру {default}.")
        return default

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

# Маркеры coverage_state, при которых страница закрыта от индексации
# и отправлять её в Indexing API бессмысленно.
BLOCKED_COVERAGE_MARKERS = (
    "noindex",
    "robots",
    "blocked",
    "404",
    "redirect",
    "duplicate",
    "canonical",
    "alternate page",
    "soft 404",
    "forbidden",
    "unauthorized",
    "access denied",
    "error",
    "anomaly",
)


def is_blocked_from_indexing(
    coverage_state: str | None,
    robots_txt: str | None = None,
    indexing_state: str | None = None,
) -> tuple[bool, str]:
    """Проверяет, закрыта ли страница от индексации.

    Возвращает (закрыта: bool, причина: str).
    Пустая причина — страница открыта, её можно отправлять на индексацию.
    """
    cov = (coverage_state or "").strip()
    cov_low = cov.lower()

    for marker in BLOCKED_COVERAGE_MARKERS:
        if marker in cov_low:
            return True, cov or marker

    rt = (robots_txt or "").strip()
    if rt and rt not in ("—", "-", "VERDICT_UNSPECIFIED", ""):
        if "BLOCK" in rt.upper():
            return True, f"robots.txt: {rt}"

    ist = (indexing_state or "").strip()
    if ist and ist not in ("—", "-", "VERDICT_UNSPECIFIED", ""):
        low = ist.lower()
        if "block" in low or "noindex" in low:
            return True, ist

    return False, ""


def _same_page(a: str, b: str) -> bool:
    """Считает два URL одной страницей, игнорируя схему, www и завершающий слеш."""
    def norm(u: str):
        p = urllib.parse.urlsplit(u)
        host = (p.hostname or "").lower()
        if host.startswith("www."):
            host = host[4:]
        port = p.port
        if (p.scheme.lower(), port) in (("http", 80), ("https", 443)):
            port = None
        return host, port, urllib.parse.unquote(p.path or "/").rstrip("/")
    try:
        return norm(a) == norm(b)
    except Exception:
        return a.rstrip("/") == b.rstrip("/")


def _robots_tokens(text: str) -> set[str]:
    return {t for t in re.split(r"[^a-z]+", (text or "").lower()) if t}


def fetch_live_robots(url: str, timeout: int = 20) -> dict:
    """Проверяет страницу вживую: 200, без редиректа на другую страницу и без noindex.

    Нужно, т.к. данные GSC-краула могут быть старыми: страницу уже
    могли открыть для индексации, а GSC всё ещё помнит старый noindex/404.
    Учитывает meta robots/googlebot с токенами noindex|none и X-Robots-Tag.
    Возвращает dict: ok, status, final_url, robots_meta, x_robots, note.
    """
    try:
        req = urllib.request.Request(
            url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
        )
        resp = urllib.request.urlopen(req, timeout=timeout)
        status = getattr(resp, "status", 200)
        final_url = resp.geturl()
        x_robots = (resp.headers.get("X-Robots-Tag") or "").strip()
        html = resp.read(1_000_000).decode("utf-8", errors="replace")
        meta = ""
        blocked_meta = False
        for tag in re.findall(r"<meta[^>]+>", html, re.I):
            name_m = re.search(r"\bname\s*=\s*[\"']([^\"']+)", tag, re.I)
            content_m = re.search(r"\bcontent\s*=\s*[\"']([^\"']+)", tag, re.I)
            name = (name_m.group(1).strip().lower() if name_m else "")
            content = (content_m.group(1).strip() if content_m else "")
            if name in ("robots", "googlebot") or (not name and "robots" in tag.lower()):
                if content and not meta:
                    meta = content
                tokens = _robots_tokens(content)
                if "noindex" in tokens or "none" in tokens:
                    blocked_meta = True
        base = {"status": status, "final_url": final_url,
                "robots_meta": meta, "x_robots": x_robots}
        x_tokens = _robots_tokens(x_robots)
        if blocked_meta or "noindex" in x_tokens or "none" in x_tokens:
            return {**base, "ok": False, "note": f"noindex вживую ({meta or x_robots})"}
        if not _same_page(final_url, url):
            return {**base, "ok": False, "note": f"redirect -> {final_url}"}
        if status != 200:
            return {**base, "ok": False, "note": f"HTTP {status}"}
        redir_note = f"redirect-equivalent -> {final_url}; " if final_url != url else ""
        return {**base, "ok": True, "note": f"{redir_note}index вживую ({meta or 'no robots meta'})"}
    except urllib.error.HTTPError as e:
        return {"ok": False, "status": e.code, "final_url": e.geturl() or url,
                "robots_meta": "", "x_robots": "", "note": f"HTTP {e.code}"}
    except Exception as e:
        return {"ok": False, "status": None, "final_url": url,
                "robots_meta": "", "x_robots": "", "note": f"live-check error: {e}"}


def init_db():
    """Создаёт таблицу для хранения статусов URL."""
    parent = os.path.dirname(os.path.abspath(DB_PATH))
    if parent:
        os.makedirs(parent, exist_ok=True)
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


def _is_cache_fresh(cached: dict, ttl_days: int) -> bool:
    """True, если запись PASS не старше ttl_days (иначе нужна перепроверка)."""
    if ttl_days < 0:
        return False
    checked_at = cached.get("checked_at")
    if not checked_at:
        return False
    try:
        checked = datetime.fromisoformat(str(checked_at).replace("Z", "+00:00"))
    except ValueError:
        return False
    if checked.tzinfo is not None:
        checked = checked.replace(tzinfo=None)
    return (datetime.now() - checked) <= timedelta(days=ttl_days)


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

# ── Дефолтные значения (.env уже загружен выше) ─────────────────
DEFAULT_DRY_RUN      = os.getenv("DRY_RUN", "false").strip().lower() == "true"
DEFAULT_LIMIT        = _env_int_or_none("LIMIT")
REQUEST_DELAY        = max(0.0, _env_float("REQUEST_DELAY", 1.5))
DEFAULT_SA           = os.getenv("DEFAULT_SA", "service_account.json")
CACHE_TTL_DAYS       = max(0, _env_int("CACHE_TTL_DAYS", 30))
GSC_DAILY_LIMIT      = max(1, _env_int("GSC_DAILY_LIMIT", 2000))
INDEXING_DAILY_LIMIT = max(1, _env_int("INDEXING_DAILY_LIMIT", 200))

# Счётчики в пределах одного процесса (несколько сайтов делят квоту проекта)
_gsc_inspect_calls: dict[str, int] = {}
_indexing_attempts = 0
_indexing_stopped_reason = ""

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

def _load_sa_credentials(sa_file: str, scope: str):
    if not os.path.exists(sa_file):
        raise FileNotFoundError(
            f"Файл '{sa_file}' не найден. "
            "Скачай JSON-ключ сервисного аккаунта из Google Cloud Console."
        )
    return service_account.Credentials.from_service_account_file(sa_file, scopes=[scope])


def get_gsc_service(sa_file: str):
    gsc_creds = _load_sa_credentials(
        sa_file, "https://www.googleapis.com/auth/webmasters.readonly"
    )
    return build("searchconsole", "v1", credentials=gsc_creds)


def get_indexing_service(sa_file: str):
    gsc_creds = _load_sa_credentials(
        sa_file, "https://www.googleapis.com/auth/indexing"
    )

    # ВАЖНО:
    #  - имя API — "indexing", версия — "v3" (v1 не существует:
    #    с "v1" build() возвращает пустой Resource без urlNotifications,
    #    а отправка падает с "'Resource' object has no attribute 'urlNotifications'");
    #  - static_discovery=False обязателен — Indexing API отсутствует
    #    в статическом бандле google-api-python-client.
    return build("indexing", "v3", credentials=gsc_creds, static_discovery=False)


# ══════════════════════════════════════════════════════════════════
#  🗺️  ПАРСИНГ SITEMAP
# ══════════════════════════════════════════════════════════════════

def fetch_urls_from_sitemap(homepage_url: str, sitemap_url: str | None = None) -> list[str]:
    """
    Извлекает все URL из sitemap.
    Поддерживает: sitemapindex, urlset, .xml.gz, news/video/image sitemaps.
    Если sitemap_url не задан — ищет автоматически через homepage.
    """
    if sitemap_url:
        # Задан конкретный sitemap URL — парсим именно его (и вложенные),
        # без homepage-discovery через robots/известные пути.
        print(f"🗺️  Парсинг sitemap: {sitemap_url}")
        print("    (поддерживаются вложенные sitemapindex и .gz-форматы)\n")
        tree = SitemapFetcher(url=sitemap_url, recursion_level=0).sitemap()
        if isinstance(tree, InvalidSitemap):
            raise RuntimeError(f"Не удалось распарсить sitemap: {sitemap_url}")
        urls = [page.url for page in tree.all_pages() if page.url]
    else:
        print(f"🗺️  Поиск sitemap для сайта: {homepage_url}")
        print("    (сначала robots.txt, при необходимости — известные пути)\n")
        # Сначала только robots.txt (без проб известных путей, включая admin/*);
        # если там sitemap нет — тогда уже известные пути как fallback.
        tree = sitemap_tree_for_homepage(homepage_url, use_known_paths=False)
        urls = [page.url for page in tree.all_pages() if page.url]
        if not urls:
            tree = sitemap_tree_for_homepage(homepage_url, use_known_paths=True)
            urls = [page.url for page in tree.all_pages() if page.url]
    if not urls:
        raise RuntimeError(f"Sitemap не содержит URL: {sitemap_url or homepage_url}")
    return urls


def _http_error_message(e: HttpError) -> str:
    """Безопасно достаёт текст ошибки Google API (тело может быть не JSON)."""
    content = getattr(e, "content", None)
    if content:
        try:
            text = (
                content.decode("utf-8", errors="replace")
                if isinstance(content, (bytes, bytearray))
                else str(content)
            )
            data = json.loads(text)
            if isinstance(data, dict):
                err = data.get("error")
                if isinstance(err, dict) and err.get("message"):
                    return str(err["message"])
                if isinstance(err, str) and err:
                    return err
                if data.get("message"):
                    return str(data["message"])
        except Exception:
            pass
    return str(e) or repr(e)


def _is_quota_error(text: str) -> bool:
    """True для quota/rate-limit ошибок Google (429, quota exceeded и т.п.)."""
    low = (text or "").lower()
    return any(m in low for m in (
        "quota", "429", "rate limit", "ratelimit", "too many requests",
        "daily limit", "usage limit", "resource_exhausted", "resource exhausted",
    ))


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
        msg = _http_error_message(e)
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
        msg = _http_error_message(e)
        return {"ok": False, "error": msg}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def progress_bar(current: int, total: int, width: int = 30) -> str:
    if total <= 0:
        return f"[{'░' * width}] 0% (0/0)"
    ratio = min(max(current, 0), total) / total
    filled = int(width * ratio)
    pct = int(100 * ratio)
    bar = "█" * filled + "░" * (width - filled)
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
    global _indexing_attempts, _indexing_stopped_reason
    print(f"\n{'═'*62}")
    print(f"  🌐 Сайт: {site_name}  ({homepage_url})")
    if gsc_property:
        print(f"  🔍 GSC Property: {gsc_property}")
    print(f"{'═'*62}\n")

    def _close(svc) -> None:
        try:
            close = getattr(svc, "close", None)
            if callable(close):
                close()
        except Exception:
            pass

    init_db()
    try:
        gsc_service = get_gsc_service(sa_file)
    except Exception as e:
        print(f"❌  GSC API недоступен для сайта {site_name}: {e}")
        print("    Пропускаю этот сайт, остальные продолжат.")
        return

    indexing_service = None
    indexing_error = ""
    if not dry_run:
        try:
            indexing_service = get_indexing_service(sa_file)
            print("ℹ️  Indexing API официально для JobPosting/BroadcastEvent; "
                  "для обычных страниц Google может проигнорировать отправку.")
        except Exception as e:
            indexing_error = str(e) or repr(e)
            print(f"⚠️  Indexing API недоступен: {indexing_error}")
            print("    Включи 'Web Search Indexing API' в Google Cloud Console (APIs & Services → Library).")
            print("    Переключаюсь в режим только проверки: страницы будут проверены,")
            print("    а нуждающиеся в отправке — показаны списком в конце, но не отправлены.")
    else:
        print("ℹ️  Dry-run режим: отправка отключена, нуждающиеся страницы будут показаны списком в конце.")

    try:
        all_urls_raw = fetch_urls_from_sitemap(homepage_url, sitemap_url)
    except Exception as e:
        print(f"❌  Ошибка парсинга sitemap: {e}")
        print("    Пропускаю этот сайт, остальные продолжат.")
        _close(gsc_service)
        _close(indexing_service)
        return

    # Дедупликация с сохранением порядка: дубли в sitemap не должны дважды
    # расходовать квоты GSC/Indexing API.
    all_urls = list(dict.fromkeys(all_urls_raw))
    quota_property = gsc_property or homepage_url

    if not all_urls:
        print("⚠️  Sitemap не содержит URL. Пропускаем.")
        _close(gsc_service)
        _close(indexing_service)
        return

    urls  = all_urls[:max(limit, 0)] if limit is not None else all_urls
    total = len(urls)
    indexed = failed = submitted = submit_errors = blocked = 0
    pending: list[dict] = []          # нуждаются в отправке, но не отправлены (dry-run / нет API)
    submitted_list: list[dict] = []   # успешно отправлены
    submit_failed: list[dict] = []    # отправка attempted, но завершилась ошибкой
    blocked_list: list[dict] = []     # пропущены: закрыты от индексации
    report = []

    print(f"{'═'*62}")
    print(f"  GSC Sitemap Indexer  |  {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"  Сайт: {homepage_url}")
    print(f"  SA-файл: {sa_file}")
    print(f"  Найдено URL в sitemap: {len(all_urls)}")
    if len(all_urls_raw) != len(all_urls):
        print(f"  (в sitemap было {len(all_urls_raw)}, дублей убрано: {len(all_urls_raw) - len(all_urls)})")
    if limit is not None:  print(f"  Лимит: первые {limit} URL")
    print(f"{'═'*62}\n")

    for i, url in enumerate(urls, 1):
        print(progress_bar(i - 1, total))
        print(f"[{i:>{len(str(total))}}/{total}] {url}")

        # Проверяем кэш: свежий PASS пропускаем, протухший — перепроверяем
        cached = get_cached_status(url)
        if cached and cached.get("verdict") == "PASS" and _is_cache_fresh(cached, CACHE_TTL_DAYS):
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

        if _gsc_inspect_calls.get(quota_property, 0) >= GSC_DAILY_LIMIT:
            remaining = urls[i - 1:]
            print(f"⚠️  Локальный лимит GSC inspect ({GSC_DAILY_LIMIT}/сутки на property) исчерпан. "
                  f"Осталось непроверено: {len(remaining)} — повторите запуск завтра.")
            for rem_url in remaining:
                failed += 1
                report.append({
                    "url": rem_url,
                    "action": "check_error",
                    "error": f"GSC daily limit guard ({GSC_DAILY_LIMIT}) exceeded; rerun tomorrow",
                })
            break

        status = None
        quota_hit = False
        for attempt in range(3):
            _gsc_inspect_calls[quota_property] = _gsc_inspect_calls.get(quota_property, 0) + 1
            status = check_indexing_status(gsc_service, quota_property, url)
            if status["ok"]:
                break
            err_low = str(status.get("error", "")).lower()
            if _is_quota_error(err_low):
                # Квота кончилась: повторять бессмысленно, останавливаем проверки.
                quota_hit = True
                break
            transient = any(m in err_low for m in ("internal error", "timeout", "timed out", "temporar", "503"))
            if attempt >= 2 or not transient:
                break
            wait = REQUEST_DELAY * (attempt + 1) * 2
            print(f"         ↻ Транзитная ошибка GSC, повтор {attempt + 1}/2 через {wait:.1f}с…")
            time.sleep(wait)

        if quota_hit:
            err = status.get("error", "quota exceeded") if status else "quota exceeded"
            remaining = urls[i:]
            print(f"⚠️  Google вернул quota/429 по GSC: {err}")
            print(f"    Останавливаю проверки этого запуска. Непроверено: {len(remaining)} — повторите завтра.")
            failed += 1
            report.append({"url": url, "action": "check_error", "error": err})
            for rem_url in remaining:
                failed += 1
                report.append({
                    "url": rem_url,
                    "action": "check_error",
                    "error": "GSC quota exceeded (stopped); rerun tomorrow",
                })
            break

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
            closed, reason = is_blocked_from_indexing(
                status.get("coverage_state"),
                status.get("robots_txt"),
                status.get("indexing_state"),
            )
            send_it = not closed
            if closed:
                # GSC говорит "закрыта", но краул может быть старым:
                # проверяем страницу вживую. Дубликаты/каноникал не проверяем —
                # там отправка не поможет, нужен фикс canonical на сайте.
                cov_low = (status.get("coverage_state") or "").lower()
                if "duplicate" in cov_low or "canonical" in cov_low or "alternate page" in cov_low:
                    print(f"         ⏭️  Пропуск отправки: дубликат/canonical ({reason}) — отправка не поможет")
                else:
                    live = fetch_live_robots(url)
                    if live["ok"]:
                        print(f"         🔄 GSC-статус устарел ({reason}, краул: {status.get('last_crawl') or '—'}), "
                              f"вживую — {live['note']}. Отправляю...")
                        entry["stale_gsc_status"] = True
                        entry["live_check"] = live["note"]
                        send_it = True
                    else:
                        print(f"         ⏭️  Пропуск отправки: закрыта от индексации ({reason}; live: {live['note']})")
                if not send_it:
                    entry["action"] = "blocked"
                    entry["block_reason"] = reason
                    blocked += 1
                    blocked_list.append({
                        "url": url,
                        "coverage_state": status.get("coverage_state"),
                        "reason": reason,
                    })
            if send_it:
                # Страница открыта для индексации, но не в индексе — надо отправить
                entry["action"] = "needs_submit"
                if indexing_service and (_indexing_attempts >= INDEXING_DAILY_LIMIT or _indexing_stopped_reason):
                    cause = _indexing_stopped_reason or f"лимит Indexing API ({INDEXING_DAILY_LIMIT}/сутки на проект) исчерпан; повторите завтра"
                    print(f"         📋 Требует отправки (не отправлена: {cause})")
                    pending.append({
                        "url": url,
                        "coverage_state": status.get("coverage_state"),
                        "cause": cause,
                    })
                elif indexing_service:
                    _indexing_attempts += 1
                    print("         📤 Отправка на переиндексацию...")
                    submit_result = submit_url_for_indexing(indexing_service, url)
                    if submit_result["ok"]:
                        print(f"         ✅ Отправлено на индексацию")
                        entry["action"] = "submitted"
                        entry["submitted"] = True
                        submitted += 1
                        submitted_list.append({
                            "url": url,
                            "coverage_state": status.get("coverage_state"),
                        })
                    else:
                        err = submit_result.get("error", "unknown error")
                        print(f"         ⚠️  Ошибка отправки: {err}")
                        entry["submit_error"] = err
                        submit_errors += 1
                        submit_failed.append({
                            "url": url,
                            "coverage_state": status.get("coverage_state"),
                            "error": err,
                        })
                        if _is_quota_error(err):
                            _indexing_stopped_reason = "Google вернул quota/429 по Indexing API; отправка остановлена, повторите завтра"
                            print(f"         🛑 {_indexing_stopped_reason}")
                else:
                    cause = "dry-run" if dry_run else (
                        f"Indexing API недоступен: {indexing_error}" if indexing_error
                        else "Indexing API недоступен"
                    )
                    print(f"         📋 Требует отправки (не отправлена: {cause})")
                    pending.append({
                        "url": url,
                        "coverage_state": status.get("coverage_state"),
                        "cause": cause,
                    })
        else:
            entry["action"] = "already_indexed"
            indexed += 1

        report.append(entry)
        print()

        # Сохраняем результат в БД, чтобы не проверять повторно
        save_status(url, entry)
        time.sleep(REQUEST_DELAY)

    print(progress_bar(total, total))
    not_indexed_total = total - indexed - failed
    print(f"\n{'═'*62}")
    print(f"  📊 Итоговый результат — {site_name}:")
    print(f"     Всего URL проверено:   {total}")
    print(f"     ✅ Проиндексировано:   {indexed}")
    print(f"     ❌ Не в индексе всего: {not_indexed_total}")
    print(f"     📤 Отправлено:         {submitted}")
    print(f"     📋 Требуют отправки (не отправлены): {len(pending)}")
    print(f"     🚫 Закрыты от индексации (пропущены): {blocked}")
    print(f"     ⚠️  Ошибки проверки:    {failed}")
    if submit_errors:
        print(f"     ⚠️  Ошибки отправки:    {submit_errors}")
    if dry_run:
        print(f"     ℹ️  Режим: dry-run (только проверка)")
    elif indexing_service is None:
        print(f"     ℹ️  Режим: только проверка (Indexing API недоступен)")
    print(f"{'═'*62}\n")

    def _print_url_list(title: str, items: list[dict], extra_key: str = "coverage_state"):
        print(f"  {title} ({len(items)}):")
        if not items:
            print("     — нет —\n")
            return
        show = items if len(items) <= 200 else items[:200]
        for n, it in enumerate(show, 1):
            extra = it.get(extra_key, "")
            suffix = f"  —  {extra}" if extra else ""
            err = it.get("error") or it.get("cause") or ""
            if err:
                suffix += f"  [{err}]"
            print(f"     {n}. {it['url']}{suffix}")
        if len(items) > 200:
            print(f"     … и ещё {len(items) - 200} (полный список — в JSON-отчёте)")
        print()

    _print_url_list("📤 Отправлены на индексацию", submitted_list)
    _print_url_list("📋 Требуют отправки (не отправлены: dry-run / нет API)", pending)
    _print_url_list("⚠️ Не удалось отправить (ошибки отправки)", submit_failed)
    if blocked_list:
        print(f"  🚫 Закрыты от индексации, пропущены ({len(blocked_list)}):")
        show_b = blocked_list if len(blocked_list) <= 50 else blocked_list[:50]
        for n, it in enumerate(show_b, 1):
            print(f"     {n}. {it['url']}  —  {it.get('coverage_state', '')}")
        if len(blocked_list) > 50:
            print(f"     … и ещё {len(blocked_list) - 50} (полный список — в JSON-отчёте)")
        print()
    else:
        print("  🚫 Закрыты от индексации, пропущены (0):\n     — нет —\n")

    ts   = datetime.now().strftime("%Y%m%d_%H%M%S")
    os.makedirs(REPORTS_DIR, exist_ok=True)
    path = os.path.join(REPORTS_DIR, f"gsc_report_{site_name}_{ts}.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(
            {
                "site_name": site_name,
                "site": homepage_url,
                "gsc_property": gsc_property,
                "sa_file": sa_file,
                "checked_at": ts,
                "dry_run": dry_run,
                "indexing_available": indexing_service is not None,
                "indexing_error": indexing_error if indexing_service is None and not dry_run else "",
                "total": total,
                "indexed": indexed,
                "not_indexed_total": not_indexed_total,
                "submitted": submitted,
                "submitted_list": submitted_list,
                "pending_submit": pending,
                "blocked": blocked,
                "blocked_list": blocked_list,
                "failed": failed,
                "submit_errors": submit_errors,
                "submit_failed": submit_failed,
                "urls": report,
            },
            f, ensure_ascii=False, indent=2, default=str,
        )
    print(f"💾 Отчёт сохранён: {path}\n")
    _close(gsc_service)
    _close(indexing_service)


# ══════════════════════════════════════════════════════════════════
#  🚀  ЗАПУСК ПО ВСЕМ САЙТАМ
# ══════════════════════════════════════════════════════════════════

def run_all(sites: dict, dry_run: bool, limit: int | None):
    if not sites:
        print("⚠️  Нет сайтов для обработки.")
        print("   Укажи SITE_NAMES в .env или используй --sites.")
        sys.exit(1)

    print(f"{'█'*62}")
    print(f"  МУЛЬТИ-САЙТ ЗАПУСК | {len(sites)} сайт(ов)")
    print(f"{'█'*62}")

    for name, cfg in sites.items():
        try:
            process_site(
                site_name   = name,
                homepage_url = cfg["url"],
                sitemap_url  = cfg["sitemap"],
                gsc_property = cfg.get("gsc_property"),
                sa_file     = cfg["sa"],
                dry_run     = dry_run,
                limit       = limit,
            )
        except Exception as e:
            print(f"❌  Сайт {name} завершился с ошибкой: {e}")
            print("    Продолжаю со следующими сайтами.")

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
    if args.limit is not None and args.limit < 0:
        parser.error("--limit не может быть отрицательным")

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
        sys.exit(1)

    sites = {}
    for name, cfg in SITES_FROM_ENV.items():
        cfg = cfg.copy()
        if args.sa:
            cfg["sa"] = args.sa
        if args.sitemap:
            cfg["sitemap"] = args.sitemap
        sites[name] = cfg

    run_all(sites, dry_run=dry_run, limit=limit)