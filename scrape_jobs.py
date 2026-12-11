import json
import re
import time
from datetime import datetime, timezone, timedelta
from bs4 import BeautifulSoup
from curl_cffi import requests

API_V5_URL = "https://hk.jobsdb.com/api/jobsearch/v5/search"
WEB_SEARCH_URL = "https://hk.jobsdb.com/jobs"

BASE_PARAMS = {
    "siteKey": "HK-Main",
    "sourcesystem": "houston",
    "keywords": "it business analyst",
    "salaryrange": "40000-50000",
    "salarytype": "monthly",
    "daterange": "3",  # 最近 3 日
    "sortmode": "ListedDate",
    "pageSize": 50,
    "locale": "en-HK",
}

HEADERS = {
    "Accept": "application/json, text/html, */*",
    "Referer": "https://hk.jobsdb.com/jobs",
    "Accept-Language": "en-HK,en;q=0.9,zh-HK;q=0.8",
}


def extract_js_object(text, marker):
    """從 HTML script 標籤中安全抽出 JS Object 並轉成 Python dict"""
    idx = text.find(marker)
    if idx == -1:
        return None
    start = text.find("{", idx + len(marker))
    if start == -1:
        return None

    depth = 0
    in_str = False
    escape = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    raw = text[start : i + 1]
                    try:
                        return json.loads(raw)
                    except json.JSONDecodeError:
                        # SEEK SSR 偶爾會輸出 JS 嘅 undefined，轉成 JSON null 再試
                        cleaned = re.sub(r":\s*undefined\b", ": null", raw)
                        try:
                            return json.loads(cleaned)
                        except json.JSONDecodeError:
                            return None
    return None


def find_jobs_list(obj):
    """遞迴搜尋 Redux / Next.js JSON 入面嘅職位陣列"""
    if isinstance(obj, dict):
        for key in ("jobs", "data"):
            val = obj.get(key)
            if (
                isinstance(val, list)
                and val
                and isinstance(val[0], dict)
                and ("title" in val[0] or "id" in val[0])
            ):
                return val
        for v in obj.values():
            found = find_jobs_list(v)
            if found:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = find_jobs_list(item)
            if found:
                return found
    return []


def parse_html_cards(html):
    """第三層後備：直接解析搜尋結果網頁嘅 HTML Job Cards"""
    soup = BeautifulSoup(html, "html.parser")
    cards = soup.select('article[data-automation="normalJob"], article[data-card-type="JobCard"], article')
    jobs = []
    for card in cards:
        job_id = str(card.get("data-job-id") or "")
        title_el = card.select_one('[data-automation="jobTitle"], h3 a, a[href*="/job/"]')
        if not title_el:
            continue

        title = title_el.get_text(strip=True)
        href = title_el.get("href", "")
        if not job_id and "/job/" in href:
            m = re.search(r"/job/(\d+)", href)
            if m:
                job_id = m.group(1)

        company_el = card.select_one('[data-automation="jobCompany"]')
        salary_el = card.select_one('[data-automation="jobSalary"]')
        loc_el = card.select_one('[data-automation="jobLocation"]')
        date_el = card.select_one('[data-automation="jobListingDate"]')
        teaser_el = card.select_one('[data-automation="jobShortDescription"]')
        bullets = [li.get_text(strip=True) for li in card.select("ul li") if li.get_text(strip=True)]

        jobs.append({
            "id": job_id,
            "title": title,
            "companyName": company_el.get_text(strip=True) if company_el else "Confidential",
            "salary": salary_el.get_text(strip=True) if salary_el else "",
            "location": loc_el.get_text(strip=True) if loc_el else "Hong Kong",
            "listingDateDisplay": date_el.get_text(strip=True) if date_el else "Recent",
            "teaser": teaser_el.get_text(strip=True) if teaser_el else "",
            "bulletPoints": bullets,
        })
    return jobs


def fetch_page_items(session, page):
    """依次嘗試 v5 API -> 網頁內嵌 Redux JSON -> HTML 卡片解析"""
    params = dict(BASE_PARAMS, page=page)

    # 1. 嘗試新版 v5 Search API
    try:
        resp = session.get(API_V5_URL, params=params, headers=HEADERS, timeout=20)
        if resp.status_code == 200:
            payload = resp.json()
            items = payload.get("data", [])
            if items:
                print(f"[Page {page}] Fetched {len(items)} jobs via v5 API")
                return items
        else:
            print(f"[Page {page}] v5 API returned HTTP {resp.status_code}, switching to SSR fallback...")
    except Exception as e:
        print(f"[Page {page}] v5 API error ({e}), switching to SSR fallback...")

    # 2. 後備：直接請求網頁版搜尋頁面
    web_params = {
        "keywords": BASE_PARAMS["keywords"],
        "salaryrange": BASE_PARAMS["salaryrange"],
        "salarytype": BASE_PARAMS["salarytype"],
        "daterange": BASE_PARAMS["daterange"],
        "sortmode": BASE_PARAMS["sortmode"],
        "page": page,
    }
    web_headers = dict(HEADERS, Accept="text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8")
    resp = session.get(WEB_SEARCH_URL, params=web_params, headers=web_headers, timeout=25)
    resp.raise_for_status()
    html = resp.text

    # 嘗試抽出 window.SEEK_REDUX_DATA
    redux_data = extract_js_object(html, "window.SEEK_REDUX_DATA")
    if redux_data:
        items = find_jobs_list(redux_data)
        if items:
            print(f"[Page {page}] Fetched {len(items)} jobs via SEEK_REDUX_DATA")
            return items

    # 嘗試抽出 __NEXT_DATA__
    soup = BeautifulSoup(html, "html.parser")
    next_script = soup.find("script", id="__NEXT_DATA__")
    if next_script and next_script.string:
        try:
            next_data = json.loads(next_script.string)
            items = find_jobs_list(next_data)
            if items:
                print(f"[Page {page}] Fetched {len(items)} jobs via __NEXT_DATA__")
                return items
        except json.JSONDecodeError:
            pass

    # 3. 最後防線：直接解析 HTML Job Cards
    items = parse_html_cards(html)
    print(f"[Page {page}] Fetched {len(items)} jobs via HTML cards")
    return items


