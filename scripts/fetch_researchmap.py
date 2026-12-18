from datetime import datetime, timedelta, timezone
import io
import json
import os
import re
from urllib.parse import urljoin

import fitz
import requests
from bs4 import BeautifulSoup
from PIL import Image

PERMALINK = "yiwasa"
API_BASE = f"https://api.researchmap.jp/{PERMALINK}"
DATA_PATH = "data/researchmap.json"
AUTO_IMG_DIR = "images/auto"

CATEGORIES = [
    {"key": "published_papers", "label": "論文", "fetch_thumb": True},
    {"key": "books_etc", "label": "書籍等出版物", "fetch_thumb": True},
    {"key": "misc", "label": "MISC", "fetch_thumb": True},
    {"key": "works", "label": "Works(作品等)", "fetch_thumb": True},
    {"key": "presentations", "label": "講演・口頭発表等", "fetch_thumb": False},
    {"key": "social_contribution", "label": "社会貢献活動", "fetch_thumb": True},
    {"key": "awards", "label": "受賞", "fetch_thumb": False},
    {"key": "media_coverage", "label": "メディア報道", "fetch_thumb": True},
]

HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; ResearchmapPortfolioBot/1.0)"
}


def pick_lang(value):
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        for lang in ("ja", "en"):
            if value.get(lang):
                return str(value[lang]).strip()
        for v in value.values():
            if v:
                return str(v).strip()
    return ""


def extract_id(item, category_key, index):
    raw_id = item.get("@id", "")
    if raw_id:
        tail = raw_id.rstrip("/").split("/")[-1]
        safe_tail = re.sub(r"[^a-zA-Z0-9_-]", "", tail)
        if safe_tail:
            return f"{category_key}_{safe_tail}"
    return f"{category_key}_{index}"


def extract_title(item):
    title_keys = [
        "paper_title",
        "book_title",
        "presentation_title",
        "award_name",
        "research_project_title",
        "social_contribution_title",
        "media_coverage_title",
        "committee_name",
        "work_title",
        "event",
        "title",
    ]
    for key in title_keys:
        if key in item:
            text = pick_lang(item[key])
            if text:
                return text
    return "(タイトルなし)"


def extract_subtitle(item):
    sub_keys = [
        "publication_name",
        "event",
        "publisher",
        "association",
        "offerer",
        "media_coverage_event",
        "promoter",
    ]
    for key in sub_keys:
        if key in item:
            text = pick_lang(item[key])
            if text:
                return text
    return ""


def extract_date(item):
    date_keys = [
        "publication_date",
        "from_date",
        "award_date",
        "date",
    ]
    for key in date_keys:
        val = item.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def extract_authors(item):
    authors_field = item.get("authors") or item.get("presenters") or item.get("winners")
    if not authors_field:
        return ""
    names = []
    if isinstance(authors_field, dict):
        author_list = authors_field.get("ja") or authors_field.get("en") or []
    elif isinstance(authors_field, list):
        author_list = authors_field
    else:
        author_list = []
    for a in author_list:
        if isinstance(a, dict):
            name = a.get("name") or pick_lang(a)
            if name:
                names.append(name)
        elif isinstance(a, str):
            names.append(a)
    return ", ".join(names)


def extract_urls(item):
    urls = []
    see_also = item.get("see_also", [])
    if isinstance(see_also, list):
        for entry in see_also:
            if isinstance(entry, dict) and entry.get("@id"):
                url = str(entry["@id"]).strip()
                if url.startswith("http") and url not in urls:
                    urls.append(url)
    identifiers = item.get("identifiers", {})
    if isinstance(identifiers, dict):
        dois = identifiers.get("doi", [])
        if isinstance(dois, list):
            for doi in dois:
                if doi:
                    doi_url = f"https://doi.org/{str(doi).strip()}"
                    if doi_url not in urls:
                        urls.append(doi_url)
    return urls


def normalize_isbn(raw_isbn):
    return re.sub(r"[^0-9X]", "", str(raw_isbn).upper())


