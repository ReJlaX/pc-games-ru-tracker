import hashlib
import json
import os
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, urljoin

import requests
from bs4 import BeautifulSoup

DATA_DIR = Path("data")
GAMES_DIR = DATA_DIR / "games"
HASHES_FILE = DATA_DIR / ".hashes.json"
INDEX_FILE = DATA_DIR / "pc_ru_index.json"
STATE_FILE = DATA_DIR / ".state.json"

MAX_AI_CALLS_PER_RUN = 20
MAX_STEAM_CHECKS_PER_RUN = 40

MSK_TZ = timezone(timedelta(hours=3))
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
}

MANUAL_UPCOMING_GAMES = [
    {
        "title": "Atomic Heart: The CUBE",
        "store": "VK Play / Steam",
        "stage": "Анонс",
        "genre": "Шутер / Экшен",
        "region": "РФ / СНГ",
        "access_type": "Ожидается",
        "is_free": False,
        "price_text": "Уточняется",
        "beta_how_to": "",
        "beta_url": "",
        "summary": "Официальный анонс новой игры во вселенной Atomic Heart от студии Mundfish. Дата выхода пока не объявлена.",
        "cover_url": "",
    },
]

BAN_WORDS = (
    "браузерная", "браузерный", "браузерные", "html5", "webgl",
    "только android", "только ios", "мобильная эксклюзив", "игра для браузера"
)
ASIA_ONLY_MARKERS = (
    "только в китае", "только для китая", "китайский релиз без",
    "только в корее", "только для кореи", "без русского языка", "asia only"
)
STAGES_ORDER = ["Анонс", "Альфа", "ЗБТ", "ОБТ", "Ранний доступ", "Релиз"]
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()

SYSTEM_PROMPT = (
    "Ты экстрактор фактов об этапах разработки клиентских ПК-игр для РУ-сегмента. "
    "Извлеки из текста ТОЛЬКО подтверждённые факты о текущей/ближайшей стадии игры. "
    "Если в тексте речь не о конкретной ПК-игре (подборка, скидки), верни {\"skip\": true}. "
    "Иначе верни СТРОГО валидный JSON без markdown с полями: "
    "game_title (официальное название игры), "
    "stage (Анонс, Альфа, ЗБТ, ОБТ, Ранний доступ или Релиз), "
    "date_start (YYYY-MM-DD или null, выдумывать даты ЗАПРЕНО), "
    "date_end (YYYY-MM-DD или null), "
    "region (РФ, СНГ, Глобальный с РФ или Не указан), "
    "access_type (открытый, ключи, наборы, предзаказ или не указано), "
    "wipe_info (информация о вайпе прогресса или нет данных), "
    "beta_how_to (если в тексте описано, как подать заявку/попасть на ЗБТ или ОБТ — 1-2 коротких предложения, иначе пустая строка), "
    "beta_url (прямая ссылка на регистрацию в тесте из текста, если есть, иначе пустая строка), "
    "summary (1-2 сухих факта без воды на русском языке), "
    "confidence (confirmed или unconfirmed)."
)

def ensure_dirs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    GAMES_DIR.mkdir(parents=True, exist_ok=True)

def load_json(path: Path, default: Any) -> Any:
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return default
    return default

def save_json(path: Path, payload: Any) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

def compute_sha256(text: str) -> str:
    normalized = re.sub(r"\s+", " ", text).strip().lower()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()

def slugify(title: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9а-яА-ЯёЁ]+", "-", title.lower()).strip("-")
    translit = {
        "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "yo",
        "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
        "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
        "ф": "f", "х": "h", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "sch",
        "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya"
    }
    res = "".join(translit.get(ch, ch) for ch in slug)
    return re.sub(r"-+", "-", res).strip("-") or "game"

def now_msk_iso() -> str:
    return datetime.now(MSK_TZ).strftime("%Y-%m-%dT%H:%M:%S+03:00")

