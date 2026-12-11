import json
import os
import re
import time
from datetime import datetime, timezone, timedelta
import requests
from bs4 import BeautifulSoup
from seleniumbase import SB

CHALICE_API_URL = "https://chalice-search-api.cloud.seek.com.au/search"
BASE_SEARCH_URL = "https://hk.jobsdb.com/it-business-analyst-jobs"
SEARCH_QUERY = "daterange=3&salaryrange=40000-&salarytype=monthly&sortmode=ListedDate"


def fetch_via_chalice_api():
    """直接請求 SEEK 底層 AWS 搜尋接口，嘗試繞過 hk.jobsdb.com 嘅 Cloudflare 前端"""
    all_items = []
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept": "application/json, text/plain, */*",
        "Origin": "https://hk.jobsdb.com",
        "Referer": "https://hk.jobsdb.com/",
    }

    for page in range(1, 3):
        params = {
            "siteKey": "HK-Main",
            "sourcesystem": "houston",
            "keywords": "it business analyst",
            "salaryrange": "40000-",
            "salarytype": "monthly",
            "daterange": "3",
            "sortmode": "ListedDate",
            "page": page,
            "pageSize": 50,
            "locale": "en-HK",
        }
        try:
            resp = requests.get(CHALICE_API_URL, params=params, headers=headers, timeout=20)
            print(f"[Chalice API Page {page}] HTTP {resp.status_code}")
            if resp.status_code != 200:
                break
            data = resp.json().get("data", [])
            if not data:
                break
            all_items.extend(data)
            if len(data) < 50:
                break
        except Exception as e:
            print(f"[Chalice API Page {page}] Error: {e}")
            break

    return all_items


def extract_dom_jobs(sb):
    """從已渲染嘅瀏覽器 DOM 抽取職位卡片"""
    js = """
    const results = [];
    const seen = new Set();
    const articles = Array.from(document.querySelectorAll('article'));

    for (const art of articles) {
        const titleLink = art.querySelector('[data-automation="jobTitle"], a[href*="/job/"]');
        if (!titleLink) continue;

        const href = titleLink.getAttribute('href') || '';
        const idMatch = href.match(/\\/job\\/(\\d+)/);
        const jobId = art.getAttribute('data-job-id') || (idMatch ? idMatch[1] : '');
        if (!jobId || seen.has(jobId)) continue;
        seen.add(id);

        const getText = (sel) => {
            const el = art.querySelector(sel);
            return el ? el.innerText.trim() : '';
        };

        const bullets = Array.from(art.querySelectorAll('ul li'))
            .map(li => li.innerText.trim())
            .filter(Boolean);

        results.push({
            id: jobId,
            title: titleLink.innerText.trim(),
            companyName: getText('[data-automation="jobCompany"]') || 'Confidential',
            salary: getText('[data-automation="jobSalary"]'),
            location: getText('[data-automation="jobLocation"]') || 'Hong Kong',
            workType: getText('[data-automation="jobWorkType"]') || 'Full time',
            listingDateDisplay: getText('[data-automation="jobListingDate"]') || 'Recent',
            teaser: getText('[data-automation="jobShortDescription"]'),
            bulletPoints: bullets,
            rawText: art.innerText.trim()
        });
    }
    return results;
    """
    return sb.driver.execute_script(js) or []


def fetch_via_browser():
    """後備方案：使用 SeleniumBase Turnstile solver 抓網頁"""
    items = []
    with SB(uc=True, xvfb=True, headless=False) as sb:
        page_url = f"{BASE_SEARCH_URL}?{SEARCH_QUERY}"
        print(f"[Browser] Opening {page_url} ...")
        sb.uc_open_with_reconnect(page_url, reconnect_time=6)

        for attempt in range(3):
            html = sb.get_page_source()
            if "Just a moment" in html or "challenges.cloudflare.com" in html:
                print(f"[Browser] Cloudflare active (attempt {attempt + 1}), solving...")
                try:
                    sb.uc_gui_handle_captcha()
                except Exception:
                    try:
                        sb.uc_gui_click_captcha()
                    except Exception:
                        pass
                sb.sleep(5)
            else:
                break

        print(f"[Browser] Final title: {sb.get_title()}")
        try:
            sb.wait_for_element('a[href*="/job/"]', timeout=12)
            sb.sleep(1.5)
            items = extract_dom_jobs(sb)
        except Exception:
            print("[Browser] Blocked by Cloudflare Turnstile on Azure IP.")

    return items


def normalize_job(item):
    """統一整理職位欄位"""
    job_id = str(item.get("id") or "")
    title = item.get("title") or "Untitled Role"

    advertiser = item.get("advertiser") if isinstance(item.get("advertiser"), dict) else {}
    company = item.get("companyName") or advertiser.get("description") or "Confidential"
    salary = item.get("salary") or item.get("salaryLabel") or "Salary undisclosed (40k+ filter)"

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

    # 組合重點摘要作為閱讀視窗內容
    desc_lines = []
    if teaser:
        desc_lines.append(teaser)
    if bullets:
        desc_lines.append("\nKey Highlights:")
        desc_lines.extend(f"• {b}" for b in bullets)
    if not desc_lines and item.get("rawText"):
        desc_lines.append(item["rawText"])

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
        "fullDescription": "\n".join(desc_lines),
        "url": f"https://hk.jobsdb.com/job/{job_id}" if job_id else "",
    }


def main():
    raw_items = fetch_via_chalice_api()
    if not raw_items:
        raw_items = fetch_via_browser()

    all_jobs = []
    seen_ids = set()
    for raw in raw_items:
        job = normalize_job(raw)
        if job["id"] and job["id"] in seen_ids:
            continue
        if job["id"]:
            seen_ids.add(job["id"])
        all_jobs.append(job)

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
