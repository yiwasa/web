from datetime import datetime, timedelta, timezone
import html
import io
import json
import os
import re
import time
from urllib.parse import parse_qs, urljoin, urlparse

import fitz
import requests
from bs4 import BeautifulSoup
from PIL import Image, ImageStat

PERMALINK = "yiwasa"
API_BASE = f"https://api.researchmap.jp/{PERMALINK}"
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
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/pdf,*/*;q=0.8",
    "Accept-Language": "ja,en-US;q=0.9,en;q=0.8",
}

SESSION = requests.Session()
SESSION.headers.update(HEADERS)

NG_TITLE_KEYWORDS = [
    "404",
    "not found",
    "page not found",
    "見つかりません",
    "見つかりませんでした",
    "存在しません",
    "削除されました",
    "移転しました",
    "ページは移動",
    "just a moment",
    "attention required",
    "verify you are human",
    "are you a robot",
    "ロボットではない",
    "ロボットではありません",
    "access denied",
    "forbidden",
    "service unavailable",
    "error",
]

NG_BODY_KEYWORDS = [
    "ページが見つかりません",
    "お探しのページは見つかりませんでした",
    "このページは移転しました",
    "ページは移動しました",
    "verify you are human",
    "checking your browser before accessing",
    "enable javascript and cookies to continue",
    "私はロボットではありません",
]


def pick_lang(value):
    if isinstance(value, str):
        return html.unescape(value).strip()
    if isinstance(value, dict):
        for lang in ("ja", "en"):
            if value.get(lang):
                return html.unescape(str(value[lang])).strip()
        for v in value.values():
            if v:
                return html.unescape(str(v)).strip()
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
    non_doi_urls = []
    doi_urls = []

    see_also = item.get("see_also", [])
    if isinstance(see_also, list):
        for entry in see_also:
            if isinstance(entry, dict) and entry.get("@id"):
                url = str(entry["@id"]).strip()
                if not url.startswith("http"):
                    continue
                if "api.researchmap.jp/" in url.lower():
                    continue
                if "doi.org/" in url.lower():
                    if url not in doi_urls:
                        doi_urls.append(url)
                else:
                    if url not in non_doi_urls:
                        non_doi_urls.append(url)

    identifiers = item.get("identifiers", {})
    if isinstance(identifiers, dict):
        dois = identifiers.get("doi", [])
        if isinstance(dois, list):
            for doi in dois:
                if doi:
                    doi_url = f"https://doi.org/{str(doi).strip()}"
                    if doi_url not in doi_urls:
                        doi_urls.append(doi_url)

    return non_doi_urls + doi_urls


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
            qs = parse_qs(parsed.query)
            return qs.get("v", [None])[0]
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


def resolve_doi_url(url):
    if not url.lower().startswith("https://doi.org/"):
        return url
    doi = url[len("https://doi.org/"):].strip()
    if not doi:
        return url

    try:
        resp = requests.get(
            f"https://api.japanlinkcenter.org/dois/{doi}",
            headers=HEADERS,
            timeout=15,
        )
        if resp.status_code == 200:
            data = resp.json().get("data") or {}
            resolved = data.get("url", "")
            if isinstance(resolved, str) and resolved.startswith("http"):
                return resolved
    except Exception:
        pass

    try:
        resp = requests.get(
            f"https://api.crossref.org/works/{doi}",
            headers=HEADERS,
            timeout=15,
        )
        if resp.status_code == 200:
            msg = resp.json().get("message") or {}
            resolved = ((msg.get("resource") or {}).get("primary") or {}).get("URL", "")
            if isinstance(resolved, str) and resolved.startswith("http"):
                return resolved
    except Exception:
        pass

    return url


def expand_jstage_urls(urls):
    expanded = []
    for u in urls:
        if "jstage.jst.go.jp/article/" in u and "/_article" in u:
            pdf_candidate = re.sub(r"/_article.*$", "/_pdf", u)
            if pdf_candidate not in expanded:
                expanded.append(pdf_candidate)
        if u not in expanded:
            expanded.append(u)
    return expanded


def try_fetch_thumbnail(urls, save_path, policy="web"):
    prefer_pdf = policy in ("pdf_only", "pdf_or_web")
    pdf_only = policy == "pdf_only"
    allow_screenshot = policy != "pdf_only"
    last_reason = "no_url"

    target_urls = urls
    for url in target_urls:
        orig_url = url
        url = resolve_doi_url(url)
        if orig_url != url:
            print(f"[DEBUG] DOI resolved: {orig_url} -> {url}")
        elif "doi.org/" in orig_url.lower():
            print(f"[DEBUG] DOI NOT resolved: {orig_url}")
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
            resp = fetch_with_retry(url, timeout=60, retries=3)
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
                            href_lower = href.lower()
                            if ".pdf" in href_lower or "/_pdf" in href_lower:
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
                print(f"[DEBUG] HTTP {status}: {url} (final: {resp.url})")
                last_reason = f"http_{status}"
                if status in (401, 403):
                    skip_screenshot = False
                else:
                    skip_screenshot = True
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


def download_raw_image(url, save_path):
    try:
        resp = requests.get(url, headers=HEADERS, timeout=15, allow_redirects=True)
        if resp.status_code != 200:
            return False
        img = Image.open(io.BytesIO(resp.content))
        save_webp(img, save_path, max_size=(800, 800), quality=85)
        return True
    except Exception:
        return False


def process_bio_html(bio_html, used_files):
    if not bio_html:
        return ""
    soup = BeautifulSoup(bio_html, "html.parser")
    for idx, img in enumerate(soup.find_all("img")):
        src = img.get("src", "").strip()
        if not src:
            continue
        abs_url = urljoin("https://researchmap.jp/", src)
        filename = f"bio_{idx}.webp"
        save_path = os.path.join(AUTO_IMG_DIR, filename)
        if download_raw_image(abs_url, save_path):
            img["src"] = f"{AUTO_IMG_DIR}/{filename}"
            used_files.add(filename)
        elif os.path.exists(save_path):
            img["src"] = f"{AUTO_IMG_DIR}/{filename}"
            used_files.add(filename)
        else:
            img["src"] = abs_url
    for a_tag in soup.find_all("a", href=True):
        href = a_tag["href"].strip()
        if href.startswith("/"):
            a_tag["href"] = urljoin("https://researchmap.jp/", href)
        a_tag["target"] = "_blank"
        a_tag["rel"] = "noopener noreferrer"
    return str(soup)


def fetch_profile(used_files):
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
            if default_profile.get("avatar"):
                used_files.add(os.path.basename(default_profile["avatar"]))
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
        if isinstance(avatar_raw, str) and avatar_raw.strip():
            avatar_url = urljoin("https://researchmap.jp/", avatar_raw.strip())
        else:
            avatar_url = f"https://researchmap.jp/{PERMALINK}/avatar.jpg"

        avatar_rel = ""
        for manual_avatar in ("images/avatar.png", "images/avatar.jpg", "images/avatar.webp"):
            if os.path.exists(manual_avatar):
                avatar_rel = manual_avatar
                break

        if not avatar_rel:
            avatar_filename = "avatar.webp"
            avatar_path = os.path.join(AUTO_IMG_DIR, avatar_filename)
            legacy_avatar_path = os.path.join(AUTO_IMG_DIR, "avatar.png")

            if download_raw_image(avatar_url, avatar_path):
                avatar_rel = f"{AUTO_IMG_DIR}/{avatar_filename}"
                used_files.add(avatar_filename)
            elif os.path.exists(avatar_path):
                print(f"[WARN] Failed to download avatar from {avatar_url}. Keeping existing avatar.webp.")
                avatar_rel = f"{AUTO_IMG_DIR}/{avatar_filename}"
                used_files.add(avatar_filename)
            elif os.path.exists(legacy_avatar_path):
                print(f"[WARN] Failed to download avatar from {avatar_url}. Keeping existing avatar.png.")
                avatar_rel = f"{AUTO_IMG_DIR}/avatar.png"
                used_files.add("avatar.png")
            else:
                print(f"[WARN] Failed to download avatar from {avatar_url}")

        bio_raw = pick_lang(data.get("profile", ""))
        bio_html = process_bio_html(bio_raw, used_files)

        return {
            "name": full_name,
            "affiliation": affiliation,
            "avatar": avatar_rel,
            "bio": bio_html,
            "url": page_url,
        }
    except Exception as e:
        print(f"[WARN] Error fetching profile: {e}. Keeping existing profile.")
        if default_profile.get("avatar"):
            used_files.add(os.path.basename(default_profile["avatar"]))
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

    print(f"[INFO] Start fetching researchmap data (FORCE_REFRESH={FORCE_REFRESH})")
    used_files = set()
    profile = fetch_profile(used_files)
    sections = []
    all_updates = []
    summary_logs = []

    for cat in CATEGORIES:
        raw_items = fetch_category_items(cat["key"])
        major_items = [raw for raw in raw_items if raw.get("major_achievement")]
        target_items = major_items if major_items else raw_items
        parsed_items = []

        for idx, raw in enumerate(target_items):
            item_id = extract_id(raw, cat["key"], idx)
            title = extract_title(raw)
            urls = extract_urls(raw)
            isbns = extract_isbns(raw) if cat["key"] == "books_etc" else []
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
                        fetched, method = try_fetch_thumbnail(
                            urls,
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