def passes_hard_filters(title: str, meta_text: str, platforms: List[str], ru_loc: bool) -> Tuple[bool, str]:
    title_lower = title.lower()
    if any(skip in title_lower for skip in ("топ 100", "скидки на игры", "подборка", "дайджест")):
        return False, "NOT_A_SINGLE_GAME"
    check_text = f"{title} {meta_text}".lower()
    if not any(p.lower() in ("pc", "windows", "пк") for p in platforms):
        return False, "NO_PC_PLATFORM"
    for bad in BAN_WORDS:
        if bad in check_text:
            return False, f"BAN_WORD:{bad}"
    if "эмулятор" in title_lower or "на эмуляторе" in check_text:
        return False, "BAN_WORD:emulator"
    for asia in ASIA_ONLY_MARKERS:
        if asia in check_text:
            return False, f"ASIA_ONLY:{asia}"
    if not ru_loc:
        ru_hints = ("русск", "локализация", "в россии", "на ру", "vk play")
        if not any(h in check_text for h in ru_hints):
            return False, "NO_RU_LOCALIZATION"
    return True, "OK"
def parse_steam_extra(info: Dict[str, Any], app_id: int) -> Dict[str, Any]:
    is_free = bool(info.get("is_free", False))
    price_ov = info.get("price_overview") or {}
    if is_free:
        price_text = "Бесплатно"
    elif price_ov.get("final_formatted"):
        price_text = f"~{price_ov['final_formatted']}"
    elif info.get("release_date", {}).get("coming_soon"):
        price_text = "Скоро"
    else:
        price_text = "Платная"

    videos: List[str] = []
    for m in info.get("movies", [])[:4]:
        mp4 = m.get("mp4") if isinstance(m.get("mp4"), dict) else {}
        webm = m.get("webm") if isinstance(m.get("webm"), dict) else {}
        v_url = (
            mp4.get("max")
            or mp4.get("480")
            or webm.get("max")
            or webm.get("480")
            or m.get("hls_h264")
            or m.get("dash_h264")
            or ""
        )
        if isinstance(v_url, str) and v_url.startswith("http") and v_url not in videos:
            videos.append(v_url)

    beta_how_to = ""
    beta_url = ""
    if info.get("playtest"):
        beta_how_to = "Открыта запись на тестирование Steam Playtest. Нажмите «Запросить доступ» на странице игры в Steam."
        beta_url = f"https://steampowered.com{app_id}/"

    return {
        "is_free": is_free,
        "price_text": price_text,
        "videos": videos,
        "beta_how_to": beta_how_to,
        "beta_url": beta_url,
    }

def extract_media_from_soup(soup: BeautifulSoup, base_url: str) -> Dict[str, List[str]]:
    screenshots: List[str] = []
    videos: List[str] = []
    for iframe in soup.find_all("iframe", src=True):
        src = iframe["src"]
        if any(d in src for d in ("youtube", "youtu.be", "vk.com", "vkvideo")):
            if src.startswith("//"):
                src = "https:" + src
            if src not in videos:
                videos.append(src)
    for img in soup.select("article img, .content img, .news-text img, .game-gallery img"):
        src = img.get("data-src") or img.get("src")
        if src:
            full_url = urljoin(base_url, src)
            if not any(s in full_url.lower() for s in ("avatar", "icon", "logo", "banner", "emoji", ".svg")):
                if full_url not in screenshots:
                    screenshots.append(full_url)
    return {"screenshots": screenshots[:12], "videos": videos[:6]}