def isbn10_to_13(isbn10):
    core = "978" + isbn10[:9]
    total = sum(int(d) * (1 if i % 2 == 0 else 3) for i, d in enumerate(core))
    check = (10 - (total % 10)) % 10
    return core + str(check)


def extract_isbns(item):
    raw_list = []
    identifiers = item.get("identifiers", {})
    if isinstance(identifiers, dict):
        for key in ("isbn", "isbn_13", "isbn_10", "ISBN"):
            val = identifiers.get(key)
            if isinstance(val, list):
                raw_list.extend(val)
            elif isinstance(val, (str, int)):
                raw_list.append(val)
    for key in ("isbn", "isbn_13", "isbn_10", "ISBN"):
        val = item.get(key)
        if isinstance(val, list):
            raw_list.extend(val)
        elif isinstance(val, (str, int)):
            raw_list.append(val)

    isbns = []
    for raw in raw_list:
        if not isinstance(raw, (str, int)):
            continue
        cleaned = normalize_isbn(raw)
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


def try_fetch_book_cover(isbns, save_path):
    if os.path.exists(save_path):
        return True
    for isbn in isbns:
        # 1. openBD（主にISBN-13対応）
        if len(isbn) == 13:
            try:
                resp = requests.get(
                    f"https://api.openbd.jp/v1/get?isbn={isbn}",
                    headers=HEADERS,
                    timeout=15,
                )
                if resp.status_code == 200:
                    data = resp.json()
                    if isinstance(data, list) and data and isinstance(data[0], dict):
                        cover_url = (data[0].get("summary") or {}).get("cover", "")
                        if cover_url:
                            img_resp = requests.get(cover_url, headers=HEADERS, timeout=15)
                            if img_resp.status_code == 200 and save_image_bytes(img_resp.content, save_path):
                                return True
            except Exception:
                pass

        # 2. 国立国会図書館サーチ（NDL）
        try:
            ndl_url = f"https://ndlsearch.ndl.go.jp/thumbnail/{isbn}.jpg"
            resp = requests.get(ndl_url, headers=HEADERS, timeout=15, allow_redirects=True)
            if resp.status_code == 200 and save_image_bytes(resp.content, save_path):
                return True
        except Exception:
            pass

        # 3. Google Books API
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
                        if img_resp.status_code == 200 and save_image_bytes(img_resp.content, save_path):
                            return True
        except Exception:
            pass
    return False


def save_pdf_first_page(pdf_bytes, save_path):
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    if doc.page_count == 0:
        doc.close()
        return False
    page = doc.load_page(0)
    pix = page.get_pixmap(matrix=fitz.Matrix(1.2, 1.2))
    img = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
    img.thumbnail((600, 800))
    img.save(save_path, format="PNG", optimize=True)
    doc.close()
    return True


def save_image_bytes(img_bytes, save_path):
    img = Image.open(io.BytesIO(img_bytes))
    if img.width < 100 or img.height < 100:
        return False
    img = img.convert("RGB")
    img.thumbnail((600, 600))
    img.save(save_path, format="PNG", optimize=True)
    return True


