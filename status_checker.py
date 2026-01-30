#!/usr/bin/env python3
"""
🕵️ STATUS-ONLY HYBRID CRAWLER
- Reuses hybrid logic: Playwright bootstrap -> HTTP pagination
- Goal: Extract ONLY active/inactive status for keywords
- Reads from keywords_246_full.txt
- Concurrency + Proxy Rotation
"""

import os
import json
import re
import asyncio
import time
import httpx
from pathlib import Path
from typing import Optional, Dict, Any, List
from playwright.async_api import async_playwright
import logging

# Configuration
CONCURRENCY_LIMIT = 5
TARGET_ADS_PER_KEYWORD = 100
ADS_PER_PAGE = 30
OUTPUT_FILE = "status_results.jsonl"
KEYWORDS_FILE = "keywords_246_full.txt"
PROXIES_FILE = "proxies.txt"
GRAPHQL_URL = "https://www.facebook.com/api/graphql/"
DOC_ID = "25464068859919530"

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

class StatusCrawler:
    def __init__(self, proxies: List[str]):
        self.proxies = proxies
        self.stats = {"checked": 0, "active": 0, "inactive": 0, "errors": 0, "rate_limited": 0}
        self.lock = asyncio.Lock()

    def get_proxy(self):
        if not self.proxies: return None
        import random
        return random.choice(self.proxies)

    async def bootstrap(self, keyword: str, proxy: str):
        logger.info(f"🌐 Bootstrapping for: {keyword}")
        launch_args = {"headless": True, "args": ["--disable-blink-features=AutomationControlled"]}
        if proxy:
            p_url = proxy.replace("http://", "")
            if "@" in p_url:
                auth, host = p_url.split("@")
                user, pwd = auth.split(":")
                launch_args["proxy"] = {"server": f"http://{host}", "username": user, "password": pwd}
            else:
                launch_args["proxy"] = {"server": proxy}

        async with async_playwright() as p:
            browser = await p.chromium.launch(**launch_args)
            context = await browser.new_context(user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
            page = await context.new_page()
            url = f"https://www.facebook.com/ads/library/?active_status=active&ad_type=all&country=US&q={keyword}&search_type=keyword_unordered"
            await page.goto(url, wait_until="networkidle", timeout=60000)
            
            cookies = await context.cookies()
            cookie_str = "; ".join([f"{c['name']}={c['value']}" for c in cookies])
            html = await page.content()
            
            fb_dtsg = re.search(r'"DTSGInitialData".*?"token":"([^"]+)"', html)
            lsd = re.search(r'"LSD".*?"token":"([^"]+)"', html)
            fb_dtsg = fb_dtsg.group(1) if fb_dtsg else None
            lsd = lsd.group(1) if lsd else None
            
            await browser.close()
            return {"cookies": cookie_str, "fb_dtsg": fb_dtsg, "lsd": lsd}

    async def fetch_page(self, client: httpx.AsyncClient, keyword: str, tokens: dict, cursor: str = None):
        variables = {
            "queryString": keyword, "country": "US", "activeStatus": "ALL",
            "adType": "ALL", "media_type": "ALL", "first": ADS_PER_PAGE, "cursor": cursor
        }
        data = {
            "fb_dtsg": tokens["fb_dtsg"], "lsd": tokens["lsd"],
            "fb_api_req_friendly_name": "AdLibrarySearchPaginationQuery",
            "doc_id": DOC_ID, "variables": json.dumps(variables)
        }
        
        resp = await client.post(GRAPHQL_URL, data=data)
        if resp.status_code != 200:
            return {"error": resp.status_code}
            
        res_json = resp.json()
        search_results = res_json.get("data", {}).get("ad_library_main", {}).get("search_results_connection", {})
        edges = search_results.get("edges", [])
        page_info = search_results.get("page_info", {})
        
        ads = []
        for edge in edges:
            for ad in edge.get("node", {}).get("collated_results", []):
                ads.append({
                    "ad_archive_id": ad.get("ad_archive_id"),
                    "status": "ACTIVE" if ad.get("is_active") else "INACTIVE"
                })
        return {"ads": ads, "cursor": page_info.get("end_cursor") if page_info.get("has_next_page") else None}

    async def worker(self, keyword: str):
        proxy = self.get_proxy()
        try:
            tokens = await self.bootstrap(keyword, proxy)
            if not tokens["fb_dtsg"]:
                logger.error(f"❌ Failed tokens for {keyword}")
                self.stats["errors"] += 1
                return

            async with httpx.AsyncClient(proxy=proxy, headers={"Cookie": tokens["cookies"], "User-Agent": "Mozilla/5.0"}) as client:
                cursor = None
                count = 0
                while count < TARGET_ADS_PER_KEYWORD:
                    result = await self.fetch_page(client, keyword, tokens, cursor)
                    if "error" in result:
                        if result["error"] == 429: self.stats["rate_limited"] += 1
                        else: self.stats["errors"] += 1
                        break
                    
                    ads = result.get("ads", [])
                    if not ads: break
                    
                    for ad in ads:
                        record = {
                            "keyword": keyword,
                            "ad_archive_id": ad["ad_archive_id"],
                            "status": ad["status"],
                            "timestamp": time.time()
                        }
                        with open(OUTPUT_FILE, "a") as f:
                            f.write(json.dumps(record) + "\n")
                        
                        async with self.lock:
                            self.stats["checked"] += 1
                            if ad["status"] == "ACTIVE": self.stats["active"] += 1
                            else: self.stats["inactive"] += 1
                    
                    count += len(ads)
                    cursor = result.get("cursor")
                    if not cursor: break
                    await asyncio.sleep(1) # Politeness

        except Exception as e:
            logger.error(f"Worker error for {keyword}: {e}")
            self.stats["errors"] += 1

    async def run(self):
        if not os.path.exists(KEYWORDS_FILE):
            logger.error(f"{KEYWORDS_FILE} not found!")
            return

        with open(KEYWORDS_FILE, "r") as f:
            keywords = [line.strip() for line in f if line.strip()]

        logger.info(f"🚀 Starting status check for {len(keywords)} keywords...")
        
        sem = asyncio.Semaphore(CONCURRENCY_LIMIT)
        async def bounded_worker(kw):
            async with sem:
                await self.worker(kw)

        await asyncio.gather(*(bounded_worker(kw) for kw in keywords))
        
        print("\n" + "="*30)
        print("🏁 RUN SUMMARY")
        print(f"Total Ads Checked:  {self.stats['checked']}")
        print(f"Active Ads:         {self.stats['active']}")
        print(f"Inactive Ads:       {self.stats['inactive']}")
        print(f"Rate Limits (429):  {self.stats['rate_limited']}")
        print(f"Other Errors:       {self.stats['errors']}")
        print("="*30)

if __name__ == "__main__":
    proxies = []
    if os.path.exists(PROXIES_FILE):
        with open(PROXIES_FILE, "r") as f:
            proxies = [l.strip() for l in f if l.strip()]
    
    crawler = StatusCrawler(proxies)
    asyncio.run(crawler.run())