def enrich_media_from_steam(item: Dict[str, Any], canonical_title: str) -> None:
    if item.get("source") == "Steam":
        return
    clean_q = re.sub(r"[:\-–\]\s*.*$", "", canonical_title).strip() if ":" in canonical_title else canonical_title.strip()
    host = "".join(["https://", "store.", "steampowered.", "com"])
    for q in dict.fromkeys([canonical_title.strip(), clean_q]):
        if len(q) < 3:
            continue
        try:
            r = requests.get(f"{host}/api/storesearch/?term={quote(q)}&l=russian&cc=RU", headers=HEADERS, timeout=10)
            q_norm = re.sub(r"[^a-zA-Z0-9а-яА-ЯёЁ]", "", q.lower())
            for it in r.json().get("items", [])[:5]:
                n_norm = re.sub(r"[^a-zA-Z0-9а-яА-ЯёЁ]", "", it.get("name", "").lower())
                if q_norm == n_norm or (len(q_norm) >= 5 and (q_norm in n_norm or n_norm in q_norm)):
                    app_id = it.get("id")
                    dr = requests.get(f"{host}/api/appdetails?appids={app_id}&l=russian&cc=RU", headers=HEADERS, timeout=10)
                    d = dr.json().get(str(app_id), {})
                    if d.get("success"):
                        info = d["data"]
                        if info.get("header_image"):
                            item["cover_url"] = info["header_image"]
                        screens = [s["path_full"] for s in info.get("screenshots", [])[:10]]
                        if screens:
                            old_s = item.get("media", {}).get("screenshots", [])
                            item.setdefault("media", {})["screenshots"] = list(dict.fromkeys(screens + old_s))[:12]
                        genres = [g["description"] for g in info.get("genres", [])[:3]]
                        if genres and item.get("genre") in ("ПК-игра", "Не указан", ""):
                            item["genre"] = ", ".join(genres)
                        extra = parse_steam_extra(info, int(app_id))
                        item["is_free"] = extra["is_free"]
                        if extra["price_text"] not in ("Платная", "Скоро") or not item.get("price_text"):
                            item["price_text"] = extra["price_text"]
                        if extra["videos"]:
                            old_v = item.get("media", {}).get("videos", [])
                            item.setdefault("media", {})["videos"] = list(dict.fromkeys(extra["videos"] + old_v))[:6]
                        if extra["beta_how_to"] and not item.get("beta_how_to"):
                            item["beta_how_to"] = extra["beta_how_to"]
                            item["beta_url"] = extra["beta_url"]
                        return
        except Exception:
            pass

def discover_steam_trending_ids() -> List[int]:
    ids: List[int] = []
    try:
        host = "".join(["https://", "store.", "steampowered.", "com"])
        r = requests.get(f"{host}/api/featuredcategories?l=russian", headers=HEADERS, timeout=15)
        data = r.json()
        for cat in ("coming_soon", "top_sellers", "new_releases"):
            for item in data.get(cat, {}).get("items", [])[:10]:
                app_id = item.get("id")
                if isinstance(app_id, int) and app_id not in ids:
                    ids.append(app_id)
    except Exception as e:
        print(f"[WARN Steam discover] {e}")
    return ids[:20]

