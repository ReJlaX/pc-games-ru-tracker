import hashlib
import json
import os
import re
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

DATA_DIR = Path("data")
GAMES_DIR = DATA_DIR / "games"
HASHES_FILE = DATA_DIR / ".hashes.json"
INDEX_FILE = DATA_DIR / "pc_ru_index.json"

MSK_TZ = timezone(timedelta(hours=3))
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
}

BAN_WORDS = (
    "браузерная", "браузерный", "браузерные", "html5", "webgl",
    "эмулятор", "только android", "только ios", "мобильная эксклюзив"
)
ASIA_ONLY_MARKERS = (
    "только в китае", "только для китая", "китайский релиз без",
    "только в корее", "только для кореи", "без русского языка", "asia only"
)
STAGES_ORDER = ["Анонс", "Альфа", "ЗБТ", "ОБТ", "Ранний доступ", "Релиз"]
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()

SYSTEM_PROMPT = (
    "Ты экстрактор фактов об этапах разработки ПК-игр для РУ-сегмента. "
    "Извлеки из текста ТОЛЬКО подтверждённые факты о текущей/ближайшей стадии игры. "
    "Верни СТРОГО валидный JSON без markdown с полями: "
    "stage (Анонс, Альфа, ЗБТ, ОБТ, Ранний доступ или Релиз), "
    "date_start (YYYY-MM-DD или null, выдумывать даты ЗАПРЕЩЕНО), "
    "date_end (YYYY-MM-DD или null), "
    "region (РФ, СНГ, Глобальный с РФ или Не указан), "
    "access_type (открытый, ключи, наборы, предзаказ или не указано), "
    "wipe_info (информация о вайпе прогресса или нет данных), "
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

def passes_hard_filters(title: str, raw_text: str, platforms: List[str], ru_loc: bool) -> Tuple[bool, str]:
    text_lower = f"{title} {raw_text}".lower()
    if not any(p.lower() in ("pc", "windows", "пк") for p in platforms):
        return False, "NO_PC_PLATFORM"
    for bad in BAN_WORDS:
        if bad in text_lower:
            return False, f"BAN_WORD:{bad}"
    for asia in ASIA_ONLY_MARKERS:
        if asia in text_lower:
            return False, f"ASIA_ONLY:{asia}"
    if not ru_loc:
        ru_hints = ("русский язык", "русские субтитры", "локализация на русский", "на русском языке", "vk play")
        if not any(h in text_lower for h in ru_hints):
            return False, "NO_RU_LOCALIZATION"
    return True, "OK"

def extract_media_from_soup(soup: BeautifulSoup, base_url: str) -> Dict[str, List[str]]:
    screenshots: List[str] = []
    videos: List[str] = []
    for iframe in soup.find_all("iframe", src=True):
        src = iframe["src"]
        if any(d in src for d in ("youtube", "youtu.be", "https://vk.com", "vkvideo")):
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
def fetch_steam_game_data(app_id: int) -> Optional[Dict[str, Any]]:
    try:
        steam_store_host = "".join(["https://", "store.", "steampowered.", "com"])
        details_url = f"{steam_store_host}/api/appdetails?appids={app_id}&l=russian"
        r = requests.get(details_url, headers=HEADERS, timeout=15)
        data = r.json().get(str(app_id), {})
        if not data.get("success") or data["data"].get("type") != "game":
            return None
        info = data["data"]
        platforms = ["PC"] if info.get("platforms", {}).get("windows") else []
        ru_loc = "русский" in info.get("supported_languages", "").lower()
        title = info.get("name", "")
        genres = [g["description"] for g in info.get("genres", [])]
        cover_url = info.get("header_image", "")
        screenshots = [s["path_full"] for s in info.get("screenshots", [])[:10]]
        videos = [m["mp4"]["max"] for m in info.get("movies", [])[:4] if m.get("mp4", {}).get("max")]

        steam_api_host = "".join(["https://", "api.", "steampowered.", "com"])
        news_url = f"{steam_api_host}/ISteamNews/GetNewsForApp/v2/?appid={app_id}&count=5&maxlength=1500"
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
            f"Описание: {info.get('short_description', '')}\nНовости:\n" + "\n".join(news_texts)
        )
        ok, reason = passes_hard_filters(title, combined_text, platforms, ru_loc)
        if not ok:
            print(f"[SKIP Steam {app_id}] {title} -> {reason}")
            return None
        return {
            "source": "Steam", "store": "Steam", "external_id": f"steam_{app_id}",
            "title": title, "cover_url": cover_url, "ru_localization": True,
            "genre": ", ".join(genres[:3]) if genres else "Не указан",
            "clean_text": combined_text, "media": {"screenshots": screenshots, "videos": videos}
        }
    except Exception as e:
        print(f"[ERR Steam {app_id}] {e}")
        return None

