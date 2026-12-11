import json
import os
import re
import time
from datetime import datetime, timezone, timedelta
from bs4 import BeautifulSoup
from seleniumbase import SB

BASE_SEARCH_URL = "https://hk.jobsdb.com/it-business-analyst-jobs"
SEARCH_QUERY = "daterange=3&salaryrange=40000-&salarytype=monthly&sortmode=ListedDate"


def browser_fetch(sb, url, accept="text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"):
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


def extract_dom_jobs(sb):
    """直接從已渲染嘅瀏覽器 DOM 抽取所有職位卡片"""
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
        seen.add(jobId);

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

    if not teaser and not bullets and item.get("rawText"):
        lines = [ln.strip() for ln in item["rawText"].splitlines() if ln.strip()]
        teaser = " | ".join(lines[:4])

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


def wait_for_jobs_render(sb):
    """處理 Cloudflare 驗證並等待職位卡片真正載入"""
    for attempt in range(3):
        html = sb.get_page_source()
        if "Just a moment" in html or "challenges.cloudflare.com" in html:
            print(f"Cloudflare challenge active (attempt {attempt + 1}), clicking...")
            try:
                sb.uc_gui_click_captcha()
            except Exception:
                pass
            sb.sleep(4)
        else:
            break

    try:
        sb.wait_for_element('a[href*="/job/"]', timeout=15)
        sb.sleep(1.5)
    except Exception:
        print("Timeout waiting for job links on page.")


def main():
    all_jobs = []
    seen_ids = set()

    with SB(uc=True, xvfb=True, headless=False) as sb:
        sb.driver.set_script_timeout(30)

        for page in range(1, 3):
            page_url = f"{BASE_SEARCH_URL}?{SEARCH_QUERY}" if page == 1 else f"{BASE_SEARCH_URL}?{SEARCH_QUERY}&page={page}"
            print(f"[Page {page}] Opening {page_url} ...")

            if page == 1:
                sb.uc_open_with_reconnect(page_url, reconnect_time=6)
            else:
                sb.open(page_url)

            wait_for_jobs_render(sb)
            print(f"[Page {page}] Title: {sb.get_title()}")

            # 1. 先從已渲染嘅頁面 DOM 抽取職位卡片
            dom_items = extract_dom_jobs(sb)
            print(f"[Page {page}] DOM extracted {len(dom_items)} jobs")

            # 2. 同時嘗試從 Redux JSON 補充更詳細嘅欄位（例如精確時間戳）
            redux_map = {}
            redux_data = extract_js_object(sb.get_page_source(), "window.SEEK_REDUX_DATA")
            if redux_data:
                for r_item in find_jobs_list(redux_data):
                    rid = str(r_item.get("id") or "")
                    if rid:
                        redux_map[rid] = r_item

            items = dom_items if dom_items else list(redux_map.values())
            if not items:
                break

            for raw_item in items:
                jid = str(raw_item.get("id") or "")
                if jid and jid in redux_map:
                    # 合併 Redux 嘅精確欄位同 DOM 顯示文字
                    merged = dict(redux_map[jid])
                    for k, v in raw_item.items():
                        if v and not merged.get(k):
                            merged[k] = v
                    raw_item = merged

                job = normalize_job(raw_item)
                if job["id"] and job["id"] in seen_ids:
                    continue
                if job["id"]:
                    seen_ids.add(job["id"])
                all_jobs.append(job)

            if len(items) < 15:
                break

        # 為頭 25 份職位抓取完整 JD
        for job in all_jobs[:25]:
            if not job["id"]:
                continue
            jd_res = browser_fetch(sb, f"https://hk.jobsdb.com/job/{job['id']}")
            if jd_res.get("status") == 200 and jd_res.get("text"):
                soup = BeautifulSoup(jd_res["text"], "html.parser")
                jd_block = (
                    soup.find(attrs={"data-automation": "jobAdDetails"})
                    or soup.find(attrs={"data-automation": "jobDescription"})
                )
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