def fetch_steam_game_data(app_id: int) -> Optional[Dict[str, Any]]:
    try:
        steam_store_host = "".join(["https://", "store.", "steampowered.", "com"])
        details_url = f"{steam_store_host}/api/appdetails?appids={app_id}&l=russian&cc=RU"
        r = requests.get(details_url, headers=HEADERS, timeout=15)
        data = r.json().get(str(app_id), {})
        if not data.get("success") or data["data"].get("type") != "game":
            return None
        info = data["data"]
        platforms = ["PC"] if info.get("platforms", {}).get("windows") else []
        ru_loc = "русский" in info.get("supported_languages", "").lower()
        title = info.get("name", "")
        short_desc = info.get("short_description", "")
        ok, reason = passes_hard_filters(title, short_desc, platforms, ru_loc)
        if not ok:
            print(f"[SKIP Steam {app_id}] {title} -> {reason}")
            return None

        genres = [g["description"] for g in info.get("genres", [])]
        cover_url = info.get("header_image", "")
        screenshots = [s["path_full"] for s in info.get("screenshots", [])[:10]]
        extra = parse_steam_extra(info, app_id)

        steam_api_host = "".join(["https://", "api.", "steampowered.", "com"])
        news_url = f"{steam_api_host}/ISteamNews/GetNewsForApp/v2/?appid={app_id}&count=4&maxlength=1200"
        nr = requests.get(news_url, headers=HEADERS, timeout=15)
        news_items = nr.json().get("appnews", {}).get("newsitems", [])
        news_texts = []
        for item in news_items:
            dt = datetime.fromtimestamp(item.get("date", 0), tz=MSK_TZ).strftime("%Y-%m-%d")
            clean_body = BeautifulSoup(item.get("contents", ""), "lxml").get_text(" ", strip=True)
            news_texts.append(f"[{dt}] {item.get('title', '')}: {clean_body}")

        rel = info.get("release_date", {})
        combined_text = (
            f"Название: {title}\nСтатус Steam: {rel.get('date', 'не указана')} (coming_soon={rel.get('coming_soon')})\n"
            f"Описание: {short_desc}\nНовости:\n" + "\n".join(news_texts)
        )
        return {
            "source": "Steam",
            "store": "Steam",
            "title": title,
            "cover_url": cover_url,
            "ru_localization": ru_loc,
            "genre": ", ".join(genres[:3]) if genres else "Не указан",
            "is_free": extra["is_free"],
            "price_text": extra["price_text"],
            "beta_how_to": extra["beta_how_to"],
            "beta_url": extra["beta_url"],
            "clean_text": combined_text,
            "media": {"screenshots": screenshots, "videos": extra["videos"]},
        }
    except Exception as e:
        print(f"[ERR Steam {app_id}] {e}")
        return None
def fetch_mmo13_items(limit: int = 12) -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []
    mmo13_host = "".join(["https://", "mmo13.", "ru"])
    catalog_url = f"{mmo13_host}/games"
    try:
        resp = requests.get(catalog_url, headers=HEADERS, timeout=15)
        soup = BeautifulSoup(resp.text, "lxml")
        links: List[str] = []
        for a in soup.select("a[href*='/games/']"):
            href = urljoin(catalog_url, a["href"])
            if href.startswith(f"{catalog_url}/") and href.count("/") == 4 and href not in links:
                links.append(href)
        for game_url in links[:limit]:
            time.sleep(0.7)
            g_resp = requests.get(game_url, headers=HEADERS, timeout=15)
            g_soup = BeautifulSoup(g_resp.text, "lxml")
            h1 = g_soup.find("h1")
            if not h1:
                continue
            title = h1.get_text(strip=True)
            page_text = g_soup.get_text(" ", strip=True)
            platforms = ["PC"] if re.search(r"\b(PC|ПК|Windows)\b", page_text, re.IGNORECASE) else []
            ru_loc = bool(re.search(r"(Язык|Локализация)[^.\n]{0,40}Русск|Русский\s*(язык|интерфейс|субтитры|озвучка)", page_text, re.IGNORECASE))
            ok, reason = passes_hard_filters(title, page_text[:1500], platforms, ru_loc)
            if not ok:
                print(f"[SKIP MMO13] {title} -> {reason}")
                continue
            og_img = g_soup.find("meta", property="og:image")
            cover_url = og_img["content"] if og_img and og_img.get("content") else ""
            store = "Steam" if "steampowered" in g_resp.text else ("VK Play" if "vkplay" in g_resp.text else "Официальный клиент")
            is_free = bool(re.search(r"(бесплатн|free[- ]to[- ]play|f2p)", page_text[:2000], re.IGNORECASE))
            price_text = "Бесплатно" if is_free else "Платная"
            blocks = [el.get_text(" ", strip=True) for el in g_soup.select("p, .game-info, .test-status")]
            results.append({
                "source": "MMO13",
                "store": store,
                "title": title,
                "cover_url": cover_url,
                "ru_localization": ru_loc,
                "genre": "ММО / Экшен",
                "is_free": is_free,
                "price_text": price_text,
                "beta_how_to": "",
                "beta_url": "",
                "clean_text": f"Название: {title}\n" + "\n".join(blocks)[:4000],
                "media": extract_media_from_soup(g_soup, game_url),
            })
    except Exception as e:
        print(f"[ERR MMO13] {e}")
    return results

