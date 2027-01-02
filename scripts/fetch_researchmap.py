from datetime import datetime, timedelta, timezone
import html
import io
import json
import os
import re
import time
from urllib.parse import parse_qs, urljoin, urlparse

import pymupdf as fitz
import requests
from bs4 import BeautifulSoup
from PIL import Image, ImageStat
from playwright.sync_api import sync_playwright

PERMALINK = "yiwasa"
WEB_BASE = f"https://researchmap.jp/{PERMALINK}"
DATA_PATH = "data/researchmap.json"
AUTO_IMG_DIR = "images/auto"
FORCE_REFRESH = os.environ.get("FORCE_REFRESH", "false").lower() == "true"

CATEGORIES = [
    {"key": "published_papers", "label": "論文", "fetch_thumb": True, "thumb_policy": "pdf_only"},
    {"key": "books_etc", "label": "書籍等出版物", "fetch_thumb": True, "thumb_policy": "book_or_web"},
    {"key": "misc", "label": "MISC", "fetch_thumb": True, "thumb_policy": "pdf_or_web"},
    {"key": "works", "label": "Works(作品等)", "fetch_thumb": True, "thumb_policy": "web"},
    {"key": "presentations", "label": "講演・口頭発表等", "fetch_thumb": False, "thumb_policy": "none"},
    {"key": "social_contribution", "label": "社会貢献活動", "fetch_thumb": True, "thumb_policy": "web"},
    {"key": "awards", "label": "受賞", "fetch_thumb": False, "thumb_policy": "none"},
    {"key": "media_coverage", "label": "メディア報道", "fetch_thumb": True, "thumb_policy": "web"},
]

HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; ResearchmapPortfolioBot/1.0)",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/pdf,*/*;q=0.8",
    "Accept-Language": "ja,en-US;q=0.9,en;q=0.8",
}

SESSION = requests.Session()
SESSION.headers.update(HEADERS)

NG_TITLE_KEYWORDS = [
    "404", "not found", "page not found", "見つかりません", "見つかりませんでした",
    "存在しません", "削除されました", "移転しました", "ページは移動",
    "just a moment", "attention required", "verify you are human", "are you a robot",
    "ロボットではない", "ロボットではありません", "access denied", "forbidden",
    "service unavailable", "error",
]

NG_BODY_KEYWORDS = [
    "ページが見つかりません", "お探しのページは見つかりませんでした",
    "このページは移転しました", "ページは移動しました",
    "verify you are human", "checking your browser before accessing",
    "enable javascript and cookies to continue", "私はロボットではありません",
]


def parse_jp_date(text):
    """'2026年9月14日' や '2026年1月' などを 'YYYY-MM-DD' 形式に変換する"""
    if not text:
        return ""
    m = re.search(r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日", text)
    if m:
        return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    m = re.search(r"(\d{4})\s*年\s*(\d{1,2})\s*月", text)
    if m:
        return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-01"
    m = re.search(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})", text)
    if m:
        return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    m = re.search(r"(\d{4})[-/](\d{1,2})", text)
    if m:
        return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-01"
    m = re.search(r"\b(19|20)\d{2}\b", text)
    if m:
        return f"{m.group(0)}-01-01"
    return ""


def extract_id_from_href(href, category_key, index):
    if href:
        tail = href.split("?")[0].rstrip("/").split("/")[-1]
        safe_tail = re.sub(r"[^a-zA-Z0-9_-]", "", tail)
        if safe_tail and safe_tail != category_key:
            return f"{category_key}_{safe_tail}"
    return f"{category_key}_{index}"


def normalize_isbn(raw_isbn):
    return re.sub(r"[^0-9X]", "", str(raw_isbn).upper())


def isbn10_to_13(isbn10):
    core = "978" + isbn10[:9]
    total = sum(int(d) * (1 if i % 2 == 0 else 3) for i, d in enumerate(core))
    check = (10 - (total % 10)) % 10
    return core + str(check)