def try_fetch_thumbnail(urls, save_path, prefer_pdf=False):
    if os.path.exists(save_path):
        return True
    for url in urls:
        target_url = url
        try:
            resp = requests.get(url, headers=HEADERS, timeout=15, allow_redirects=True)
            if resp.status_code == 200:
                target_url = resp.url
                content_type = resp.headers.get("Content-Type", "").lower()
                if "application/pdf" in content_type or target_url.lower().endswith(".pdf"):
                    if save_pdf_first_page(resp.content, save_path):
                        return True
                    continue
                if "text/html" in content_type:
                    soup = BeautifulSoup(resp.text, "html.parser")
                    if prefer_pdf:
                        pdf_meta = soup.find("meta", attrs={"name": "citation_pdf_url"})
                        if pdf_meta and pdf_meta.get("content"):
                            pdf_url = urljoin(target_url, pdf_meta["content"].strip())
                            try:
                                pdf_resp = requests.get(pdf_url, headers=HEADERS, timeout=15)
                                if pdf_resp.status_code == 200 and save_pdf_first_page(pdf_resp.content, save_path):
                                    return True
                            except Exception:
                                pass
                        for a_tag in soup.find_all("a", href=True):
                            href = a_tag["href"].strip()
                            if ".pdf" in href.lower():
                                pdf_url = urljoin(target_url, href)
                                try:
                                    pdf_resp = requests.get(pdf_url, headers=HEADERS, timeout=15)
                                    if (
                                        pdf_resp.status_code == 200
                                        and "pdf" in pdf_resp.headers.get("Content-Type", "").lower()
                                        and save_pdf_first_page(pdf_resp.content, save_path)
                                    ):
                                        return True
                                except Exception:
                                    pass
                                break
                    og_meta = soup.find("meta", attrs={"property": "og:image"}) or soup.find(
                        "meta", attrs={"name": "twitter:image"}
                    )
                    if og_meta and og_meta.get("content"):
                        img_url = urljoin(target_url, og_meta["content"].strip())
                        try:
                            img_resp = requests.get(img_url, headers=HEADERS, timeout=15)
                            if img_resp.status_code == 200 and save_image_bytes(img_resp.content, save_path):
                                return True
                        except Exception:
                            pass
        except Exception:
            pass

        screenshot_url = f"https://image.thum.io/get/width/600/crop/450/noanimate/{target_url}"
        try:
            shot_resp = requests.get(screenshot_url, headers=HEADERS, timeout=25)
            if shot_resp.status_code == 200 and save_image_bytes(shot_resp.content, save_path):
                return True
        except Exception:
            continue
    return False


def download_raw_image(url, save_path):
    try:
        resp = requests.get(url, headers=HEADERS, timeout=15, allow_redirects=True)
        if resp.status_code != 200:
            return False
        img = Image.open(io.BytesIO(resp.content))
        img = img.convert("RGB")
        img.thumbnail((800, 800))
        img.save(save_path, format="PNG", optimize=True)
        return True
    except Exception:
        return False


def process_bio_html(bio_html):
    if not bio_html:
        return ""
    soup = BeautifulSoup(bio_html, "html.parser")
    for idx, img in enumerate(soup.find_all("img")):
        src = img.get("src", "").strip()
        if not src:
            continue
        abs_url = urljoin("https://researchmap.jp/", src)
        save_path = os.path.join(AUTO_IMG_DIR, f"bio_{idx}.png")
        if download_raw_image(abs_url, save_path):
            img["src"] = f"{AUTO_IMG_DIR}/bio_{idx}.png"
        else:
            img["src"] = abs_url
    for a_tag in soup.find_all("a", href=True):
        href = a_tag["href"].strip()
        if href.startswith("/"):
            a_tag["href"] = urljoin("https://researchmap.jp/", href)
        a_tag["target"] = "_blank"
        a_tag["rel"] = "noopener noreferrer"
    return str(soup)


