"""Сбор отзывов организации с Яндекс Карт (Playwright).

fetch_reviews(url, since=None) -> [{author, date, rating, text}]
  url    — ссылка организации (длинная /maps/org/... или короткая /maps/-/...)
  since  — datetime.date: вернуть только отзывы с этой даты и новее
Функция синхронная, вызывай через asyncio.to_thread.
"""
import os
import re
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone

from playwright.sync_api import TimeoutError as PWTimeout
from playwright.sync_api import sync_playwright

MAX_REVIEWS = 300
DEADLINE_SEC = 100  # потолок времени на одну ссылку


def _log(*a):
    print("[ya]", *a, flush=True)
SYSTEM_CHROME = "/usr/bin/google-chrome-stable"
MSK = timezone(timedelta(hours=3))
_lock = threading.Lock()  # один браузер за раз, экономим память
last_debug: dict = {}  # что увидел браузер в последний раз (для диагностики)

MONTHS = {
    "января": 1, "февраля": 2, "марта": 3, "апреля": 4, "мая": 5, "июня": 6,
    "июля": 7, "августа": 8, "сентября": 9, "октября": 10, "ноября": 11, "декабря": 12,
}


def today_msk() -> date:
    return datetime.now(MSK).date()


def parse_date_text(s: str, today: date | None = None) -> date | None:
    """«14 декабря», «14 декабря 2025», «сегодня», «вчера» -> date."""
    today = today or today_msk()
    s = (s or "").lower().strip()
    if "сегодня" in s:
        return today
    if "вчера" in s:
        return today - timedelta(days=1)
    m = re.search(r"(\d{1,2})\s+([а-я]+)(?:\s+(\d{4}))?", s)
    if not m or m.group(2) not in MONTHS:
        return None
    day, month = int(m.group(1)), MONTHS[m.group(2)]
    year = int(m.group(3)) if m.group(3) else today.year
    try:
        d = date(year, month, day)
    except ValueError:
        return None
    if not m.group(3) and d > today:  # «14 декабря» без года, а такая дата ещё впереди
        d = date(year - 1, month, day)
    return d


def _date_from(meta: str, text: str, today: date) -> date | None:
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", meta or "")
    if m:
        return date(int(m[1]), int(m[2]), int(m[3]))
    return parse_date_text(text, today)


JS_ITEMS = """() => [...document.querySelectorAll('.business-review-view')].map(it => {
  const q = s => it.querySelector(s);
  const meta = q('meta[itemprop="datePublished"]');
  return {
    author: (q('.business-review-view__author-name') || {}).innerText || '',
    text: (q('.business-review-view__body-text') || {}).innerText || '',
    meta: meta ? (meta.getAttribute('content') || '') : '',
    dateText: (q('.business-review-view__date') || {}).innerText || '',
    rating: it.querySelectorAll('.business-rating-badge-view__star._full').length,
  };
})"""

JS_SCROLL = """() => {
  const l = document.querySelectorAll('.business-review-view');
  if (l.length) l[l.length - 1].scrollIntoView({block: 'end'});
}"""


def _proxy() -> dict | None:
    """YA_PROXY=http://логин:пароль@хост:порт (или без логина) — российский прокси для Яндекса."""
    raw = os.getenv("YA_PROXY", "").strip()
    if not raw:
        return None
    u = urllib.parse.urlparse(raw)
    if not u.hostname:
        return None
    px = {"server": f"{u.scheme or 'http'}://{u.hostname}:{u.port or 80}"}
    if u.username:
        px["username"] = urllib.parse.unquote(u.username)
        px["password"] = urllib.parse.unquote(u.password or "")
    return px


def _launch(p):
    kw = {"headless": True, "args": ["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"]}
    px = _proxy()
    if px:
        kw["proxy"] = px
        _log("использую прокси", px["server"])
    exe = os.getenv("CHROMIUM_PATH") or (SYSTEM_CHROME if os.path.exists(SYSTEM_CHROME) else None)
    if exe:
        try:
            return p.chromium.launch(executable_path=exe, **kw)
        except Exception:
            pass
    try:
        return p.chromium.launch(**kw)
    except Exception:
        # браузера Playwright нет — докачиваем и пробуем ещё раз
        subprocess.run([sys.executable, "-m", "playwright", "install", "chromium"], check=False)
        return p.chromium.launch(**kw)


def _org_base(url: str) -> str | None:
    m = re.search(r"(https?://yandex\.[a-z.]+/maps/org/[^/?#]+/\d+)", url)
    return m.group(1) if m else None


UAS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36",
    "TelegramBot (like TwitterBot)",
]


def _resolve_http(url: str) -> str | None:
    """Разворачивает короткую ссылку обычным запросом (без браузера), следуя редиректам."""
    for ua in UAS:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept-Language": "ru-RU,ru;q=0.9"})
            with urllib.request.urlopen(req, timeout=15) as r:
                final = r.geturl()
                html = r.read(300000).decode("utf-8", "ignore")
        except Exception as e:
            _log("http-разворот не удался:", type(e).__name__, str(e)[:80])
            continue
        b = _org_base(final)
        if b:
            return b
        m = re.search(r"yandex\.[a-z.]+/maps/org/([^/\"'?#\\]+)/(\d+)", html)
        if m:
            return f"https://yandex.ru/maps/org/{m.group(1)}/{m.group(2)}"
        m = re.search(r"[?&]oid=(\d+)", final)
        if m:
            return f"https://yandex.ru/maps/org/x/{m.group(1)}"
    return None