def fetch_ru_news_rss() -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []
    stage_keywords = ("збт", "обт", "альфа", "ранний доступ", "раннем доступе", "бета-тест", "тестирование", "дата выхода", "релиз")
    feeds = [
        ("GoHa.ru", "".join(["https://", "www.", "goha.", "ru/rss/news"])),
        ("StopGame.ru", "".join(["https://", "stopgame.", "ru/rss/rss_news.xml"])),
        ("Shazoo.ru", "".join(["https://", "shazoo.", "ru/feed"])),
    ]
    for source_name, feed_url in feeds:
        try:
            r = requests.get(feed_url, headers=HEADERS, timeout=15)
            root = ET.fromstring(r.content)
            for item in root.findall(".//item")[:25]:
                title = (item.findtext("title") or "").strip()
                desc_html = item.findtext("description") or ""
                desc = BeautifulSoup(desc_html, "lxml").get_text(" ", strip=True)
                full_lower = f"{title} {desc}".lower()
                if not any(k in full_lower for k in stage_keywords):
                    continue
                ok, _ = passes_hard_filters(title, desc, ["PC"], True)
                if not ok:
                    continue
                enclosure = item.find("enclosure")
                cover_url = enclosure.attrib.get("url", "") if enclosure is not None else ""
                is_free = bool(re.search(r"(бесплатн|free[- ]to[- ]play|f2p)", full_lower))
                results.append({
                    "source": source_name,
                    "store": "ПК-клиент",
                    "title": title,
                    "cover_url": cover_url,
                    "ru_localization": True,
                    "genre": "ПК-игра",
                    "is_free": is_free,
                    "price_text": "Бесплатно" if is_free else "",
                    "beta_how_to": "",
                    "beta_url": "",
                    "clean_text": f"Источник: {source_name}\nЗаголовок: {title}\nТекст: {desc[:3000]}",
                    "media": {"screenshots": [cover_url] if cover_url else [], "videos": []},
                })
        except Exception as e:
            print(f"[WARN RSS {source_name}] {e}")
    return results[:15]

def call_gemini_extractor(clean_text: str) -> Optional[Dict[str, Any]]:
    if not GEMINI_API_KEY:
        return None
    google_host = "".join(["https://", "generativelanguage.", "googleapis.", "com"])
    url = f"{google_host}/v1beta/models/gemini-3.5-flash-lite:generateContent?key={GEMINI_API_KEY}"
    payload = {
        "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
        "contents": [{"parts": [{"text": f"Текст об игре:\n{clean_text[:4500]}"}]}],
        "generationConfig": {"temperature": 0.1, "responseMimeType": "application/json"}
    }
    try:
        r = requests.post(url, json=payload, timeout=30)
        if r.status_code == 200:
            return json.loads(r.json()["candidates"][0]["content"]["parts"][0]["text"])
        print(f"[AI Gemini HTTP {r.status_code}] {r.text[:250]}")
    except Exception as e:
        print(f"[AI Gemini ERR] {e}")
    return None