def extract_isbns_from_text(text):
    isbns = []
    if not text:
        return isbns
    for m in re.finditer(r"ISBN[-:\s]*([0-9X\-]{10,17})", text, re.IGNORECASE):
        cleaned = normalize_isbn(m.group(1))
        if len(cleaned) == 13 and cleaned.isdigit():
            if cleaned not in isbns:
                isbns.append(cleaned)
        elif len(cleaned) == 10 and cleaned[:9].isdigit() and (cleaned[9].isdigit() or cleaned[9] == "X"):
            converted = isbn10_to_13(cleaned)
            if converted not in isbns:
                isbns.append(converted)
            if cleaned not in isbns:
                isbns.append(cleaned)
    return isbns


def is_valid_image(img):
    w, h = img.size
    if w < 100 or h < 100:
        return False, f"too_small({w}x{h})"
    aspect = max(w / h, h / w)
    if aspect > 3.0:
        return False, f"bad_aspect({w}x{h})"
    rgb = img.convert("RGB")
    stat = ImageStat.Stat(rgb)
    max_stddev = max(stat.stddev)
    if max_stddev < 12.0:
        return False, f"blank_or_solid(stddev={max_stddev:.1f})"
    return True, "ok"


def save_webp(img, save_path, max_size=(600, 600), quality=82):
    rgb = img.convert("RGB")
    rgb.thumbnail(max_size)
    rgb.save(save_path, format="WEBP", quality=quality, method=6)
    return True


def save_pdf_first_page(pdf_bytes, save_path):
    doc = None
    try:
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        if doc.page_count == 0:
            return False, "empty_pdf"
        page = doc.load_page(0)
        pix = page.get_pixmap(matrix=fitz.Matrix(1.2, 1.2))
        img = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
        valid, reason = is_valid_image(img)
        if not valid:
            return False, reason
        save_webp(img, save_path, max_size=(600, 800))
        return True, "ok"
    except Exception as e:
        return False, f"pdf_error({type(e).__name__})"
    finally:
        if doc is not None:
            doc.close()


def save_image_bytes(img_bytes, save_path):
    if not img_bytes or len(img_bytes) < 1500:
        return False, "tiny_bytes"
    try:
        img = Image.open(io.BytesIO(img_bytes))
        valid, reason = is_valid_image(img)
        if not valid:
            return False, reason
        save_webp(img, save_path, max_size=(600, 600))
        return True, "ok"
    except Exception as e:
        return False, f"img_error({type(e).__name__})"


def detect_error_page(soup):
    title_text = ""
    if soup.title and soup.title.string:
        title_text = soup.title.string.strip().lower()
    for kw in NG_TITLE_KEYWORDS:
        if kw in title_text:
            return f"ng_title({kw})"
    body_text = soup.get_text(" ", strip=True)[:2000].lower()
    for kw in NG_BODY_KEYWORDS:
        if kw in body_text:
            return f"ng_body({kw})"
    return None


def try_fetch_book_cover(isbns, save_path):
    for isbn in isbns:
        if len(isbn) == 13:
            try:
                resp = requests.get(f"https://api.openbd.jp/v1/get?isbn={isbn}", headers=HEADERS, timeout=15)
                if resp.status_code == 200:
                    data = resp.json()
                    if isinstance(data, list) and data and isinstance(data[0], dict):
                        cover_url = (data[0].get("summary") or {}).get("cover", "")
                        if cover_url:
                            img_resp = requests.get(cover_url, headers=HEADERS, timeout=15)
                            if img_resp.status_code == 200:
                                ok, _ = save_image_bytes(img_resp.content, save_path)
                                if ok:
                                    return True, "ISBN(openBD)"
            except Exception:
                pass
        try:
            ndl_url = f"https://ndlsearch.ndl.go.jp/thumbnail/{isbn}.jpg"
            resp = requests.get(ndl_url, headers=HEADERS, timeout=15, allow_redirects=True)
            if resp.status_code == 200:
                ok, _ = save_image_bytes(resp.content, save_path)
                if ok:
                    return True, "ISBN(NDL)"
        except Exception:
            pass
        try:
            gb_url = f"https://www.googleapis.com/books/v1/volumes?q=isbn:{isbn}"
            resp = requests.get(gb_url, headers=HEADERS, timeout=15)
            if resp.status_code == 200:
                items = resp.json().get("items", [])
                if isinstance(items, list) and items and isinstance(items[0], dict):
                    links = (items[0].get("volumeInfo") or {}).get("imageLinks") or {}
                    img_url = links.get("thumbnail") or links.get("smallThumbnail") or ""
                    if img_url:
                        img_url = img_url.replace("http://", "https://")
                        img_resp = requests.get(img_url, headers=HEADERS, timeout=15)
                        if img_resp.status_code == 200:
                            ok, _ = save_image_bytes(img_resp.content, save_path)
                            if ok:
                                return True, "ISBN(GoogleBooks)"
        except Exception:
            pass
    return False, "isbn_not_found"