def _find_base(page, deep: bool = False) -> str | None:
    """Адрес организации по текущей странице: из URL, из oid=, а при deep ещё и из HTML."""
    b = _org_base(page.url)
    if b:
        return b
    m = re.search(r"[?&]oid=(\d+)", page.url)
    if m:
        return f"https://yandex.ru/maps/org/x/{m.group(1)}"
    if deep:
        try:
            html = page.content()
        except Exception:
            return None
        m = re.search(r"yandex\.[a-z.]+/maps/org/([^/\"'?#\\]+)/(\d+)", html)
        if m:
            return f"https://yandex.ru/maps/org/{m.group(1)}/{m.group(2)}"
    return None


def _check_captcha(page):
    html = page.content().lower()
    if "captcha" in page.url.lower() or "smartcaptcha" in html or "не робот" in html:
        raise RuntimeError("Яндекс показал капчу")


def _snapshot(page):
    """Заголовок, адрес, похожие классы и скриншот страницы — чтобы понять, что видит браузер."""
    last_debug["title"] = page.title()[:120]
    last_debug["page_url"] = page.url[:200]
    try:
        last_debug["body"] = page.inner_text("body")[:300]
    except Exception:
        last_debug["body"] = ""
    try:
        classes = page.evaluate(
            "() => [...new Set([...document.querySelectorAll('[class*=review]')]"
            ".map(e => e.className).filter(c => typeof c === 'string'))].slice(0, 12)"
        )
        last_debug["classes"] = "; ".join(classes)
    except Exception:
        last_debug["classes"] = ""
    try:
        last_debug["screenshot"] = page.screenshot(type="jpeg", quality=50)
    except Exception:
        pass


def fetch_reviews(url: str, since: date | None = None, limit: int = MAX_REVIEWS) -> list[dict]:
    today = today_msk()
    last_debug.clear()
    last_debug["seen"] = 0
    deadline = time.monotonic() + DEADLINE_SEC
    with _lock, sync_playwright() as p:
        _log("запускаю браузер", url[:80])
        browser = _launch(p)
        try:
            page = browser.new_page(locale="ru-RU")
            page.set_default_timeout(30000)
            # картинки, видео и шрифты не нужны: быстрее и меньше памяти
            page.route(
                "**/*",
                lambda route: route.abort()
                if route.request.resource_type in ("image", "media", "font")
                else route.continue_(),
            )
            _log("браузер запущен")

            base = _org_base(url) or _resolve_http(url)
            if base:
                base = re.sub(r"^https?://yandex\.[a-z.]+", "https://yandex.ru", base)
                _log("организация:", base)
            if not base:  # короткая ссылка: откроем в браузере и посмотрим, куда она привела
                page.goto(url, wait_until="domcontentloaded")
                for _ in range(12):  # ждём, пока короткая ссылка перекинет на организацию
                    base = _find_base(page)
                    if base:
                        break
                    page.wait_for_timeout(1000)
                if not base:
                    _check_captcha(page)
                    base = _find_base(page, deep=True)
                if not base:
                    _snapshot(page)
                    raise RuntimeError(
                        f"не нашёл организацию по ссылке (открылось: {page.url[:160]}; "
                        f"заголовок: {page.title()[:60]})"
                    )

            _log("открываю отзывы", base)
            page.goto(base + "/reviews/?ranking=by_time", wait_until="domcontentloaded")
            try:
                page.wait_for_selector(".business-review-view", timeout=20000)
            except PWTimeout:
                _check_captcha(page)
                _snapshot(page)
                return []  # отзывов нет или вёрстка другая

            data: list[dict] = []
            parsed: list[date | None] = []
            prev, stale = 0, 0
            for _ in range(150):
                data = page.evaluate(JS_ITEMS)  # читаем всё одним запросом, без «протухших» элементов
                parsed = [_date_from(x["meta"], x["dateText"], today) for x in data]
                n = len(data)
                if n >= limit or time.monotonic() > deadline:
                    break
                known = [d for d in parsed if d]
                # список идёт от новых к старым — дошли до старше нужной даты, хватит
                newest_first = all(known[i] >= known[i + 1] for i in range(len(known) - 1))
                if since and newest_first and known and known[-1] < since:
                    break
                stale = stale + 1 if n == prev else 0
                if stale >= 2:
                    break
                prev = n
                page.evaluate(JS_SCROLL)
                page.wait_for_timeout(1200)

            _log("собрано отзывов на странице:", len(data))
            last_debug["seen"] = len(data)
            known_dates = [d for d in parsed if d]
            last_debug["oldest"] = min(known_dates) if known_dates else None
            result = []
            for x, d in zip(data, parsed):
                if since and d and d < since:
                    continue
                result.append({
                    "author": x["author"].strip(),
                    "date": d,
                    "rating": x["rating"],
                    "text": x["text"].strip(),
                })
            return result
        finally:
            browser.close()