def fetch_full_jd(session, job_id):
    """嘗試抓取單一職位嘅完整 JD 內文"""
    url = f"https://hk.jobsdb.com/job/{job_id}"
    web_headers = dict(HEADERS, Accept="text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8")
    try:
        resp = session.get(url, headers=web_headers, timeout=15)
        if resp.status_code != 200:
            return ""
        soup = BeautifulSoup(resp.text, "html.parser")
        jd_block = soup.find(attrs={"data-automation": "jobAdDetails"})
        if jd_block:
            return jd_block.get_text(separator="\n", strip=True)
    except Exception:
        pass
    return ""


def normalize_job(item):
    """統一整理不同來源嘅欄位格式"""
    job_id = str(item.get("id") or "")
    title = item.get("title") or "Untitled Role"

    advertiser = item.get("advertiser") if isinstance(item.get("advertiser"), dict) else {}
    company = item.get("companyName") or advertiser.get("description") or "Confidential"
    salary = item.get("salary") or item.get("salaryLabel") or "Salary undisclosed (Matched 40k-50k filter)"

    locations = item.get("locations")
    if isinstance(locations, list) and locations:
        loc_parts = [
            loc.get("label", "") if isinstance(loc, dict) else str(loc)
            for loc in locations
        ]
        location_str = ", ".join(p for p in loc_parts if p) or "Hong Kong"
    else:
        location_str = str(item.get("location") or "Hong Kong")

    work_types = item.get("workTypes")
    if isinstance(work_types, list) and work_types:
        wt_parts = [
            wt.get("label", "") if isinstance(wt, dict) else str(wt)
            for wt in work_types
        ]
        work_type_str = ", ".join(p for p in wt_parts if p) or "Full time"
    else:
        work_type_str = str(item.get("workType") or "Full time")

    posted_display = item.get("listingDateDisplay") or "Recent"
    posted_iso = item.get("listingDate") or ""
    teaser = item.get("teaser") or ""
    bullets = item.get("bulletPoints") if isinstance(item.get("bulletPoints"), list) else []

    return {
        "id": job_id,
        "title": title,
        "company": company,
        "salary": salary,
        "location": location_str,
        "workType": work_type_str,
        "postedDisplay": posted_display,
        "postedDate": posted_iso,
        "teaser": teaser,
        "bulletPoints": bullets,
        "fullDescription": "",
        "url": f"https://hk.jobsdb.com/job/{job_id}" if job_id else "",
    }


def main():
    session = requests.Session(impersonate="chrome")
    all_jobs = []
    seen_ids = set()

    # 最多抓頭 2 頁（最多 100 份職位）
    for page in range(1, 3):
        items = fetch_page_items(session, page)
        if not items:
            break

        for raw_item in items:
            job = normalize_job(raw_item)
            if job["id"] and job["id"] in seen_ids:
                continue
            if job["id"]:
                seen_ids.add(job["id"])

            # 為頭 25 份最新職位抓取完整 JD
            if len(all_jobs) < 25 and job["id"]:
                job["fullDescription"] = fetch_full_jd(session, job["id"])
                time.sleep(0.5)

            all_jobs.append(job)

        if len(items) < 20:
            break

    hkt = timezone(timedelta(hours=8))
    updated_at = datetime.now(hkt).strftime("%Y-%m-%d %H:%M HKT")

    json_str = json.dumps(all_jobs, ensure_ascii=False, indent=2).replace("</script>", "<\\/script>")
    js_content = (
        f"// Auto-generated by GitHub Actions\n"
        f"window.JOBS_UPDATED_AT = {json.dumps(updated_at)};\n"
        f"window.JOBS_DATA = {json_str};\n"
    )

    with open("jobs_data.js", "w", encoding="utf-8") as f:
        f.write(js_content)

    print(f"Successfully saved {len(all_jobs)} jobs at {updated_at}")


if __name__ == "__main__":
    main()