def merge_and_save_game(item: Dict[str, Any], hashes: Dict[str, str], updated_at: str) -> Optional[Dict[str, Any]]:
    raw_hash_key = f"{slugify(item['title'])}:{item['source']}"
    new_hash = compute_sha256(item["clean_text"])
    if new_hash == hashes.get(raw_hash_key):
        return None

    print(f"[AI EXTRACT] {item['title']} ({item['source']})")
    ai_fact = call_gemini_extractor(item["clean_text"])
    time.sleep(1.5)
    if not ai_fact:
        return None

    hashes[raw_hash_key] = new_hash
    if ai_fact.get("skip"):
        return None

    canonical_title = (ai_fact.get("game_title") or item["title"]).strip()
    game_id = slugify(canonical_title)
    game_file = GAMES_DIR / f"{game_id}.json"

    enrich_media_from_steam(item, canonical_title)

    card = load_json(game_file, {
        "id": game_id,
        "title": canonical_title,
        "cover_url": item["cover_url"],
        "store": item["store"],
        "ru_localization": item["ru_localization"],
        "genre": item["genre"],
        "is_free": item.get("is_free", False),
        "price_text": item.get("price_text", ""),
        "beta_how_to": item.get("beta_how_to", ""),
        "beta_url": item.get("beta_url", ""),
        "current_stage": "Анонс",
        "has_conflict": False,
        "updated_at": updated_at,
        "stages": {s: [] for s in STAGES_ORDER}
    })
    stage = ai_fact.get("stage", "Анонс")
    if stage not in STAGES_ORDER:
        stage = "Анонс"
    entries = card["stages"].setdefault(stage, [])
    new_start = ai_fact.get("date_start")
    for e in entries:
        if e.get("source") != item["source"] and e.get("date_start") and new_start and e.get("date_start") != new_start:
            card["has_conflict"] = True

    beta_how = (ai_fact.get("beta_how_to") or item.get("beta_how_to") or "").strip()
    beta_link = (ai_fact.get("beta_url") or item.get("beta_url") or "").strip()

    block = {
        "source": item["source"],
        "date_start": new_start,
        "date_end": ai_fact.get("date_end"),
        "region": ai_fact.get("region", "Не указан"),
        "access_type": ai_fact.get("access_type", "не указано"),
        "wipe_info": ai_fact.get("wipe_info", "нет данных"),
        "beta_how_to": beta_how,
        "beta_url": beta_link,
        "summary": ai_fact.get("summary", ""),
        "confidence": ai_fact.get("confidence", "unconfirmed"),
        "media": item["media"],
        "parsed_at": updated_at
    }
    entries = [e for e in entries if e.get("source") != item["source"]] + [block]
    card["stages"][stage] = entries

    for s in reversed(STAGES_ORDER):
        if card["stages"].get(s):
            card["current_stage"] = s
            break
    card["updated_at"] = updated_at
    if item["cover_url"]:
        card["cover_url"] = item["cover_url"]
    if item.get("genre") and card.get("genre") in ("ПК-игра", "Не указан", ""):
        card["genre"] = item["genre"]
    if "is_free" in item:
        card["is_free"] = item["is_free"]
    if item.get("price_text"):
        card["price_text"] = item["price_text"]
    if beta_how:
        card["beta_how_to"] = beta_how
    if beta_link:
        card["beta_url"] = beta_link

    save_json(game_file, card)

    curr_blocks = card["stages"].get(card["current_stage"], [])
    latest = curr_blocks[-1] if curr_blocks else {}
    videos = latest.get("media", {}).get("videos") or item.get("media", {}).get("videos") or []
    return {
        "id": card["id"],
        "title": card["title"],
        "cover_url": card["cover_url"],
        "current_stage": card["current_stage"],
        "date_start": latest.get("date_start"),
        "date_end": latest.get("date_end"),
        "store": card["store"],
        "ru_localization": card["ru_localization"],
        "genre": card["genre"],
        "is_free": bool(card.get("is_free", False)),
        "price_text": card.get("price_text", ""),
        "trailer_url": videos[0] if videos else "",
        "beta_how_to": card.get("beta_how_to", ""),
        "beta_url": card.get("beta_url", ""),
        "has_conflict": card["has_conflict"],
        "updated_at": card["updated_at"]
    }

