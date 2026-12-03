#!/usr/bin/env python3
"""Ikinci el iPhone XR / 11 firsat botu -> Telegram.

Sadece Python standart kutuphanesini kullanir (pip gerekmez).
Kullanim:
  python bot.py          # normal tarama (GitHub Actions bunu calistirir)
  python bot.py --test   # Telegram'a test mesaji atar, bulunanlari ekrana yazar, durum kaydetmez
"""
import json
import os
import random
import re
import sys
import time
import unicodedata
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from pathlib import Path

BASE = Path(__file__).parent
CONFIG = json.loads((BASE / "config.json").read_text(encoding="utf-8"))
SEEN_FILE = BASE / "seen.json"
UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
)
PRICE_RE = re.compile(
    r"(\d{1,3}(?:[.\s\u00a0]\d{3})+|\d{3,6})(?:,\d{2})?\s*(?:TL|\u20ba)", re.I
)


def norm(s):
    """Kucuk harf, Turkce karakterleri sadelestir (hasarli == HASARLI == hasarlı)."""
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c))
    return s.replace("\u0131", "i").lower()


def has(t, t2, term):
    k = norm(term)
    return k in t or k.replace(" ", "") in t2


# ---------------------------------------------------------------- fetching
def fetch(url):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": UA,
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "tr-TR,tr;q=0.9",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            return r.status, r.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, ""
    except Exception as e:  # noqa: BLE001
        print("fetch error:", url, e)
        return 0, ""


# ----------------------------------------------------------------- parsing
class PageParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.anchors = []
        self.jsonld = []
        self._href = None
        self._buf = []
        self._in_ld = False
        self._ld = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "a" and a.get("href"):
            self._href, self._buf = a["href"], []
        elif tag == "script" and "ld+json" in (a.get("type") or ""):
            self._in_ld, self._ld = True, []
        elif tag == "img" and self._href is not None and a.get("alt"):
            self._buf.append(a["alt"])

    def handle_endtag(self, tag):
        if tag == "a" and self._href is not None:
            text = " ".join(" ".join(self._buf).split())
            self.anchors.append((self._href, text))
            self._href = None
        elif tag == "script" and self._in_ld:
            self.jsonld.append("".join(self._ld))
            self._in_ld = False

    def handle_data(self, d):
        if self._in_ld:
            self._ld.append(d)
        elif self._href is not None:
            self._buf.append(d)


def walk(o):
    if isinstance(o, dict):
        yield o
        for v in o.values():
            yield from walk(v)
    elif isinstance(o, list):
        for v in o:
            yield from walk(v)


def parse_page(body, base_url):
    p = PageParser()
    try:
        p.feed(body)
    except Exception as e:  # noqa: BLE001
        print("parse error:", e)
    items = {}
    host = urllib.parse.urlparse(base_url).netloc

    # 1) JSON-LD (varsa en temiz kaynak)
    for blob in p.jsonld:
        try:
            data = json.loads(blob)
        except Exception:  # noqa: BLE001
            continue
        for d in walk(data):
            offers = d.get("offers")
            name, url = d.get("name"), d.get("url")
            if not (name and url and offers):
                continue
            offer = offers[0] if isinstance(offers, list) and offers else offers
            try:
                price = int(float(str(offer.get("price")).replace(",", ".")))
            except Exception:  # noqa: BLE001
                continue
            full = urllib.parse.urljoin(base_url, url)
            items[canon(full)] = {"title": str(name), "price": price, "url": full}

    # 2) Linklerin icindeki "12.500 TL" kalibi
    for href, text in p.anchors:
        m = PRICE_RE.search(text)
        if not m:
            continue
        full = urllib.parse.urljoin(base_url, href)
        if urllib.parse.urlparse(full).netloc != host:
            continue
        price = int(re.sub(r"\D", "", m.group(1)))
        title = PRICE_RE.sub("", text).strip()[:140] or text[:140]
        items.setdefault(canon(full), {"title": title, "price": price, "url": full})
    return list(items.values())


def canon(url):
    u = urllib.parse.urlparse(url)
    return f"{u.netloc}{u.path}"


# ---------------------------------------------------------------- matching
def match(item):
    t = norm(item["title"])
    t2 = t.replace(" ", "")
    bad = CONFIG.get("bad_words", [])
    for m in CONFIG["models"]:
        if not any(has(t, t2, k) for k in m["include"]):
            continue
        if any(has(t, t2, k) for k in m.get("exclude", []) + bad):
            return None
        if not (m.get("min_price", 0) <= item["price"] <= m["max_price"]):
            return None
        return m
    return None


# ---------------------------------------------------------------- telegram
def send(text):
    token = os.environ.get("TELEGRAM_TOKEN")
    chat = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        print("[telegram yok] " + text)
        return
    data = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
    try:
        urllib.request.urlopen(
            f"https://api.telegram.org/bot{token}/sendMessage", data=data, timeout=20
        )
    except Exception as e:  # noqa: BLE001
        print("telegram hata:", e)


# ------------------------------------------------------------------- state
def load_state():
    try:
        s = json.loads(SEEN_FILE.read_text(encoding="utf-8"))
        return list(s.get("seen", [])), dict(s.get("warned", {}))
    except Exception:  # noqa: BLE001
        return [], {}


def save_state(seen, warned):
    seen = list(dict.fromkeys(seen))[-5000:]
    SEEN_FILE.write_text(
        json.dumps({"seen": seen, "warned": warned}, ensure_ascii=False, indent=0),
        encoding="utf-8",
    )


# -------------------------------------------------------------------- main
def main():
    test = "--test" in sys.argv
    first_run = not SEEN_FILE.exists() and not test
    seen_list, warned = load_state()
    seen = set(seen_list)
    total, sent = 0, 0

    if test:
        send("Test mesaji: ilan botu Telegram'a baglanabiliyor.")

    for src in CONFIG["sources"]:
        status, body = fetch(src["url"])
        items = parse_page(body, src["url"]) if body else []
        total += len(items)
        print(f"{src['name']}: HTTP {status}, {len(items)} ilan okundu")
        if test:
            for it in items[:5]:
                print("   ", it["price"], it["title"][:70], it["url"])

        if not items:
            last = warned.get(src["name"], 0)
            if not test and time.time() - last > 24 * 3600:
                warned[src["name"]] = time.time()
                send(
                    f"Uyari: '{src['name']}' kaynagindan ilan okunamadi (HTTP {status}). "
                    "Site botu engellemis ya da sayfa yapisi degismis olabilir."
                )
            continue

        for it in items:
            key = canon(it["url"])
            if key in seen:
                continue
            seen.add(key)
            seen_list.append(key)
            m = match(it)
            if m and not first_run and not test:
                sent += 1
                send(
                    f"\U0001f525 {m['name']} - {it['price']:,} TL".replace(",", ".")
                    + f"\n{it['title']}\n{it['url']}"
                )
            elif m and test:
                print("    -> FIRSAT olurdu:", m["name"], it["price"])
        time.sleep(random.uniform(2, 5))

    if first_run:
        send(
            f"Bot calisti: {total} mevcut ilan taranip isaretlendi. "
            "Bundan sonra sadece yeni firsatlar gelecek."
        )
    if not test:
        save_state(seen_list, warned)
    print(f"bitti: {total} ilan, {sent} bildirim")


if __name__ == "__main__":
    main()