def extract_youtube_id(url):
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    if "youtu.be" in host:
        vid = parsed.path.lstrip("/").split("/")[0]
        return vid if vid else None
    if "youtube.com" in host:
        if parsed.path == "/watch":
            return parse_qs(parsed.query).get("v", [None])[0]
        if parsed.path.startswith(("/embed/", "/shorts/")):
            parts = parsed.path.strip("/").split("/")
            return parts[1] if len(parts) > 1 else None
    return None


def fetch_with_retry(url, timeout=20, retries=1):
    last_exc = None
    is_jstage = "jstage.jst.go.jp" in url.lower() or "doi.org/" in url.lower()
    for attempt in range(retries + 1):
        if attempt > 0:
            time.sleep(5)
        elif is_jstage:
            time.sleep(2)
        try:
            resp = SESSION.get(url, timeout=timeout, allow_redirects=True)
            if resp.status_code in (429, 500, 502, 503, 504) and attempt < retries:
                continue
            return resp
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
            last_exc = e
            if attempt < retries:
                continue
            raise
    if last_exc:
        raise last_exc


def try_fetch_thumbnail(urls, save_path, policy="web"):
    prefer_pdf = policy in ("pdf_only", "pdf_or_web")
    pdf_only = policy == "pdf_only"
    allow_screenshot = policy != "pdf_only"
    last_reason = "no_url"

    for url in urls:
        yt_id = extract_youtube_id(url)
        if yt_id:
            for yt_img in (
                f"https://img.youtube.com/vi/{yt_id}/hqdefault.jpg",
                f"https://img.youtube.com/vi/{yt_id}/mqdefault.jpg",
            ):
                try:
                    yt_resp = requests.get(yt_img, headers=HEADERS, timeout=15)
                    if yt_resp.status_code == 200:
                        ok, _ = save_image_bytes(yt_resp.content, save_path)
                        if ok:
                            return True, "YouTube"
                except Exception:
                    pass

        target_url = url
        skip_screenshot = False
        try:
            resp = fetch_with_retry(url, timeout=60, retries=2)
            status = resp.status_code
            if status in (404, 410) or status >= 500:
                last_reason = f"http_{status}"
                continue
            if status == 200:
                target_url = resp.url
                content_type = resp.headers.get("Content-Type", "").lower()
                if "application/pdf" in content_type or target_url.lower().endswith(".pdf"):
                    ok, reason = save_pdf_first_page(resp.content, save_path)
                    if ok:
                        return True, "PDF(direct)"
                    last_reason = reason
                    continue
                if "text/html" in content_type:
                    soup = BeautifulSoup(resp.text, "html.parser")
                    ng_reason = detect_error_page(soup)
                    if ng_reason:
                        last_reason = ng_reason
                        continue
                    if prefer_pdf:
                        pdf_candidates = []
                        pdf_meta = soup.find("meta", attrs={"name": "citation_pdf_url"})
                        if pdf_meta and pdf_meta.get("content"):
                            pdf_candidates.append(urljoin(target_url, pdf_meta["content"].strip()))
                        if "jstage.jst.go.jp/article/" in target_url and "/_article" in target_url:
                            pdf_candidates.append(re.sub(r"/_article.*$", "/_pdf", target_url))
                        for a_tag in soup.find_all("a", href=True):
                            href = a_tag["href"].strip()
                            if ".pdf" in href.lower() or "/_pdf" in href.lower():
                                pdf_candidates.append(urljoin(target_url, href))
                        seen = set()
                        for pdf_url in pdf_candidates:
                            if pdf_url in seen:
                                continue
                            seen.add(pdf_url)
                            if len(seen) > 3:
                                break
                            try:
                                pdf_resp = fetch_with_retry(pdf_url, timeout=60, retries=2)
                                if (
                                    pdf_resp.status_code == 200
                                    and (
                                        "pdf" in pdf_resp.headers.get("Content-Type", "").lower()
                                        or pdf_resp.content[:4] == b"%PDF"
                                    )
                                ):
                                    ok, _ = save_pdf_first_page(pdf_resp.content, save_path)
                                    if ok:
                                        return True, "PDF(extracted)"
                            except Exception:
                                pass
                        if pdf_only:
                            last_reason = "pdf_not_found"
                            continue
                    og_meta = soup.find("meta", attrs={"property": "og:image"}) or soup.find(
                        "meta", attrs={"name": "twitter:image"}
                    )
                    if og_meta and og_meta.get("content"):
                        img_url = urljoin(target_url, og_meta["content"].strip())
                        try:
                            img_resp = requests.get(img_url, headers=HEADERS, timeout=15)
                            if img_resp.status_code == 200:
                                ok, reason = save_image_bytes(img_resp.content, save_path)
                                if ok:
                                    return True, "OGP"
                                last_reason = f"ogp_{reason}"
                        except Exception:
                            pass
            else:
                last_reason = f"http_{status}"
                skip_screenshot = status not in (401, 403)
        except Exception as e:
            last_reason = f"req_{type(e).__name__}"

        if allow_screenshot and not skip_screenshot:
            screenshot_url = f"https://image.thum.io/get/width/600/crop/450/wait/3/noanimate/{target_url}"
            try:
                shot_resp = requests.get(screenshot_url, headers=HEADERS, timeout=30)
                if shot_resp.status_code == 200:
                    ok, reason = save_image_bytes(shot_resp.content, save_path)
                    if ok:
                        return True, "Screenshot"
                    last_reason = f"shot_{reason}"
                else:
                    last_reason = f"shot_http_{shot_resp.status_code}"
            except Exception as e:
                last_reason = f"shot_{type(e).__name__}"

    return False, last_reason