def fetch_mmo13_items(limit: int = 15) -> List[Dict[str, Any]]:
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
            time.sleep(0.8)
            g_resp = requests.get(game_url, headers=HEADERS, timeout=15)
            g_soup = BeautifulSoup(g_resp.text, "lxml")
            h1 = g_soup.find("h1")
            if not h1:
                continue
            title = h1.get_text(strip=True)
            page_text = g_soup.get_text(" ", strip=True)
            platforms = ["PC"] if re.search(r"\b(PC|ПК|Windows)\b", page_text, re.IGNORECASE) else []
            ru_loc = bool(re.search(r"Русский\s*(язык|интерфейс|субтитры|озвучка|: Да)", page_text, re.IGNORECASE))
            ok, reason = passes_hard_filters(title, page_text[:4000], platforms, ru_loc)
            if not ok:
                print(f"[SKIP MMO13] {title} -> {reason}")
                continue
            og_img = g_soup.find("meta", property="og:image")
            cover_url = og_img["content"] if og_img and og_img.get("content") else ""
            store = "Steam" if "steampowered" in g_resp.text else ("VK Play" if "vkplay" in g_resp.text else "Официальный клиент")
            blocks = [el.get_text(" ", strip=True) for el in g_soup.select("p, .game-info, .test-status")]
            results.append({
                "source": "MMO13", "store": store, "external_id": f"mmo13_{slugify(title)}",
                "title": title, "cover_url": cover_url, "ru_localization": ru_loc,
                "genre": "MMO / Экшен", "clean_text": f"Название: {title}\n" + "\n".join(blocks)[:4500],
                "media": extract_media_from_soup(g_soup, game_url)
            })
    except Exception as e:
        print(f"[ERR MMO13] {e}")
    return results

def call_gemini_extractor(clean_text: str) -> Optional[Dict[str, Any]]:
    if not GEMINI_API_KEY:
        print("[WARN] GEMINI_API_KEY не задан!")
        return None
    google_host = "".join(["https://", "generativelanguage.", "googleapis.", "com"])
    url = f"{google_host}/v1beta/models/gemini-2.5-flash:generateContent?key={GEMINI_API_KEY}"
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

def merge_and_save_game(item: Dict[str, Any], hashes: Dict[str, str], updated_at: str) -> Dict[str, Any]:
    game_id = slugify(item["title"])
    game_file = GAMES_DIR / f"{game_id}.json"
    card = load_json(game_file, {
        "id": game_id, "title": item["title"], "cover_url": item["cover_url"],
        "store": item["store"], "ru_localization": item["ru_localization"],
        "genre": item["genre"], "current_stage": "Анонс", "has_conflict": False,
        "updated_at": updated_at, "stages": {s: [] for s in STAGES_ORDER}
    })
    hash_key = f"{game_id}:{item['source']}"
    new_hash = compute_sha256(item["clean_text"])
    if new_hash == hashes.get(hash_key) and game_file.exists():
        print(f"[CACHE HIT] {item['title']} ({item['source']})")
    else:
        print(f"[AI EXTRACT] {item['title']} ({item['source']})")
        ai_fact = call_gemini_extractor(item["clean_text"])
        time.sleep(1.5)
        if ai_fact:
            hashes[hash_key] = new_hash
            stage = ai_fact.get("stage", "Анонс")
            if stage not in STAGES_ORDER:
                stage = "Анонс"
            entries = card["stages"].setdefault(stage, [])
            new_start = ai_fact.get("date_start")
            for e in entries:
                if e.get("source") != item["source"] and e.get("date_start") and new_start and e.get("date_start") != new_start:
                    card["has_conflict"] = True
            block = {
                "source": item["source"], "date_start": new_start, "date_end": ai_fact.get("date_end"),
                "region": ai_fact.get("region", "Не указан"), "access_type": ai_fact.get("access_type", "не указано"),
                "wipe_info": ai_fact.get("wipe_info", "нет данных"), "summary": ai_fact.get("summary", ""),
                "confidence": ai_fact.get("confidence", "unconfirmed"), "media": item["media"], "parsed_at": updated_at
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
            save_json(game_file, card)

    curr_blocks = card["stages"].get(card["current_stage"], [])
    latest = curr_blocks[-1] if curr_blocks else {}
    return {
        "id": card["id"], "title": card["title"], "cover_url": card["cover_url"],
        "current_stage": card["current_stage"], "date_start": latest.get("date_start"),
        "date_end": latest.get("date_end"), "store": card["store"],
        "ru_localization": card["ru_localization"], "genre": card["genre"],
        "has_conflict": card["has_conflict"], "updated_at": card["updated_at"]
    }

def main() -> None:
    ensure_dirs()
    updated_at = now_msk_iso()
    hashes = load_json(HASHES_FILE, {})
    index_map = {g["id"]: g for g in load_json(INDEX_FILE, {"games": []}).get("games", [])}
    watchlist_file = DATA_DIR / "watchlist_steam.json"
    steam_ids = load_json(watchlist_file, [2358720, 1623730, 2074920, 2139460, 2767030])
    if not watchlist_file.exists():
        save_json(watchlist_file, steam_ids)

    items: List[Dict[str, Any]] = []
    for app_id in steam_ids:
        it = fetch_steam_game_data(app_id)
        if it:
            items.append(it)
        time.sleep(0.5)
    items.extend(fetch_mmo13_items(limit=15))

    for it in items:
        entry = merge_and_save_game(it, hashes, updated_at)
        index_map[entry["id"]] = entry

    save_json(HASHES_FILE, hashes)
    save_json(INDEX_FILE, {
        "updated_at_msk": updated_at,
        "total_games": len(index_map),
        "games": sorted(index_map.values(), key=lambda x: x.get("updated_at", ""), reverse=True)
    })
    print(f"Done! Total games: {len(index_map)}")

if __name__ == "__main__":
    main()