def backfill_existing_cards(index_map: Dict[str, Any], limit: int = 25) -> int:
    enriched_count = 0
    for gid, idx_entry in list(index_map.items()):
        if enriched_count >= limit:
            break
        has_video = bool(idx_entry.get("trailer_url"))
        has_price = bool(idx_entry.get("price_text")) or bool(idx_entry.get("is_free"))
        if has_video and has_price:
            continue
        gfile = GAMES_DIR / f"{gid}.json"
        if not gfile.exists():
            continue
        card = load_json(gfile, {})
        if not card:
            continue
        tmp_item = {
            "source": "Backfill",
            "cover_url": card.get("cover_url", ""),
            "genre": card.get("genre", ""),
            "is_free": card.get("is_free", False),
            "price_text": card.get("price_text", ""),
            "beta_how_to": card.get("beta_how_to", ""),
            "beta_url": card.get("beta_url", ""),
            "media": {"screenshots": [], "videos": []}
        }
        enrich_media_from_steam(tmp_item, card.get("title", ""))
        new_videos = tmp_item.get("media", {}).get("videos", [])
        changed = False

        if new_videos:
            curr_stage = card.get("current_stage", "Анонс")
            entries = card.get("stages", {}).get(curr_stage, [])
            if entries:
                old_v = entries[-1].setdefault("media", {}).get("videos", [])
                entries[-1]["media"]["videos"] = list(dict.fromkeys(new_videos + old_v))[:6]
            idx_entry["trailer_url"] = new_videos[0]
            changed = True

        if tmp_item.get("is_free") and not card.get("is_free"):
            card["is_free"] = True
            idx_entry["is_free"] = True
            changed = True
        if tmp_item.get("price_text") and not card.get("price_text"):
            card["price_text"] = tmp_item["price_text"]
            idx_entry["price_text"] = tmp_item["price_text"]
            changed = True
        if tmp_item.get("beta_how_to") and not card.get("beta_how_to"):
            card["beta_how_to"] = tmp_item["beta_how_to"]
            card["beta_url"] = tmp_item.get("beta_url", "")
            idx_entry["beta_how_to"] = tmp_item["beta_how_to"]
            idx_entry["beta_url"] = tmp_item.get("beta_url", "")
            changed = True
        if tmp_item.get("cover_url") and not card.get("cover_url"):
            card["cover_url"] = tmp_item["cover_url"]
            idx_entry["cover_url"] = tmp_item["cover_url"]
            changed = True

        if changed:
            save_json(gfile, card)
            print(f"[BACKFILL OK] {card.get('title')} -> price={card.get('price_text')} | videos={len(new_videos)}")
        enriched_count += 1
        time.sleep(0.35)
    return enriched_count