def pw_get_html(page, url, retries=2):
    """PlaywrightでURLを開き、200であればHTMLを返す"""
    for attempt in range(retries + 1):
        try:
            resp = page.goto(url, wait_until="domcontentloaded", timeout=30000)
            status = resp.status if resp else 0
            if status == 200:
                time.sleep(0.8)
                return page.content()
            print(f"[WARN] HTTP {status} for {url} (attempt {attempt + 1})")
        except Exception as e:
            print(f"[WARN] Playwright error for {url}: {e} (attempt {attempt + 1})")
        time.sleep(2)
    return ""


def parse_existing_profile():
    default_profile = {
        "name": PERMALINK,
        "affiliation": "",
        "avatar": "",
        "bio": "",
        "url": WEB_BASE,
    }
    if os.path.exists(DATA_PATH):
        try:
            with open(DATA_PATH, "r", encoding="utf-8") as f:
                existing = json.load(f).get("profile")
            if isinstance(existing, dict) and existing:
                return existing
        except Exception:
            pass
    return default_profile


def extract_profile_from_soup(top_soup, used_files):
    profile = parse_existing_profile()
    if profile.get("avatar"):
        used_files.add(os.path.basename(profile["avatar"]))

    if top_soup is not None:
        name_el = top_soup.select_one("h1.rm-researcher-name")
        if name_el:
            profile["name"] = name_el.get_text(" ", strip=True)

    for manual_avatar in ("images/avatar.png", "images/avatar.jpg", "images/avatar.webp"):
        if os.path.exists(manual_avatar):
            profile["avatar"] = manual_avatar
            break
    profile["url"] = WEB_BASE
    return profile