def fetch_profile():
    os.makedirs(AUTO_IMG_DIR, exist_ok=True)
    page_url = f"https://researchmap.jp/{PERMALINK}"
    default_profile = {
        "name": PERMALINK,
        "affiliation": "",
        "avatar": "",
        "bio": "",
        "url": page_url,
    }
    if os.path.exists(DATA_PATH):
        try:
            with open(DATA_PATH, "r", encoding="utf-8") as f:
                existing_profile = json.load(f).get("profile")
            if isinstance(existing_profile, dict) and existing_profile:
                default_profile = existing_profile
        except Exception:
            pass

    try:
        resp = requests.get(API_BASE, headers=HEADERS, timeout=20)
        if resp.status_code != 200:
            print(f"[WARN] Failed to fetch profile API (status={resp.status_code}). Keeping existing profile.")
            return default_profile
        data = resp.json()
        family = pick_lang(data.get("family_name", ""))
        given = pick_lang(data.get("given_name", ""))
        full_name = f"{family} {given}".strip() or PERMALINK
        affiliation = ""
        affs = data.get("affiliations", [])
        if isinstance(affs, list) and affs:
            aff_obj = affs[0].get("affiliation", {})
            section_obj = affs[0].get("section", {})
            job_obj = affs[0].get("job", {})
            parts = [pick_lang(aff_obj), pick_lang(section_obj), pick_lang(job_obj)]
            affiliation = " ".join([p for p in parts if p])

        avatar_raw = data.get("avatar", "")
        if isinstance(avatar_raw, dict):
            avatar_raw = avatar_raw.get("@id", "") or avatar_raw.get("url", "")
        avatar_url = ""
        if isinstance(avatar_raw, str) and avatar_raw.strip():
            avatar_url = urljoin("https://researchmap.jp/", avatar_raw.strip())
        else:
            avatar_url = f"https://researchmap.jp/{PERMALINK}/avatar.jpg"

        avatar_rel = ""
        avatar_path = os.path.join(AUTO_IMG_DIR, "avatar.png")
        if download_raw_image(avatar_url, avatar_path):
            avatar_rel = f"{AUTO_IMG_DIR}/avatar.png"
        else:
            print(f"[WARN] Failed to download avatar from {avatar_url}")
            if os.path.exists(avatar_path):
                avatar_rel = f"{AUTO_IMG_DIR}/avatar.png"

        bio_raw = pick_lang(data.get("profile", ""))
        bio_html = process_bio_html(bio_raw)

        return {
            "name": full_name,
            "affiliation": affiliation,
            "avatar": avatar_rel,
            "bio": bio_html,
            "url": page_url,
        }
    except Exception as e:
        print(f"[WARN] Error fetching profile: {e}. Keeping existing profile.")
        return default_profile


def fetch_category_items(category_key):
    all_items = []
    start = 1
    limit = 100
    while True:
        url = f"{API_BASE}/{category_key}?limit={limit}&start={start}"
        try:
            resp = requests.get(url, headers=HEADERS, timeout=20)
            if resp.status_code != 200:
                break
            data = resp.json()
            items = data.get("items", [])
            if not items:
                break
            all_items.extend(items)
            total = data.get("total_items", len(all_items))
            start += limit
            if start > total:
                break
        except Exception:
            break
    return all_items


def main():
    os.makedirs(os.path.dirname(DATA_PATH), exist_ok=True)
    os.makedirs(AUTO_IMG_DIR, exist_ok=True)

    profile = fetch_profile()
    sections = []
    all_updates = []

    for cat in CATEGORIES:
        raw_items = fetch_category_items(cat["key"])
        major_items = [raw for raw in raw_items if raw.get("major_achievement")]
        target_items = major_items if major_items else raw_items
        parsed_items = []
        for idx, raw in enumerate(target_items):
            item_id = extract_id(raw, cat["key"], idx)
            urls = extract_urls(raw)
            isbns = extract_isbns(raw) if cat["key"] == "books_etc" else []
            thumb_rel = ""
            if cat["fetch_thumb"] and (urls or isbns):
                thumb_path = os.path.join(AUTO_IMG_DIR, f"{item_id}.png")
                fetched = False
                if isbns:
                    fetched = try_fetch_book_cover(isbns, thumb_path)
                if not fetched and urls:
                    fetched = try_fetch_thumbnail(
                        urls,
                        thumb_path,
                        prefer_pdf=(cat["key"] == "published_papers"),
                    )
                if fetched:
                    thumb_rel = f"{AUTO_IMG_DIR}/{item_id}.png"
            title = extract_title(raw)
            date_str = extract_date(raw)
            modified_raw = str(raw.get("modified", "")).strip()
            modified_date = modified_raw[:10] if len(modified_raw) >= 10 else date_str
            parsed_items.append(
                {
                    "id": item_id,
                    "title": title,
                    "subtitle": extract_subtitle(raw),
                    "date": date_str,
                    "modified": modified_date,
                    "authors": extract_authors(raw),
                    "url": urls[0] if urls else "",
                    "image": thumb_rel,
                }
            )
            all_updates.append(
                {
                    "date": modified_date or date_str,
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

    if not sections and os.path.exists(DATA_PATH):
        print("[WARN] No sections fetched. Keeping existing researchmap.json.")
        return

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


if __name__ == "__main__":
    main()