def main() -> None:
    ensure_dirs()
    updated_at = now_msk_iso()
    hashes = load_json(HASHES_FILE, {})
    state = load_json(STATE_FILE, {"steam_cursor": 0})
    index_map = {g["id"]: g for g in load_json(INDEX_FILE, {"games": []}).get("games", [])}

    for m in MANUAL_UPCOMING_GAMES:
        title = m["title"].strip()
        gid = slugify(title)
        gfile = GAMES_DIR / f"{gid}.json"
        if not gfile.exists() or gid not in index_map:
            tmp_item = {
                "source": "Manual",
                "cover_url": m.get("cover_url", ""),
                "genre": m.get("genre", "ПК-игра"),
                "is_free": m.get("is_free", False),
                "price_text": m.get("price_text", ""),
                "beta_how_to": m.get("beta_how_to", ""),
                "beta_url": m.get("beta_url", ""),
                "media": {"screenshots": [], "videos": []}
            }
            enrich_media_from_steam(tmp_item, title)
            videos = tmp_item.get("media", {}).get("videos", [])
            card = {
                "id": gid,
                "title": title,
                "cover_url": tmp_item["cover_url"],
                "store": m.get("store", "ПК-клиент"),
                "ru_localization": True,
                "genre": tmp_item["genre"],
                "is_free": tmp_item.get("is_free", False),
                "price_text": tmp_item.get("price_text", ""),
                "beta_how_to": tmp_item.get("beta_how_to", ""),
                "beta_url": tmp_item.get("beta_url", ""),
                "current_stage": m.get("stage", "Анонс"),
                "has_conflict": False,
                "updated_at": updated_at,
                "stages": {s: [] for s in STAGES_ORDER}
            }
            card["stages"][card["current_stage"]] = [{
                "source": "Редакция NRuGamez",
                "date_start": None,
                "date_end": None,
                "region": m.get("region", "РФ / СНГ"),
                "access_type": m.get("access_type", "Ожидается"),
                "wipe_info": "нет данных",
                "beta_how_to": card["beta_how_to"],
                "beta_url": card["beta_url"],
                "summary": m.get("summary", ""),
                "confidence": "confirmed",
                "media": tmp_item["media"],
                "parsed_at": updated_at
            }]
            save_json(gfile, card)
            index_map[gid] = {
                "id": gid,
                "title": title,
                "cover_url": card["cover_url"],
                "current_stage": card["current_stage"],
                "date_start": None,
                "date_end": None,
                "store": card["store"],
                "ru_localization": True,
                "genre": card["genre"],
                "is_free": card["is_free"],
                "price_text": card["price_text"],
                "trailer_url": videos[0] if videos else "",
                "beta_how_to": card["beta_how_to"],
                "beta_url": card["beta_url"],
                "has_conflict": False,
                "updated_at": updated_at
            }

    ai_calls = 0
    steam_checks = 0

    def process_item(it: Dict[str, Any]) -> bool:
        nonlocal ai_calls
        raw_key = f"{slugify(it['title'])}:{it['source']}"
        if compute_sha256(it["clean_text"]) == hashes.get(raw_key):
            return False
        if ai_calls >= MAX_AI_CALLS_PER_RUN:
            return False
        ai_calls += 1
        entry = merge_and_save_game(it, hashes, updated_at)
        if entry:
            index_map[entry["id"]] = entry
            return True
        return False

    watchlist_file = DATA_DIR / "watchlist_steam.json"
    base_ids = load_json(watchlist_file, [])
    discovered_ids = discover_steam_trending_ids()
    new_steam_ids = [i for i in discovered_ids if i not in base_ids]
    all_steam_ids = list(dict.fromkeys(base_ids + new_steam_ids))[:300]
    save_json(watchlist_file, all_steam_ids)

    priority_items: List[Dict[str, Any]] = []
    priority_items.extend(fetch_ru_news_rss())
    priority_items.extend(fetch_mmo13_items(limit=12))
    for app_id in new_steam_ids:
        if steam_checks >= MAX_STEAM_CHECKS_PER_RUN or ai_calls >= MAX_AI_CALLS_PER_RUN:
            break
        steam_checks += 1
        it = fetch_steam_game_data(app_id)
        if it:
            priority_items.append(it)
        time.sleep(0.4)

    for it in priority_items:
        if ai_calls >= MAX_AI_CALLS_PER_RUN:
            break
        process_item(it)

    total_wl = len(all_steam_ids)
    cursor = state.get("steam_cursor", 0) % total_wl if total_wl else 0
    checked_in_loop = 0

    while total_wl > 0 and checked_in_loop < total_wl:
        if steam_checks >= MAX_STEAM_CHECKS_PER_RUN or ai_calls >= MAX_AI_CALLS_PER_RUN:
            break
        app_id = all_steam_ids[cursor]
        cursor = (cursor + 1) % total_wl
        checked_in_loop += 1
        steam_checks += 1
        it = fetch_steam_game_data(app_id)
        if it:
            process_item(it)
        time.sleep(0.4)

    bf_done = backfill_existing_cards(index_map, limit=25)

    state["steam_cursor"] = cursor
    save_json(STATE_FILE, state)
    save_json(HASHES_FILE, hashes)
    save_json(INDEX_FILE, {
        "updated_at_msk": updated_at,
        "total_games": len(index_map),
        "games": sorted(index_map.values(), key=lambda x: x.get("updated_at", ""), reverse=True)
    })
    print(f"Done! Total games: {len(index_map)} | AI calls: {ai_calls}/{MAX_AI_CALLS_PER_RUN} | Steam checks: {steam_checks}/{MAX_STEAM_CHECKS_PER_RUN} | Backfilled: {bf_done} | Next cursor: {cursor}/{total_wl}")

if __name__ == "__main__":
    main()