def parse_items_from_container(container, category_key):
    items = []
    if container is None:
        return items
    for li in container.select("ul.rm-cv-list-group > li.list-group-item"):
        title_a = li.select_one("a.rm-cv-list-title")
        if not title_a:
            continue
        title = html.unescape(title_a.get_text(" ", strip=True))
        href = title_a.get("href", "").strip()
        detail_url = urljoin("https://researchmap.jp/", href) if href else ""
        item_id = extract_id_from_href(href, category_key, len(items))

        author_el = li.select_one("div.rm-cv-list-author")
        authors = html.unescape(author_el.get_text(" ", strip=True)) if author_el else ""

        content_div = li.select_one("div.rm-cv-list-content")
        subtitle = ""
        date_str = ""
        isbns = []
        if content_div:
            full_text = html.unescape(content_div.get_text(" ", strip=True))
            date_str = parse_jp_date(full_text)
            isbns = extract_isbns_from_text(full_text)
            child_divs = content_div.find_all("div", recursive=False)
            if len(child_divs) >= 3:
                raw_sub = html.unescape(child_divs[2].get_text(" ", strip=True))
                for badge in child_divs[2].select("span.rm-cv-list-label"):
                    raw_sub = raw_sub.replace(badge.get_text(strip=True), "")
                subtitle = re.sub(r"\s+", " ", raw_sub).strip()

        ext_urls = []
        for a_tag in li.select("a[href]"):
            ahref = a_tag.get("href", "").strip()
            if ahref.startswith("http") and "researchmap.jp/" not in ahref.lower():
                if ahref not in ext_urls:
                    ext_urls.append(ahref)
        if detail_url and not ext_urls:
            ext_urls.append(detail_url)

        items.append(
            {
                "id": item_id,
                "title": title,
                "subtitle": subtitle,
                "date": date_str,
                "modified": date_str,
                "authors": authors,
                "urls": ext_urls,
                "isbns": isbns,
                "detail_url": detail_url,
            }
        )
    return items


def parse_top_page_category(top_soup, category_key):
    """トップページ（マイポータル）内の該当カテゴリ枠（主要な業績）だけを抽出する"""
    if top_soup is None:
        return []
    body = top_soup.select_one(f"div.{category_key}-body")
    if body is None:
        heading = top_soup.find(id=category_key)
        if heading is not None:
            panel = heading.find_parent("div", class_="panel")
            if panel is not None:
                body = panel.select_one("div.panel-body")
    return parse_items_from_container(body, category_key)


def fetch_category_items_via_pw(page, category_key):
    """トップページに枠がないカテゴリ向けのフォールバック取得"""
    all_items = []
    seen_ids = set()
    start = 1
    limit = 100

    while True:
        url = f"{WEB_BASE}/{category_key}?limit={limit}&start={start}"
        html_text = pw_get_html(page, url)
        if not html_text:
            break
        soup = BeautifulSoup(html_text, "html.parser")
        items = parse_items_from_container(soup, category_key)
        if not items:
            break
        new_count = 0
        for it in items:
            if it["id"] not in seen_ids:
                seen_ids.add(it["id"])
                all_items.append(it)
                new_count += 1
        if new_count == 0:
            break

        next_start = start + limit
        has_next = any(
            f"start={next_start}" in (a.get("href") or "")
            for a in soup.select("ul.pagination a[href]")
        )
        if not has_next:
            break
        start = next_start

    return all_items


def cleanup_unused_images(used_files):
    removed = []
    if not os.path.isdir(AUTO_IMG_DIR):
        return removed
    for fname in os.listdir(AUTO_IMG_DIR):
        fpath = os.path.join(AUTO_IMG_DIR, fname)
        if os.path.isfile(fpath) and fname not in used_files:
            try:
                os.remove(fpath)
                removed.append(fname)
            except Exception as e:
                print(f"[WARN] Failed to remove unused file {fname}: {e}")
    return removed


