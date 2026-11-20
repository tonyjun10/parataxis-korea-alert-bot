"""
brief.py — Headless screenshot using system Chromium.

Uses the system Chromium installed via apt (/usr/bin/chromium) instead of
Playwright's downloaded browser. This bypasses all the PLAYWRIGHT_BROWSERS_PATH
env var issues — the binary is always at a fixed, known path.
"""

import asyncio
import logging
import os
import shutil

from playwright.async_api import async_playwright, TimeoutError as PWTimeout

log = logging.getLogger(__name__)

DASHBOARD_BTC_EN     = "https://btc-tracker.up.railway.app/global-tracker"
DASHBOARD_BTC_KO     = "https://btc-tracker.up.railway.app/korea-tracker"
DASHBOARD_ETH_EN     = "https://btc-tracker.up.railway.app/eth-tracker"
DASHBOARD_ETH_KO     = "https://btc-tracker.up.railway.app/eth-tracker-ko"
SCREENSHOT_TIMEOUT_S = 60      # per attempt
PAGE_TIMEOUT_MS      = 30_000
DATA_TIMEOUT_MS      = 25_000
SETTLE_MS            = 1_000
VIEWPORT_W           = 1_400
VIEWPORT_H           = 900

# Retry behaviour — Chromium launch can fail transiently under memory pressure.
MAX_ATTEMPTS   = 3
RETRY_DELAY_S  = 8

# System Chromium path (installed via apt in Dockerfile)
CHROMIUM_PATH = "/usr/bin/chromium"

# Memory-conservative flags. Chromium forks several child processes on launch;
# on a small container that fork is what fails. These trim the footprint.
CHROMIUM_ARGS = [
    "--no-sandbox",
    "--disable-setuid-sandbox",
    "--disable-dev-shm-usage",
    "--disable-gpu",
    "--disable-software-rasterizer",
    "--disable-extensions",
    "--disable-background-networking",
    "--disable-background-timer-throttling",
    "--disable-renderer-backgrounding",
    "--disable-features=TranslateUI,BlinkGenPropertyTrees",
    "--no-first-run",
    "--no-zygote",
    "--js-flags=--max-old-space-size=256",
]


class BriefError(Exception):
    pass


def _url_for_lang_btc(lang: str) -> str:
    return DASHBOARD_BTC_KO if lang == "ko" else DASHBOARD_BTC_EN

def _url_for_lang_eth(lang: str) -> str:
    return DASHBOARD_ETH_KO if lang == "ko" else DASHBOARD_ETH_EN


async def take_screenshot(lang: str, coin: str = "btc") -> bytes:
    url          = _url_for_lang_eth(lang) if coin == "eth" else _url_for_lang_btc(lang)
    loading_text = "연결 중..." if lang == "ko" else "Connecting..."
    log.info("[brief] screenshotting %s", url)

    # Verify the binary exists before trying to launch
    if not shutil.which("chromium") and not os.path.exists(CHROMIUM_PATH):
        raise BriefError(f"Chromium not found at {CHROMIUM_PATH}")

    try:
        async with async_playwright() as pw:
            log.info("[brief] playwright driver up — launching chromium")
            browser = await pw.chromium.launch(
                executable_path=CHROMIUM_PATH,
                headless=True,
                args=CHROMIUM_ARGS,
            )
            log.info("[brief] chromium launched (connected=%s)", browser.is_connected())
            try:
                page = await browser.new_page(
                    viewport={"width": VIEWPORT_W, "height": VIEWPORT_H},
                )
                log.info("[brief] page created — navigating")
                await page.goto(url, wait_until="domcontentloaded", timeout=PAGE_TIMEOUT_MS)
                log.info("[brief] DOM loaded — waiting for data")

                # Wait until #update-time changes from loading placeholder to real timestamp
                await page.wait_for_function(
                    f"document.getElementById('update-time') && "
                    f"document.getElementById('update-time').textContent !== '{loading_text}' && "
                    f"document.getElementById('update-time').textContent !== ''",
                    timeout=DATA_TIMEOUT_MS,
                )
                log.info("[brief] data rendered — capturing")

                await asyncio.sleep(SETTLE_MS / 1_000)
                png_bytes = await page.screenshot(full_page=True)
                log.info("[brief] screenshot taken — %d bytes", len(png_bytes))
                return png_bytes
            finally:
                try:
                    await browser.close()
                except Exception as close_exc:
                    log.warning("[brief] browser close failed: %s", close_exc)

    except PWTimeout as exc:
        raise BriefError(f"Timed out waiting for dashboard data ({url})") from exc
    except Exception as exc:
        raise BriefError(f"Screenshot failed for {url}: {exc}") from exc


async def take_screenshot_with_timeout(lang: str, coin: str = "btc") -> bytes:
    """
    Run take_screenshot with a per-attempt timeout, retrying on failure.

    Chromium launch failures on a memory-constrained container are usually
    transient — the first attempt dies, a later one succeeds once the previous
    process has been reaped. Retrying costs nothing when things are healthy.
    """
    last_err: Exception | None = None

    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            return await asyncio.wait_for(
                take_screenshot(lang, coin),
                timeout=SCREENSHOT_TIMEOUT_S,
            )
        except asyncio.TimeoutError as exc:
            last_err = BriefError(f"Screenshot timed out after {SCREENSHOT_TIMEOUT_S}s")
            log.warning("[brief] attempt %d/%d timed out", attempt, MAX_ATTEMPTS)
        except BriefError as exc:
            last_err = exc
            log.warning("[brief] attempt %d/%d failed: %s", attempt, MAX_ATTEMPTS, exc)

        if attempt < MAX_ATTEMPTS:
            log.info("[brief] retrying in %ds…", RETRY_DELAY_S)
            await asyncio.sleep(RETRY_DELAY_S)

    raise last_err or BriefError("Screenshot failed for unknown reasons")
