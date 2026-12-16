"""ICAI ICITSS Orientation Course seat watcher  (GitHub Actions + ntfy phone alerts)

Watches every line of watchlist.txt: "Region | Centre | Course | Alert topics | Target date".
Each line alerts its own ntfy topic(s), so friends only install the ntfy app and subscribe -
no GitHub account needed. "me" in the topics column means the owner's private NTFY_TOPIC secret.
Without a watchlist it falls back to REGION / POUS / COURSE / TARGET_FROM environment variables.

It re-checks every CHECK_INTERVAL_SEC (default 60 s) for RUN_MINUTES (default: one check) and
sends a phone notification for EVERY change:
    new batch | seats changed | dates / time / open-for changed | batch removed (full or closed)
Lines with a target date mark batches starting on/after it as TARGET (URGENT).

Environment variables
    NTFY_TOPIC          (required) private topic you subscribed to in the ntfy app
    WATCHLIST_URL       raw URL of watchlist.txt, re-read every check (edits apply within minutes)
    RUN_MINUTES         keep checking for this many minutes (0 = a single check)
    CHECK_INTERVAL_SEC  seconds between checks (default 60)
    EVENT_NAME          github.event_name ("workflow_dispatch" = run started by you -> status message)
    CHAINED             "true" when the run was started automatically by the previous session (no status message)
    SEND_TEST           "true" = only send a test phone notification
    ICAI_URL, NTFY_SERVER, BROWSER_EXECUTABLE, BROWSER_ARGS   (testing overrides, normally unset)
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import requests
from playwright.sync_api import Error as PWError
from playwright.sync_api import TimeoutError as PWTimeout
from playwright.sync_api import sync_playwright

# --------------------------------------------------------------------------- settings
URL = os.environ.get("ICAI_URL", "https://www.icaionlineregistration.org/launchbatchdetail.aspx")
LOGIN_URL = "https://www.icaionlineregistration.org/Admin_Module/Login.aspx"
def _clean(name: str, default: str) -> str:
    return (os.environ.get(name, "") or "").strip() or default


# Used only when there is no watchlist.txt (see below). Normally everything comes from watchlist.txt.
DEFAULT_REGION = _clean("REGION", "Southern")
DEFAULT_POUS = _clean("POUS", "CHENNAI,Chengalpattu")
DEFAULT_COURSE = _clean("COURSE", "ICITSS - Orientation Course")
DEFAULT_TARGET = _clean("TARGET_FROM", "12/01/2027")
KNOWN_COURSES = ("Advanced (ICITSS) MCS Course", "Advanced (ICITSS) MCS Course - Weekend",
                 "AICITSS - Advanced Information Technology", "ICITSS - Information Technology",
                 "ICITSS - Orientation Course")
WATCHLIST_URL = os.environ.get("WATCHLIST_URL", "").strip()
WATCHLIST_FILE = Path("watchlist.txt")
LOW_SEATS = 15                            # flag "filling fast" at or below this

RUN_MINUTES = float(os.environ.get("RUN_MINUTES", "0") or 0)
CHECK_INTERVAL_SEC = float(os.environ.get("CHECK_INTERVAL_SEC", "60") or 60)
HEARTBEAT_HOUR_IST = 9                    # daily "still alive" message, sent once a day after this hour (IST)
FAILURE_ALERT_GAP_SEC = 3 * 3600          # do not spam if ICAI is down
REMOVAL_CONFIRMATIONS = 2                 # a batch must be missing this many checks in a row
MAX_PARALLEL = max(1, int(os.environ.get("MAX_PARALLEL", "3") or 3))   # browsers working at the same time
WAIT_SCALE = float(os.environ.get("WAIT_SCALE", "1") or 1)   # testing only: shortens page waits
WATCHDOG_SEC = 300                        # kill the run if one check hangs this long

STATE_FILE = Path("icai_state.json")
DEBUG_DIR = Path("debug")
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
NTFY_SERVER = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
EVENT_NAME = os.environ.get("EVENT_NAME", "")
CHAINED_RUN = os.environ.get("CHAINED", "").lower() == "true"   # started automatically by the previous session
BROWSER_EXECUTABLE = os.environ.get("BROWSER_EXECUTABLE", "") or None
BROWSER_ARGS = os.environ.get("BROWSER_ARGS", "").split()
IST = ZoneInfo("Asia/Kolkata")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
TRACKED_FIELDS = (("seats", "Seats"), ("from_date", "From date"), ("to_date", "To date"),
                  ("batch_time", "Batch time"), ("open_for", "Open for"))


class WatcherError(RuntimeError):
    """A problem reading the ICAI page (reported to the phone, retried next cycle)."""


def now_ist() -> dt.datetime:
    return dt.datetime.now(IST)


def log(msg: str) -> None:
    print(f"[{now_ist():%Y-%m-%d %H:%M:%S} IST] {msg}", flush=True)


# --------------------------------------------------------------------------- watchdog
class Watchdog:
    """Ends the process if a single check hangs (the next scheduled run takes over)."""

    def __init__(self, limit: float) -> None:
        self.limit = limit
        self.last = time.time()
        threading.Thread(target=self._run, daemon=True).start()

    def kick(self) -> None:
        self.last = time.time()

    def _run(self) -> None:
        while True:
            time.sleep(5)
            if time.time() - self.last > self.limit:
                print("WATCHDOG: a check hung; ending this run so the next one can start.", flush=True)
                os._exit(1)


# --------------------------------------------------------------------------- notifications
def ascii_header(text: str) -> str:
    """HTTP headers must be latin-1: an en dash or emoji in a title would crash requests."""
    for bad, good in (("\u2013", "-"), ("\u2014", "-"), ("\u2018", "'"), ("\u2019", "'")):
        text = text.replace(bad, good)
    return text.encode("ascii", "replace").decode("ascii").replace("\n", " ")


def send_ntfy(topic: str, title: str, message: str, priority: str = "high", tags: str = "bell",
              click: str = LOGIN_URL) -> None:
    last: Exception | None = None
    for attempt in (1, 2, 3):
        try:
            r = requests.post(
                f"{NTFY_SERVER}/{topic}",
                data=message.encode("utf-8"),
                headers={"Title": ascii_header(title), "Priority": priority,
                         "Tags": ascii_header(tags), "Click": click},
                timeout=20,
            )
            r.raise_for_status()
            return
        except requests.RequestException as exc:
            last = exc
            time.sleep(2 * attempt)
    raise WatcherError(f"ntfy send failed after 3 tries: {last}")


def notify(title: str, message: str, topics: Any = ("me",), **kw: Any) -> bool:
    """Send to each topic ("me" = owner's private topic). Never lets a send problem stop the watcher."""
    ok = False
    for t in topics:
        real = NTFY_TOPIC if t == "me" else t
        who = "me" if t == "me" else "shared-topic"          # never print topic names in public logs
        if not real:
            log(f"NOTIFY skipped ({who}): no topic configured")
            continue
        log(f"NOTIFY [{kw.get('priority', 'high')}] -> {who}: {ascii_header(title)}")
        try:
            send_ntfy(real, title, message, **kw)
            ok = True
        except Exception as exc:
            log(f"NOTIFY FAILED ({who}): {exc}")
    return ok


# --------------------------------------------------------------------------- helpers
def parse_date(v: str) -> dt.date | None:
    try:
        return dt.datetime.strptime(v.strip(), "%d/%m/%Y").date()
    except (TypeError, ValueError, AttributeError):
        return None


def parse_user_date(text: str) -> dt.date | None:
    for fmt in ("%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y"):
        try:
            return dt.datetime.strptime(text.strip(), fmt).date()
        except ValueError:
            pass
    return None


def is_target(row: dict[str, str], target: dt.date | None) -> bool:
    """No target date on the line = every batch counts as a target."""
    if target is None:
        return True
    d = parse_date(row.get("from_date", ""))
    return bool(d and d >= target)


def _to24(h: int, m: int, ap: str) -> float:
    return (h % 12) + (12 if ap.upper() == "PM" else 0) + m / 60


def session_of(batch_time: str) -> str:
    """MORNING / AFTERNOON / EVENING from ICAI text such as '7-0-AM to 1-0-PM'.

    ICAI sometimes shows '7-0-PM to 1-30-PM' (ends before it starts). That is impossible,
    so it is reported as a probable morning batch; the raw text is always shown as well.
    """
    t = " ".join((batch_time or "").split())
    m = re.findall(r"(\d{1,2})\s*[-:]\s*(\d{1,2})\s*[-:]?\s*(AM|PM)", t, re.I)
    if not m:
        return "TIME UNCLEAR"
    (h1, m1, a1) = m[0]
    (h2, m2, a2) = m[1] if len(m) > 1 else m[0]
    start, end = _to24(int(h1), int(m1), a1), _to24(int(h2), int(m2), a2)
    if len(m) > 1 and end <= start:
        if _to24(int(h1), int(m1), "AM") < end:
            return "MORNING (probable - ICAI time text looks mistyped)"
        return "TIME UNCLEAR"
    if start < 12:
        return "MORNING"
    if start < 17:
        return "AFTERNOON"
    return "EVENING"


def short_session(s: str) -> str:
    return s.split(" ")[0] if s else ""


# --------------------------------------------------------------------------- state
def load_state() -> dict[str, Any]:
    fresh: dict[str, Any] = {"v": 4, "lines": {}, "daily": {}, "last_failure_alert": 0, "failing": False,
                             "combo_fail": {}, "wl_errors_sig": "", "no_table": {}}
    try:
        d = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if isinstance(d, dict) and d.get("v") == 4 and isinstance(d.get("lines"), dict):
            for k, v in fresh.items():
                d.setdefault(k, v)
            return d
        log("State file has an older/unknown format; starting a fresh baseline.")
    except FileNotFoundError:
        pass
    except Exception as exc:
        log(f"State file unreadable ({exc}); starting a fresh baseline.")
    return fresh


def save_state(state: dict[str, Any]) -> None:
    STATE_FILE.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")


# --------------------------------------------------------------------------- scraping
FIND_JS = """(label) => {
  const want = label.trim().toLowerCase();
  const sels = [...document.querySelectorAll('select')];
  for (let i = 0; i < sels.length; i++) {
    const opts = [...sels[i].options];
    const k = opts.findIndex(o => o.text.trim().toLowerCase() === want);
    if (k >= 0) return {index: i, k: k, selected: sels[i].selectedIndex === k};
  }
  return null;
}"""

DROPDOWNS_JS = """() => [...document.querySelectorAll('select')].map(s =>
  [...s.options].slice(0, 12).map(o => o.text.trim()))"""

ROWS_JS = """() => [...document.querySelectorAll('tr')]
  .map(tr => [...tr.children].filter(c => c.tagName === 'TD')
                .map(td => td.innerText.replace(/\\s+/g, ' ').trim()))
  .filter(c => c.length >= 8)"""


def dump_debug(page, tag: str) -> None:
    try:
        DEBUG_DIR.mkdir(exist_ok=True)
        safe = re.sub(r"[^A-Za-z0-9_-]", "_", tag)
        (DEBUG_DIR / f"{safe}.html").write_text(page.content(), encoding="utf-8")
        page.screenshot(path=str(DEBUG_DIR / f"{safe}.png"), full_page=True)
    except Exception as exc:
        log(f"(could not save debug files: {exc})")


def settle(page) -> None:
    """Give an ASP.NET postback time to begin, then wait for the page to finish loading."""
    time.sleep(0.6)
    for state in ("load", "networkidle"):
        try:
            page.wait_for_load_state(state, timeout=12000)
        except PWTimeout:
            pass
        except PWError:
            pass


def open_page(page) -> None:
    last: Exception | None = None
    for attempt in (1, 2, 3):
        try:
            resp = page.goto(URL, wait_until="domcontentloaded", timeout=45000)
            status = resp.status if resp else 0
            log(f"Opened ICAI page (attempt {attempt}): HTTP {status}, title={page.title()!r}")
            if status >= 400:
                raise WatcherError(f"ICAI site answered HTTP {status} (it may be blocking GitHub's servers).")
            if page.locator("select").count() < 3:
                body = " ".join(page.locator("body").inner_text().split())[:300]
                raise WatcherError(f"ICAI page loaded without its dropdown filters. Page says: {body!r}")
            return
        except (WatcherError, PWError) as exc:
            last = exc
            log(f"Attempt {attempt} to open the page failed: {exc}")
            time.sleep(3 * attempt)
    raise WatcherError(f"Could not open the ICAI page after 3 tries: {last}")


def find_option(page, label: str, timeout: float = 20) -> dict[str, Any]:
    """Wait until some dropdown offers `label` (dependent dropdowns fill after a postback)."""
    end = time.time() + timeout
    while time.time() < end:
        try:
            info = page.evaluate(FIND_JS, label)
            if info:
                return info
        except PWError:
            pass                                   # page navigating; try again
        time.sleep(0.5)
    try:
        seen = page.evaluate(DROPDOWNS_JS)
    except PWError:
        seen = "unavailable"
    raise WatcherError(f"Option '{label}' not found in any dropdown. Dropdowns now show: {seen}")


def apply_filters(page, region: str, pou: str, course: str) -> None:
    """Select Region, Pou, Course; re-verify because each postback may reset the others."""
    for _ in range(6):
        all_ok = True
        for label in (region, pou, course):
            info = find_option(page, label)
            if info["selected"]:
                continue
            all_ok = False
            page.locator("select").nth(info["index"]).select_option(index=info["k"])
            settle(page)
        if all_ok:
            return
    raise WatcherError(f"Could not keep the filters {region} / {pou} / {course} selected.")


def body_text(page) -> str:
    try:
        return page.locator("body").inner_text()
    except PWError:
        return ""


def wait_for_table(page, timeout: float) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        t = body_text(page)
        if "Available Seats" in t and "Batch No" in t:
            return True
        try:                                           # header wording may differ: real data rows count too
            if any(parse_date(c[2]) for c in page.evaluate(ROWS_JS)):
                return True
        except PWError:
            pass
        time.sleep(0.5)
    return False


def click_get_list(page) -> None:
    btn = page.locator("input[value='Get List' i], button:has-text('Get List'), a:has-text('Get List')")
    end = time.time() + 10
    while btn.count() == 0 and time.time() < end:
        time.sleep(0.5)
    if btn.count() == 0:
        dump_debug(page, "no_get_list_button")
        raise WatcherError("The 'Get List' button was not found on the ICAI page.")
    try:
        page.evaluate("window.__icai_marker = 1")           # vanishes if the page reloads
    except PWError:
        pass
    btn.first.click()
    for _ in range(16):                                      # wait for reload (or ajax refresh)
        time.sleep(0.5)
        try:
            if page.evaluate("window.__icai_marker !== 1"):
                break
        except PWError:
            break
    settle(page)


def read_rows(page) -> list[list[str]]:
    for _ in range(4):
        try:
            return page.evaluate(ROWS_JS)
        except PWError:
            time.sleep(1)
    raise WatcherError("Could not read the result table (the page kept reloading).")


def norm(text: str) -> str:
    return " ".join((text or "").replace("\u2013", "-").replace("\u2014", "-").split()).casefold()


def pou_matches(cell: str, pou: str) -> bool:
    a, b = cell.strip().casefold(), pou.strip().casefold()
    return bool(a) and (a == b or a in b or b in a)


def fetch_pou(page, region: str, pou: str, course: str, quiet: bool = False) -> dict[str, Any]:
    """Return {'rows': [...], 'valid': bool} for one region / centre / course.
    quiet=True is used for entries that showed no table on the last checks: fewer, shorter retries."""
    open_page(page)
    table_seen = False
    waits = (8, 6) if quiet else (15, 10, 15)
    for attempt in range(1, len(waits) + 1):
        if attempt == 3:
            open_page(page)                            # last try: start again from a freshly loaded page
        apply_filters(page, region, pou, course)
        click_get_list(page)
        table_seen = wait_for_table(page, waits[attempt - 1] * WAIT_SCALE)
        if table_seen:
            break
        log(f"{pou}: result table not visible after attempt {attempt}; retrying.")
    if not table_seen:
        snippet = " ".join(body_text(page).split())[:300]
        log(f"{pou}: ICAI page text after {len(waits)} tries: {snippet!r}")
    raw = read_rows(page)

    rows: dict[str, dict[str, str]] = {}
    other = 0
    other_course = 0
    for c in raw:
        if parse_date(c[2]) is None:
            continue                                         # header or filler row
        if norm(c[6]) != norm(course):
            other_course += 1
            continue
        if not pou_matches(c[5], pou):
            other += 1
            continue
        rows[c[0]] = {"batch_no": c[0], "seats": c[1], "from_date": c[2], "to_date": c[3],
                      "batch_time": c[4], "pou": pou, "course": c[6], "open_for": c[7],
                      "venue": c[8] if len(c) > 8 else "", "session": session_of(c[4])}
    log(f"{pou} / {course}: table_seen={table_seen}, {len(rows)} batch row(s)"
        + (f", ignored {other} row(s) of other centres" if other else "")
        + (f", ignored {other_course} row(s) of other courses" if other_course else ""))
    if not table_seen:
        dump_debug(page, f"no_table_{pou}")
    # A result is trustworthy if we saw the table, or the filters are still correctly selected.
    valid = table_seen
    if not valid:
        try:
            valid = all(find_option(page, lbl, timeout=2)["selected"] for lbl in (region, pou, course))
        except WatcherError:
            valid = False
    return {"rows": list(rows.values()), "valid": valid, "table_seen": table_seen}


def combo_key(region: str, pou: str, course: str) -> str:
    return f"{norm(region)}|{norm(pou)}|{norm(course)}"


def _fetch_chunk(combos: list[tuple[str, str, str]], kick=lambda: None,
                 quiet: frozenset[str] = frozenset()) -> dict[str, dict[str, Any]]:
    """One browser handles its share of the entries, one page visit each. A problem with one entry
    (for example a misspelt centre) is recorded for that entry only and never blocks the others."""
    out: dict[str, dict[str, Any]] = {}
    with sync_playwright() as pw:
        kwargs: dict[str, Any] = {"headless": True}
        if BROWSER_EXECUTABLE:
            kwargs["executable_path"] = BROWSER_EXECUTABLE
        if BROWSER_ARGS:
            kwargs["args"] = BROWSER_ARGS
        try:
            browser = pw.chromium.launch(**kwargs)
        except Exception as exc:
            raise WatcherError(f"Browser could not start: {exc}") from exc
        try:
            ctx = browser.new_context(user_agent=UA, locale="en-IN", timezone_id="Asia/Kolkata",
                                      viewport={"width": 1366, "height": 900})
            page = ctx.new_page()
            page.set_default_timeout(20000)
            page.set_default_navigation_timeout(45000)
            for region, pou, course in combos:
                kick()
                key = combo_key(region, pou, course)
                try:
                    out[key] = fetch_pou(page, region, pou, course, quiet=key in quiet)
                except WatcherError as exc:
                    dump_debug(page, f"failure_{pou}")
                    out[key] = {"error": str(exc)}
                except Exception as exc:
                    dump_debug(page, f"failure_{pou}")
                    out[key] = {"error": f"{type(exc).__name__}: {exc}"}
        finally:
            try:
                browser.close()
            except Exception:
                pass
    return out


def fetch_all(combos: list[tuple[str, str, str]], kick=lambda: None,
              quiet: frozenset[str] = frozenset()) -> dict[str, dict[str, Any]]:
    """Visit every distinct region/centre/course. Up to MAX_PARALLEL browsers work side by side,
    so a long watchlist does not make each full check slower in proportion."""
    workers = max(1, min(MAX_PARALLEL, len(combos)))
    if workers == 1:
        return _fetch_chunk(combos, kick, quiet)
    chunks = [combos[i::workers] for i in range(workers)]       # the first entries start straight away
    out: dict[str, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futures = [(ex.submit(_fetch_chunk, c, kick, quiet), c) for c in chunks if c]
        for fut, chunk in futures:
            try:
                out.update(fut.result())
            except Exception as exc:
                for region, pou, course in chunk:
                    out[combo_key(region, pou, course)] = {"error": f"{type(exc).__name__}: {exc}"}
    return out


# --------------------------------------------------------------------------- watchlist
TOPIC_RE = re.compile(r"^[A-Za-z0-9_-]{6,64}$")


def resolve_course(text: str) -> str:
    """Accept short names such as 'Orientation' when they match exactly one known course."""
    n = norm(text)
    for c in KNOWN_COURSES:
        if norm(c) == n:
            return c
    hits = [c for c in KNOWN_COURSES if n and n in norm(c)]
    return hits[0] if len(hits) == 1 else text.strip()


def parse_watchlist(text: str) -> tuple[list[dict[str, Any]], list[str]]:
    """Each line:  Region | Centre | Course | Topic(s) | Date or date range (last two optional)."""
    lines: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    for no, raw in enumerate(text.splitlines(), 1):
        s = raw.strip()
        if not s or s.startswith("#"):
            continue
        parts = [p.strip() for p in s.split("|")]
        if len(parts) < 3 or not all(parts[:3]):
            errors.append(f"Line {no} needs 'Region | Centre | Course | Topic | Date': {s[:80]!r}")
            continue
        region, pou, course = parts[0], parts[1], resolve_course(parts[2])
        topics: list[str] = []
        bad = ""
        for t in re.split(r"[,\s]+", (parts[3] if len(parts) > 3 else "").strip() or "me"):
            if not t:
                continue
            if t.lower() == "me":
                t = "me"
            elif not TOPIC_RE.match(t):
                bad = t
                break
            if t not in topics:
                topics.append(t)
        if bad:
            errors.append(f"Line {no}: topic name {bad[:30]!r} must be 6-64 letters, digits, - or _")
            continue
        target = None
        window = None
        if len(parts) > 4 and parts[4]:
            bits = re.split(r"\s+(?:to|-|\u2013|\u2014)\s+", parts[4].strip(), maxsplit=1, flags=re.I)
            if len(bits) == 2:                                   # a range: ONLY batches starting inside it
                d1, d2 = parse_user_date(bits[0]), parse_user_date(bits[1])
                if d1 is None or d2 is None or d2 < d1:
                    errors.append(f"Line {no}: date range {parts[4][:40]!r} must look like "
                                  "12/01/2027 - 28/02/2027 (start date first)")
                    continue
                window = (d1, d2)
            else:                                                # one date: mark later batches TARGET
                target = parse_user_date(parts[4])
                if target is None:
                    errors.append(f"Line {no}: date {parts[4][:20]!r} must look like 12/01/2027 "
                                  "or a range such as 12/01/2027 - 28/02/2027")
                    continue
        lid = "|".join([norm(region), norm(pou), norm(course), ",".join(sorted(topics))])
        if window:
            lid += f"|{window[0]:%Y%m%d}-{window[1]:%Y%m%d}"
        lines.setdefault(lid, {"id": lid, "region": region, "pou": pou, "course": course,
                               "topics": topics, "target": target, "window": window, "no": no})
    return list(lines.values()), errors


def read_watchlist_text() -> tuple[str, str]:
    if WATCHLIST_URL:
        try:
            r = requests.get(WATCHLIST_URL, timeout=15, headers={"Cache-Control": "no-cache"})
            r.raise_for_status()
            return r.text, "online"
        except requests.RequestException as exc:
            log(f"Could not download the watchlist ({exc}); using the copy checked out with the code.")
    try:
        return WATCHLIST_FILE.read_text(encoding="utf-8"), "file"
    except FileNotFoundError:
        return "", "none"


def default_lines() -> list[dict[str, Any]]:
    target = parse_user_date(DEFAULT_TARGET)
    out = []
    for pou in [p.strip() for p in DEFAULT_POUS.replace(";", ",").split(",") if p.strip()]:
        lid = "|".join([norm(DEFAULT_REGION), norm(pou), norm(DEFAULT_COURSE), "me"])
        out.append({"id": lid, "region": DEFAULT_REGION, "pou": pou, "course": resolve_course(DEFAULT_COURSE),
                    "topics": ["me"], "target": target, "window": None, "no": 0})
    return out


def load_lines() -> tuple[list[dict[str, Any]], list[str], str]:
    text, src = read_watchlist_text()
    lines, errors = parse_watchlist(text)
    if not lines and not errors:
        log("No watchlist.txt found/non-empty: using REGION/POUS/COURSE defaults.")
        return default_lines(), [], "defaults"
    return lines, errors, src


# --------------------------------------------------------------------------- messages
# Phone notifications are plain text. The TITLE says what happened (ASCII only: it travels in an
# HTTP header). The BODY always has the same order: seats, dates, time, place, batch id, then
# a "NEXT" line telling the reader exactly what to do.
def seat_num(seats: Any) -> int | None:
    try:
        return int(str(seats).strip())
    except ValueError:
        return None


def seats_title(seats: Any) -> str:
    n = seat_num(seats)
    return str(seats) if n is None else ("FULL" if n == 0 else f"{n} seats")


def seats_line(seats: Any) -> str:
    n = seat_num(seats)
    return str(seats) if n is None else ("0 - FULL right now" if n == 0 else str(n))


def pretty_dates(a: str, b: str) -> str:
    d1, d2 = parse_date(a), parse_date(b)
    if not d1 or not d2:
        return f"{a} to {b}"
    if d1.year == d2.year:
        return f"{d1.day} {d1:%b} - {d2.day} {d2:%b %Y}"
    return f"{d1.day} {d1:%b %Y} - {d2.day} {d2:%b %Y}"


def _clock(h: str, m: str, ap: str) -> str:
    return f"{int(h)}:{int(m):02d} {ap.upper()}"


def pretty_time(batch_time: str) -> str:
    t = " ".join((batch_time or "").split())
    m = re.findall(r"(\d{1,2})\s*[-:]\s*(\d{1,2})\s*[-:]?\s*(AM|PM)", t, re.I)
    if len(m) < 2:
        return t or "time not shown"
    if "probable" in session_of(batch_time):                  # ICAI typed the start as PM by mistake
        return f"{_clock(m[0][0], m[0][1], 'AM')} - {_clock(*m[1])} (ICAI shows '{t}')"
    return f"{_clock(*m[0])} - {_clock(*m[1])}"


def session_word(r: dict[str, str]) -> str:
    s = r.get("session", "")
    if s.startswith("MORNING"):
        return "Morning (probably)" if "probable" in s else "Morning"
    return {"AFTERNOON": "Afternoon", "EVENING": "Evening"}.get(s.split(" ")[0], "Time unclear")


def course_short(course: str) -> str:
    return "Orientation" if "orientation" in course.casefold() else course


def batch_id(r: dict[str, str]) -> str:
    return re.sub(r"^Physical\s+", "", r["batch_no"])


def batch_card(r: dict[str, str]) -> str:
    return (f"💺 Seats: {seats_line(r['seats'])}\n"
            f"📅 {pretty_dates(r['from_date'], r['to_date'])}\n"
            f"🕐 {session_word(r)}, {pretty_time(r['batch_time'])}\n"
            f"📍 {r['pou']} · {course_short(r['course'])}\n"
            f"🆔 {batch_id(r)}")


NEXT_REGISTER = "👉 NEXT: Seats are available - register NOW. Tap this message to open the ICAI login."
NEXT_FULL = "👉 NEXT: No seats right now. Nothing to do - you'll get an alert if seats open."
NEXT_FILLING = "👉 NEXT: Seats are going - register soon if you want this batch. Tap this message to open the ICAI login."
NEXT_CHECK = "👉 NEXT: Check the new details, then register if it still suits you. Tap this message to open the ICAI login."
NEXT_GONE = "👉 NEXT: Probably full or closed. Nothing to do - you'll get an alert if it comes back."


def next_for_seats(seats: Any) -> str:
    return NEXT_FULL if seat_num(seats) == 0 else NEXT_REGISTER


def visible(line: dict[str, Any], res: dict[str, Any]) -> dict[str, Any]:
    """Keep only batches that START inside the line's date range (if it has one)."""
    w = line.get("window")
    if w is None or "error" in res:
        return res
    rows = []
    for r in res["rows"]:
        d = parse_date(r["from_date"])
        if d and w[0] <= d <= w[1]:
            rows.append(r)
    return {**res, "rows": rows}


def line_summary(line: dict[str, Any], res: dict[str, Any] | None) -> str:
    head = f"📍 {line['pou']} · {course_short(line['course'])}"
    if line.get("window"):
        head += f"  (starting {line['window'][0].day} {line['window'][0]:%b} - {line['window'][1].day} {line['window'][1]:%b %Y})"
    if res is None or "error" in res:
        return f"{head}\n   ⚠️ could not be read right now"
    res = visible(line, res)
    if not res["rows"]:
        if res.get("table_seen") is False:
            return (f"{head}\n   ICAI shows no batch table right now (no open batch, or the page did not load"
                    " - check the ICAI site if unsure)")
        return f"{head}\n   No batches listed right now"
    blocks = []
    for r in res["rows"]:
        star = "  ⭐ TARGET" if (line["target"] is not None and is_target(r, line["target"])) else ""
        blocks.append(f"   🆔 {batch_id(r)}\n"
                      f"   📅 {pretty_dates(r['from_date'], r['to_date'])}  ·  {session_word(r)}\n"
                      f"   💺 Seats: {seats_line(r['seats'])}{star}")
    return head + "\n" + "\n\n".join(blocks)


# --------------------------------------------------------------------------- change detection
def process_line(line: dict[str, Any], res: dict[str, Any], ls: dict[str, Any]) -> int:
    """Compare one watchlist line with what was seen before and alert its topics. Returns alerts sent."""
    seen: dict[str, Any] = ls["seen"]
    missing: dict[str, int] = ls["missing"]
    pou, topics, tdate = line["pou"], line["topics"], line["target"]
    has_target = tdate is not None
    baseline = not ls["initialized"]
    current = {r["batch_no"]: r for r in res["rows"]}
    alerts = 0

    for key, r in current.items():
        missing.pop(key, None)
        prev = seen.get(key)
        target = is_target(r, tdate)
        prio = "urgent" if target else "high"
        label = "TARGET " if (target and has_target) else ""
        if prev is None:
            if seat_num(r["seats"]) == 0:
                prio = "high"                          # full batch: worth knowing, not worth an alarm
            if baseline and not (target and has_target):
                pass                                   # first sight of this line: just learn the batches
            else:
                notify(f"NEW {label}BATCH - {pou} - {session_word(r).split(' ')[0]} - {seats_title(r['seats'])}",
                       batch_card(r) + "\n\n" + next_for_seats(r["seats"]), topics,
                       priority=prio, tags="rotating_light,new" if target else "new")
                alerts += 1
        else:
            changes = [(name, prev.get(f), r.get(f)) for f, name in TRACKED_FIELDS
                       if str(prev.get(f)) != str(r.get(f))]
            if changes:
                seat_change = any(n == "Seats" for n, _, _ in changes)
                old_n, new_n = seat_num(prev.get("seats")), seat_num(r["seats"])
                lines_changed = []
                for name, old, new in changes:
                    if name == "Seats":
                        lines_changed.append(f"💺 Seats: {old} → {new}")
                    elif name in ("From date", "To date"):
                        lines_changed.append(f"📅 {name}: {old} → {new}")
                    elif name == "Batch time":
                        lines_changed.append(f"🕐 Time: {old} → {new}")
                    else:
                        lines_changed.append(f"✏️ {name}: {old} → {new}")
                if seat_change and old_n == 0 and (new_n or 0) > 0:
                    head, nxt, p = "SEATS OPEN", NEXT_REGISTER, "urgent"
                    title_tail = f"{new_n} seats now"
                elif seat_change and new_n == 0:
                    head, nxt, p = "SEATS CHANGED", NEXT_FULL, "high"
                    title_tail = "now FULL"
                elif seat_change:
                    low = new_n is not None and new_n <= LOW_SEATS
                    head = "SEATS FILLING FAST" if low else "SEATS CHANGED"
                    nxt = NEXT_FILLING if (low or (new_n is not None and old_n is not None and new_n < old_n)) else NEXT_REGISTER
                    p = "urgent" if (target or low) else "high"
                    title_tail = f"{old_n} to {new_n} seats"
                else:
                    head, nxt, p, title_tail = "DETAILS CHANGED", NEXT_CHECK, prio, "dates/time changed"
                notify(f"{head} - {pou}{' - TARGET' if label else ''} - {title_tail}",
                       "WHAT CHANGED\n" + "\n".join(lines_changed) + "\n\nNOW\n" + batch_card(r) + "\n\n" + nxt,
                       topics, priority=p, tags="bell")
                alerts += 1
        seen[key] = r

    if baseline and not has_target:
        notify(f"NOW WATCHING - {pou}",
               "👀 You're all set. You'll get an alert when a batch is added, seats open or fill up, "
               "or a batch is removed.\n\nRIGHT NOW\n" + line_summary(line, res), topics,
               priority="default", tags="eyes")
        alerts += 1

    if res["valid"]:                                   # only trust "missing" on a valid result
        for key in [k for k in seen if k not in current]:
            missing[key] = missing.get(key, 0) + 1
            need = REMOVAL_CONFIRMATIONS + (0 if res.get("table_seen", True) else 1)   # be extra sure when ICAI showed no table
            if missing[key] >= need:
                old = seen.pop(key)
                missing.pop(key, None)
                notify(f"BATCH GONE (full/closed?) - {pou}",
                       "This batch is no longer listed on the ICAI page.\n\n" + batch_card(old) + "\n\n" + NEXT_GONE,
                       topics, priority="urgent" if is_target(old, tdate) else "high", tags="x")
                alerts += 1
    ls["initialized"] = True
    return alerts


def daily_due(last_date: str, now: dt.datetime | None = None) -> bool:
    """True once per IST calendar day, after HEARTBEAT_HOUR_IST."""
    now = now or now_ist()
    return now.hour >= HEARTBEAT_HOUR_IST and last_date != now.strftime("%Y-%m-%d")


def send_daily(lines: list[dict[str, Any]], results: dict[str, Any], state: dict[str, Any],
               only_me: bool = False, why: str = "daily status") -> None:
    """One 'still alive' message per topic (each topic sees only its own watchlist lines)."""
    by_topic: dict[str, list[dict[str, Any]]] = {}
    for ln in lines:
        for t in ln["topics"]:
            if only_me and t != "me":
                continue
            by_topic.setdefault(t, []).append(ln)
    today = now_ist().strftime("%Y-%m-%d")
    every = f"{CHECK_INTERVAL_SEC / 60:g} min"
    for topic, tl in by_topic.items():
        if not only_me and not daily_due(state["daily"].get(topic, "")):
            continue
        body = "\n\n".join(line_summary(ln, results.get(combo_key(ln["region"], ln["pou"], ln["course"]))) for ln in tl)
        if notify(f"ICAI watcher OK - {why}",
                  f"✅ Still watching - checking about every {every}.\n\n{body}\n\n"
                  "👉 NEXT: Nothing to do. You'll get an alert only when something changes.",
                  [topic], priority="default", tags="white_check_mark"):
            state["daily"][topic] = today


# --------------------------------------------------------------------------- main loop
def main() -> int:
    if not NTFY_TOPIC:
        log("ERROR: secret NTFY_TOPIC is missing or empty.")
        return 2

    if os.environ.get("SEND_TEST", "").lower() == "true":
        ok = notify("ICAI watcher test", "Phone alerts are working.", ["me"],
                    priority="default", tags="white_check_mark")
        return 0 if ok else 1

    watchdog = Watchdog(WATCHDOG_SEC)
    state = load_state()
    deadline = time.time() + RUN_MINUTES * 60 if RUN_MINUTES > 0 else None
    ok_checks = 0
    first = True
    log(f"Watcher started: every {CHECK_INTERVAL_SEC:.0f}s for "
        f"{'one check' if deadline is None else f'{RUN_MINUTES:.0f} min'}")

    while True:
        started = time.time()
        watchdog.kick()
        try:
            lines, wl_errors, src = load_lines()
            sig = "|".join(wl_errors)
            if sig != state.get("wl_errors_sig"):
                state["wl_errors_sig"] = sig
                if wl_errors:
                    notify("ICAI watcher: watchlist problem",
                           "⚠️ Some lines in watchlist.txt were skipped:\n"
                           + "\n".join("• " + e for e in wl_errors)
                           + "\n\n👉 NEXT: Fix them in GitHub (open watchlist.txt, tap the pencil icon, save).",
                           ["me"], priority="default", tags="warning")
            if not lines:
                raise WatcherError("watchlist.txt has no valid lines.")
            combos: list[tuple[str, str, str]] = []
            seen_keys: set[str] = set()
            for ln in lines:
                k = combo_key(ln["region"], ln["pou"], ln["course"])
                if k not in seen_keys:
                    seen_keys.add(k)
                    combos.append((ln["region"], ln["pou"], ln["course"]))
            if first:
                log(f"Watchlist ({src}): {len(lines)} line(s), {len(combos)} distinct page visit(s) per check")

            quiet = frozenset(k for k, n in state["no_table"].items() if n >= 2)
            results = fetch_all(combos, watchdog.kick, quiet)
            for k, v in results.items():                 # remember which entries keep showing no table
                if "error" in v:
                    continue
                if v.get("table_seen"):
                    state["no_table"].pop(k, None)
                else:
                    state["no_table"][k] = state["no_table"].get(k, 0) + 1
            good = {k: v for k, v in results.items() if "error" not in v}
            if not good:
                raise WatcherError(next(iter(results.values()))["error"] if results else "nothing to check")
            ok_checks += 1
            if state.get("failing"):
                notify("ICAI watcher recovered", "✅ The ICAI page can be read again.\n\n"
                       "👉 NEXT: Nothing to do - watching continues.",
                       ["me"], priority="default", tags="white_check_mark")
                state["failing"] = False

            alerts = 0
            for ln in lines:
                key = combo_key(ln["region"], ln["pou"], ln["course"])
                res = results[key]
                if "error" in res:                       # this one entry is broken; others carry on
                    last = state["combo_fail"].get(key + "|" + ",".join(ln["topics"]), 0)
                    if time.time() - last > FAILURE_ALERT_GAP_SEC:
                        notify("ICAI watcher: one entry could not be read",
                               f"⚠️ One watchlist line could not be read.\n\n"
                               f"📍 {ln['region']} / {ln['pou']} / {ln['course']}\n"
                               f"Reason: {res['error'][:300]}\n\n"
                               "👉 NEXT: Check the spelling of this line in watchlist.txt. Other lines are unaffected.",
                               ["me"], priority="default", tags="warning")
                        state["combo_fail"][key + "|" + ",".join(ln["topics"])] = time.time()
                    continue
                ls = state["lines"].setdefault(ln["id"], {"initialized": False, "seen": {}, "missing": {}})
                alerts += process_line(ln, visible(ln, res), ls)
            wanted = {ln["id"] for ln in lines}
            for stale in [i for i in state["lines"] if i not in wanted]:
                del state["lines"][stale]                # removed from watchlist -> fresh start if re-added

            if first:
                log("Current listing:\n" + "\n\n".join(
                    line_summary(ln, results.get(combo_key(ln["region"], ln["pou"], ln["course"]))) for ln in lines))
            manual = EVENT_NAME == "workflow_dispatch" and not CHAINED_RUN and first
            if manual:
                send_daily(lines, results, state, only_me=True, why="manual check")
            else:
                send_daily(lines, results, state)
            log(f"Check OK. Alerts sent this check: {alerts}")
        except WatcherError as exc:
            log(f"CHECK FAILED: {exc}")
            state["failing"] = True
            gap = time.time() - state["last_failure_alert"]
            if gap > FAILURE_ALERT_GAP_SEC or (EVENT_NAME == "workflow_dispatch" and not CHAINED_RUN and first):
                notify("ICAI watcher: check failed",
                       f"⚠️ The ICAI page could not be read.\n\nReason: {str(exc)[:250]}\n\n"
                       "👉 NEXT: Check the ICAI site yourself (tap this message). "
                       "The watcher keeps trying and will tell you when it works again.",
                       ["me"], priority="default", tags="warning", click=URL)
                state["last_failure_alert"] = time.time()
        except Exception as exc:                          # unexpected bug: keep the loop alive
            log(f"UNEXPECTED ERROR: {type(exc).__name__}: {exc}\n{traceback.format_exc()}")
            state["failing"] = True
        save_state(state)
        first = False

        if deadline is None:
            break
        wait = max(CHECK_INTERVAL_SEC - (time.time() - started), 20)    # never hammer ICAI
        if time.time() + wait + 5 > deadline:
            break
        time.sleep(wait)

    log(f"Run finished. Successful checks: {ok_checks}")
    return 0 if ok_checks else 1


if __name__ == "__main__":
    sys.exit(main())
