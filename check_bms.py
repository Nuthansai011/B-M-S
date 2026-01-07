import asyncio
import json
import os
import re
from datetime import datetime, timezone
from typing import Dict, List, Any, Tuple

import requests
from playwright.async_api import async_playwright

# -----------------------------
# CONFIG
# -----------------------------
MOVIE_SLUG = "the-raja-saab"
EVENT_CODE = "ET00383697"
SHOW_DATE = "20260109"           # YYYYMMDD
LANGUAGE = "telugu"              # strict-ish filtering

# AP + Telangana city slugs (edit as needed)
CITY_SLUGS = [
    # Andhra Pradesh
    "vishakapatnam",
    "vizag-visakhapatnam",
    "vijayawada",
    "tirupati",
    "kurnool",
    "guntur",
    "nellore",
    "kakinada",
    # Telangana
    "hyderabad",
    "warangal",
    "karimnagar",
    "nizamabad",
]

STATE_PATH = "state.json"

# Env secrets (GitHub Actions Secrets)
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()  # e.g. @YourChannelName

TIME_RE = re.compile(r"\b(\d{1,2}:\d{2}\s*(AM|PM))\b", re.IGNORECASE)


def city_url(city: str) -> str:
    return f"https://in.bookmyshow.com/movies/{city}/{MOVIE_SLUG}/buytickets/{EVENT_CODE}/{SHOW_DATE}"


def load_state() -> Dict[str, Any]:
    if not os.path.exists(STATE_PATH):
        return {"seen_theatres": {}, "last_run_utc": None}
    with open(STATE_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def save_state(state: Dict[str, Any]) -> None:
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def telegram_send(text: str) -> None:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        raise RuntimeError("Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID.")

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": text,
        "disable_web_page_preview": True,
        # Keep it simple: no Markdown parsing needed
    }
    r = requests.post(url, data=payload, timeout=30)
    if not r.ok:
        raise RuntimeError(f"Telegram send failed: {r.status_code} {r.text}")


async def fetch_city(page, city: str) -> List[Dict[str, Any]]:
    """
    Returns list of:
      { "city": city, "theatre": "...", "times": ["09:45 AM", ...], "url": booking_url, "telugu_ok": bool }
    """
    url = city_url(city)
    await page.goto(url, wait_until="domcontentloaded", timeout=60_000)

    # Try clicking Telugu filter if it exists (best effort)
    clicked_telugu = False
    try:
        loc = page.get_by_text("Telugu", exact=True).first
        if await loc.count() > 0:
            await loc.click(timeout=2000)
            clicked_telugu = True
            await page.wait_for_timeout(800)
    except Exception:
        pass

    # If no showtimes on page, return empty
    try:
        await page.wait_for_function(
            r"""() => /\b\d{1,2}:\d{2}\s*(AM|PM)\b/i.test(document.body?.innerText || "")""",
            timeout=20_000,
        )
    except Exception:
        return []

    data = await page.evaluate(
        r"""
        () => {
          const timeRe = /\b\d{1,2}:\d{2}\s*(AM|PM)\b/i;
          const norm = (s) => (s || "").replace(/\s+/g, " ").trim();

          const candidates = Array.from(document.querySelectorAll("a, button, span, div"))
            .filter(el => timeRe.test(norm(el.textContent)));

          const groupKey = (el) => el.closest("li") || el.closest("section") || el.closest("div");

          const groups = new Map();
          for (const el of candidates) {
            const c = groupKey(el);
            if (!c) continue;
            if (!groups.has(c)) groups.set(c, []);
            groups.get(c).push(el);
          }

          const IGNORE = new Set([
            "available","fast filling","cancellation available",
            "lan","subtitles",
            "dolby atmos","dolby","atmos",
            "2d","3d","imax","4dx","screenx","mx4d"
          ]);

          const results = [];

          for (const [container, els] of groups.entries()) {
            const times = Array.from(new Set(
              els.map(e => norm(e.textContent)).filter(t => timeRe.test(t))
            ));
            if (!times.length) continue;

            const containerText = norm(container.innerText).toLowerCase();

            // Try to identify theatre name:
            const texts = Array.from(container.querySelectorAll("a, button, h1, h2, h3, h4, h5, div, span"))
              .map(e => norm(e.textContent))
              .filter(t => t && !timeRe.test(t) && t.length >= 4);

            let theatre = null;
            for (const t of texts) {
              const tl = t.toLowerCase();
              if (IGNORE.has(tl)) continue;
              if (tl.includes("the raja saab")) continue;
              theatre = t;
              break;
            }
            if (!theatre) continue;

            const meta = els.map(e => {
              const a = norm(e.getAttribute("aria-label"));
              const t = norm(e.getAttribute("title"));
              return (a + " " + t).toLowerCase();
            }).join(" ");

            results.push({ theatre, times, containerText, meta });
          }

          return results;
        }
        """
    )

    out = []
    for item in (data or []):
        theatre = (item.get("theatre") or "").strip()
        times = sorted(set(item.get("times") or []))
        container_text = (item.get("containerText") or "").lower()
        meta = (item.get("meta") or "").lower()

        if not theatre or not times:
            continue

        # Telugu-only:
        # If Telugu filter click worked, accept results (page should be filtered).
        # Otherwise, require visible telugu signal.
        if not clicked_telugu:
            if (LANGUAGE not in container_text) and (LANGUAGE not in meta):
                continue

        out.append({"city": city, "theatre": theatre, "times": times, "url": url})

    # Merge duplicate theatres (if any)
    merged: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for x in out:
        key = (x["city"], x["theatre"])
        if key not in merged:
            merged[key] = x
        else:
            merged[key]["times"] = sorted(set(merged[key]["times"] + x["times"]))

    return list(merged.values())


async def main():
    state = load_state()
    seen: Dict[str, Dict[str, Any]] = state.get("seen_theatres", {})
    now_utc = datetime.now(timezone.utc).isoformat()

    new_alerts: List[Dict[str, Any]] = []

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
        ctx = await browser.new_context(
            locale="en-IN",
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36"
            ),
        )
        page = await ctx.new_page()

        for city in CITY_SLUGS:
            try:
                shows = await fetch_city(page, city)
            except Exception:
                # City may be invalid or temporarily blocked
                continue

            if city not in seen:
                seen[city] = {}

            for s in shows:
                theatre = s["theatre"]
                if theatre not in seen[city]:
                    # NEW THEATRE
                    seen[city][theatre] = {
                        "first_seen_utc": now_utc,
                        "times": s["times"],
                        "url": s["url"],
                    }
                    new_alerts.append(s)

        await ctx.close()
        await browser.close()

    # Send alerts (one message per new theatre)
    if new_alerts:
        for s in new_alerts:
            msg = (
                f"🎬 The Raja Saab (Telugu) — NEW THEATRE ADDED\n"
                f"📍 City: {s['city']}\n"
                f"🏢 Theatre: {s['theatre']}\n"
                f"🕒 Showtimes: {', '.join(s['times'])}\n"
                f"🗓 Date: {SHOW_DATE}\n"
                f"🔗 {s['url']}"
            )
            telegram_send(msg)

    state["seen_theatres"] = seen
    state["last_run_utc"] = now_utc
    save_state(state)


if __name__ == "__main__":
    asyncio.run(main())
