"""Модуль для подключения к готовому боту (aiogram или telebot).

fetch_reviews(url)      -> список отзывов организации [{author, date, rating, text}]
find_review(url, text)  -> найденный отзыв или None (сравнение по тексту)

Функции синхронные. В aiogram вызывай так:
    reviews = await asyncio.to_thread(fetch_reviews, url)
В telebot можно вызывать напрямую (лучше в отдельном потоке).
"""
import os
import re
import threading

from playwright.sync_api import sync_playwright

MAX_REVIEWS = 100
CHROMIUM_PATH = os.getenv("CHROMIUM_PATH")  # нужен только для Termux
_lock = threading.Lock()  # один браузер за раз, экономим память


def reviews_url(url: str) -> str:
    m = re.search(r"(https?://yandex\.[a-z]+/maps/org/[^/]+/\d+)", url)
    if not m:
        raise ValueError("Не похоже на ссылку организации на Яндекс Картах")
    return m.group(1) + "/reviews/"


def fetch_reviews(url: str, limit: int = MAX_REVIEWS) -> list[dict]:
    with _lock, sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            executable_path=CHROMIUM_PATH,
            args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"],
        )
        page = browser.new_page(locale="ru-RU")
        page.goto(reviews_url(url), wait_until="domcontentloaded")
        page.wait_for_selector(".business-review-view", timeout=20000)

        prev = 0
        for _ in range(60):
            items = page.query_selector_all(".business-review-view")
            if len(items) >= limit or len(items) == prev:
                break
            prev = len(items)
            items[-1].scroll_into_view_if_needed()
            page.wait_for_timeout(1200)

        result = []
        for it in page.query_selector_all(".business-review-view")[:limit]:
            a = it.query_selector(".business-review-view__author-name")
            b = it.query_selector(".business-review-view__body-text")
            d = it.query_selector(".business-review-view__date")
            result.append({
                "author": a.inner_text().strip() if a else "",
                "date": d.inner_text().strip() if d else "",
                "rating": len(it.query_selector_all(".business-rating-badge-view__star._full")),
                "text": b.inner_text().strip() if b else "",
            })
        browser.close()
        return result


def _norm(s: str) -> str:
    return re.sub(r"\W+", " ", s.lower()).strip()


def find_review(url: str, text: str) -> dict | None:
    """Ищет в отзывах организации отзыв с таким же текстом (по первым ~60 символам)."""
    key = _norm(text)[:60]
    for r in fetch_reviews(url):
        if key and key in _norm(r["text"]):
            return r
    return None