def main():
    os.makedirs(os.path.dirname(DATA_PATH), exist_ok=True)
    os.makedirs(AUTO_IMG_DIR, exist_ok=True)

    print(f"[INFO] Start fetching researchmap top page via Playwright (FORCE_REFRESH={FORCE_REFRESH})")
    used_files = set()
    sections = []
    all_updates = []
    summary_logs = []

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=False,
            args=["--disable-blink-features=AutomationControlled"],
        )
        context = browser.new_context(locale="ja-JP")
        page = context.new_page()

        top_html = pw_get_html(page, WEB_BASE)
        top_soup = BeautifulSoup(top_html, "html.parser") if top_html else None
        profile = extract_profile_from_soup(top_soup, used_files)

        for cat in CATEGORIES:
            raw_items = parse_top_page_category(top_soup, cat["key"])
            if raw_items:
                print(f"[INFO] {cat['key']} ({cat['label']}): {len(raw_items)} item(s) from top page")
            else:
                print(f"[INFO] {cat['key']} ({cat['label']}): not found on top page, fetching category page...")
                raw_items = fetch_category_items_via_pw(page, cat["key"])
                print(f"[INFO] {cat['key']} ({cat['label']}): {len(raw_items)} item(s) from category page")

            parsed_items = []
            for raw in raw_items:
                item_id = raw["id"]
                title = raw["title"]
                urls = raw["urls"]
                isbns = raw["isbns"] if cat["key"] == "books_etc" else []
                thumb_rel = ""

                if cat["fetch_thumb"]:
                    thumb_filename = f"{item_id}.webp"
                    thumb_path = os.path.join(AUTO_IMG_DIR, thumb_filename)

                    if not FORCE_REFRESH and os.path.exists(thumb_path):
                        thumb_rel = f"{AUTO_IMG_DIR}/{thumb_filename}"
                        used_files.add(thumb_filename)
                        summary_logs.append(f"[CACHE] {item_id} | {title[:30]}")
                    elif urls or isbns:
                        fetched = False
                        method = ""
                        if isbns:
                            fetched, method = try_fetch_book_cover(isbns, thumb_path)
                        if not fetched and urls:
                            external_only = [u for u in urls if "researchmap.jp/" not in u.lower()]
                            if external_only:
                                fetched, method = try_fetch_thumbnail(
                                    external_only,
                                    thumb_path,
                                    policy=cat["thumb_policy"],
                                )
                        if fetched:
                            thumb_rel = f"{AUTO_IMG_DIR}/{thumb_filename}"
                            used_files.add(thumb_filename)
                            summary_logs.append(f"[OK:{method}] {item_id} | {title[:30]}")
                        else:
                            if FORCE_REFRESH and os.path.exists(thumb_path):
                                try:
                                    os.remove(thumb_path)
                                except Exception:
                                    pass
                            summary_logs.append(f"[SKIP:{method}] {item_id} | {title[:30]}")
                    else:
                        summary_logs.append(f"[SKIP:no_url_or_isbn] {item_id} | {title[:30]}")

                date_str = raw["date"]
                parsed_items.append(
                    {
                        "id": item_id,
                        "title": title,
                        "subtitle": raw["subtitle"],
                        "date": date_str,
                        "modified": date_str,
                        "authors": raw["authors"],
                        "url": urls[0] if urls else "",
                        "image": thumb_rel,
                    }
                )
                all_updates.append(
                    {
                        "date": date_str,
                        "category_key": cat["key"],
                        "category_label": cat["label"],
                        "title": title,
                        "url": urls[0] if urls else "",
                    }
                )

            parsed_items.sort(key=lambda x: (x["date"], x["id"]), reverse=True)
            if parsed_items:
                sections.append(
                    {
                        "key": cat["key"],
                        "label": cat["label"],
                        "items": parsed_items,
                    }
                )

        browser.close()

    if not sections and os.path.exists(DATA_PATH):
        print("[WARN] No sections fetched. Keeping existing researchmap.json.")
        return

    removed_files = cleanup_unused_images(used_files)

    all_updates.sort(key=lambda x: x["date"], reverse=True)
    jst = timezone(timedelta(hours=9))
    updated_at = datetime.now(jst).strftime("%Y-%m-%d")

    output = {
        "updated_at": updated_at,
        "profile": profile,
        "recent_updates": all_updates[:5],
        "sections": sections,
    }

    with open(DATA_PATH, "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)

    print("\n===== Thumbnail Fetch Summary =====")
    for line in summary_logs:
        print(line)
    print(f"===== Cleanup: removed {len(removed_files)} unused file(s) =====")
    for fname in removed_files:
        print(f"[REMOVED] {fname}")


if __name__ == "__main__":
    main()