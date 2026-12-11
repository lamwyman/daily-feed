import json
import os
import re
import time
from datetime import datetime, timezone, timedelta
from urllib.parse import urlencode
from bs4 import BeautifulSoup
from seleniumbase import SB

API_V5_URL = "https://hk.jobsdb.com/api/jobsearch/v5/search"
WEB_SEARCH_URL = "https://hk.jobsdb.com/jobs"

SEARCH_CONFIG = {
    "keywords": "it business analyst",
    "salaryrange": "40000-50000",
    "salarytype": "monthly",
    "daterange": "3",  # 最近 3 日
    "sortmode": "ListedDate",
}


def browser_fetch(sb, url, accept="application/json, text/plain, */*"):
    """喺已通過 Cloudflare 驗證嘅 Chrome 內直接發送同源 fetch() 請求"""
    js = """
    const url = arguments[0];
    const acceptHeader = arguments[1];
    const callback = arguments[arguments.length - 1];
    fetch(url, {
        headers: { 'Accept': acceptHeader },
        credentials: 'include'
    })
    .then(async res => {
        const text = await res.text();
        callback({ status: res.status, text: text });
    })
    .catch(err => {
        callback({ status: 0, error: String(err), text: '' });
    });
    """
    return sb.driver.execute_async_script(js, url, accept)


def extract_js_object(text, marker):
    """從 HTML script 標籤抽出 JS Object"""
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
                        cleaned = re.sub(r":\s*undefined\b", ": null", raw)
                        try:
                            return json.loads(cleaned)
                        except json.JSONDecodeError:
                            return None
    return None


def find_jobs_list(obj):
    """遞迴尋找 JSON 入面嘅職位陣列"""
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
    """後備方案：直接解析頁面已渲染嘅 Job Cards"""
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


def normalize_job(item):
    """統一整理職位欄位"""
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
    all_jobs = []
    seen_ids = set()

    # 啟動 Anti-Detect Chrome（在 Linux 虛擬螢幕 Xvfb 運行，避開 Headless 偵測）
    with SB(uc=True, xvfb=True, headless=False) as sb:
        first_page_url = f"{WEB_SEARCH_URL}?{urlencode(SEARCH_CONFIG)}"
        print(f"Opening {first_page_url} ...")
        sb.uc_open_with_reconnect(first_page_url, reconnect_time=6)
        sb.driver.set_script_timeout(30)

        # 若仍停留在 Cloudflare 驗證頁，嘗試點擊驗證並多等幾秒
        page_html = sb.get_page_source()
        if "Just a moment" in page_html or "challenges.cloudflare.com" in page_html:
            print("Cloudflare challenge detected, attempting CAPTCHA click...")
            try:
                sb.uc_gui_click_captcha()
            except Exception as e:
                print(f"CAPTCHA click skipped: {e}")
            sb.sleep(5)
            page_html = sb.get_page_source()

        print(f"Loaded page title: {sb.get_title()}")

        # 抓取頭 2 頁
        for page in range(1, 3):
            items = []
            api_params = {
                "siteKey": "HK-Main",
                "sourcesystem": "houston",
                "keywords": SEARCH_CONFIG["keywords"],
                "salaryrange": SEARCH_CONFIG["salaryrange"],
                "salarytype": SEARCH_CONFIG["salarytype"],
                "daterange": SEARCH_CONFIG["daterange"],
                "sortmode": SEARCH_CONFIG["sortmode"],
                "page": page,
                "pageSize": 50,
                "locale": "en-HK",
            }
            api_url = f"{API_V5_URL}?{urlencode(api_params)}"
            res = browser_fetch(sb, api_url)

            if res.get("status") == 200:
                try:
                    payload = json.loads(res.get("text", "{}"))
                    items = payload.get("data", [])
                    print(f"[Page {page}] Fetched {len(items)} jobs via in-browser v5 API")
                except json.JSONDecodeError:
                    print(f"[Page {page}] Failed to decode v5 API JSON")
            else:
                print(f"[Page {page}] In-browser v5 API status {res.get('status')}, using HTML fallback...")

            # 如果 API 無資料，用已載入嘅頁面 HTML 解析（第 1 頁）
            if not items and page == 1:
                redux_data = extract_js_object(page_html, "window.SEEK_REDUX_DATA")
                if redux_data:
                    items = find_jobs_list(redux_data)
                    print(f"[Page 1] Fetched {len(items)} jobs via SEEK_REDUX_DATA")
                if not items:
                    items = parse_html_cards(page_html)
                    print(f"[Page 1] Fetched {len(items)} jobs via HTML cards")

            if not items:
                break

            for raw_item in items:
                job = normalize_job(raw_item)
                if job["id"] and job["id"] in seen_ids:
                    continue
                if job["id"]:
                    seen_ids.add(job["id"])
                all_jobs.append(job)

            if len(items) < 20:
                break

        # 為頭 25 份職位喺瀏覽器內抓取完整 JD
        for idx, job in enumerate(all_jobs[:25]):
            if not job["id"]:
                continue
            jd_res = browser_fetch(
                sb,
                f"https://hk.jobsdb.com/job/{job['id']}",
                accept="text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            )
            if jd_res.get("status") == 200 and jd_res.get("text"):
                soup = BeautifulSoup(jd_res["text"], "html.parser")
                jd_block = soup.find(attrs={"data-automation": "jobAdDetails"})
                if jd_block:
                    job["fullDescription"] = jd_block.get_text(separator="\n", strip=True)
            time.sleep(0.4)

    if not all_jobs and os.path.exists("jobs_data.js"):
        print("Warning: 0 jobs fetched in this run. Keeping existing jobs_data.js untouched.")
        return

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
