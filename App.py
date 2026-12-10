"""
DNFBP Risk Manager - Sanctions Screening  (v5)
----------------------------------------------
* Modern teal dashboard look (pill navigation, stat cards, soft grid background)
* Screening page: Person / Entity, per-site search mode, blocked-site detection,
  manual screenshot upload, one-page PNG/PDF report (Pakistan time)
* Dashboard: screenings Today / This month / This year, daily-monthly-yearly charts,
  outcome split (Clear / Possible / Confirmed / Incomplete)
* Records: searchable log of every screening, re-download saved PDF reports,
  CSV backup / restore
"""

import io
import json
import re
import sqlite3
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import streamlit as st
from PIL import Image, ImageDraw, ImageFont

TZ = ZoneInfo("Asia/Karachi")

# ----------------------------------------------------------------------------
# COLOUR PALETTE  (change here to re-theme the whole app)
# ----------------------------------------------------------------------------
TEAL = "#0F766E"        # primary / active pills / buttons
TEAL_DARK = "#115E59"   # hover, headings accent
INK = "#0F1F1C"         # main text
MUTED = "#5B6B67"       # secondary text
BG = "#F4F5F0"          # page background (warm off-white)
LINE = "#E3E6DF"        # borders
GREEN = "#16A34A"       # Clear / success
AMBER = "#D97706"       # Possible match / warning
RED = "#DC2626"         # Confirmed match / danger
BLUE = "#2563EB"        # Pending / info
PURPLE = "#7C3AED"      # accent (persons / entities)
SLATE = "#64748B"       # Incomplete / unavailable

MODE_NAME = "Name only"
MODE_ID = "CNIC / NTN only"
MODE_BOTH = "Both (Name + CNIC/NTN)"
MODES = [MODE_NAME, MODE_ID, MODE_BOTH]
SHORT_MODE = {MODE_NAME: "Name", MODE_ID: "CNIC/NTN", MODE_BOTH: "Name + CNIC/NTN"}

TYPE_PERSON = "Person (CNIC)"
TYPE_ENTITY = "Entity (NTN)"

SOURCES = [
    {"key": "fic", "title": "1. FIC South Africa - TFS Search", "kind": "search",
     "url": "https://tfs.fic.gov.za/Pages/Search", "default_mode": MODE_BOTH,
     "has_id": {"person": True, "entity": False}},
    {"key": "nacta", "title": "2. NACTA - National Foreign Sanctions (NFS)", "kind": "search",
     "url": "https://nfs.nacta.gov.pk/", "default_mode": MODE_ID,
     "has_id": {"person": True, "entity": True}},
    {"key": "secdiv", "title": "3. SECDIV - UNSC Sanctions List", "kind": "list",
     "url": "https://secdiv.gov.pk/unsc_sanctions_list", "default_mode": MODE_NAME,
     "has_id": {"person": True, "entity": False},
     "panes": {"person": "#tab-table2", "entity": "#tab-table1"}},
]
APP_TITLE = "4. PRAL DNFBP Mobile App (manual screenshot)"
STATUS_OPTIONS = ["No match found", "Possible match - needs review",
                  "Confirmed match - ESCALATE", "Source unavailable", "Pending review"]
STATUS_COLOR = {"No match found": GREEN, "Possible match - needs review": AMBER,
                "Confirmed match - ESCALATE": RED, "Source unavailable": SLATE, "Pending review": BLUE}

OUTCOMES = ["Clear", "Possible match", "Confirmed match", "Incomplete"]
OUTCOME_COLOR = {"Clear": GREEN, "Possible match": AMBER, "Confirmed match": RED, "Incomplete": SLATE}
OUTCOME_DOT = {"Clear": "🟢", "Possible match": "🟠", "Confirmed match": "🔴", "Incomplete": "⚪"}


# ----------------------------------------------------------------------------
# Database (SQLite) - screening log
# ----------------------------------------------------------------------------
def _db_path():
    base = Path(__file__).resolve().parent
    try:
        t = base / ".write_test"
        t.write_text("x")
        t.unlink()
        return base / "screenings.db"
    except Exception:
        return Path(tempfile.gettempdir()) / "screenings.db"


DB_FILE = _db_path()


def db():
    con = sqlite3.connect(DB_FILE)
    con.execute("""CREATE TABLE IF NOT EXISTS screenings(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        created TEXT, day TEXT, month TEXT, year TEXT,
        client TEXT, ctype TEXT, ident TEXT, officer TEXT,
        overall TEXT, detail TEXT, pdf BLOB)""")
    return con


def overall_of(statuses):
    if any(s.startswith("Confirmed") for s in statuses):
        return "Confirmed match"
    if any(s.startswith("Possible") for s in statuses):
        return "Possible match"
    if any(s in ("Pending review", "Source unavailable") for s in statuses):
        return "Incomplete"
    return "Clear"


def detail_of(results):
    return json.dumps([{"source": r["title"], "mode": r["mode"], "status": r["status"]} for r in results])


def insert_screening(now, client, ctype, ident, officer, results):
    n = now.replace(tzinfo=None)
    with db() as con:
        cur = con.execute(
            "INSERT INTO screenings(created,day,month,year,client,ctype,ident,officer,overall,detail) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (n.isoformat(timespec="seconds"), n.strftime("%Y-%m-%d"), n.strftime("%Y-%m"), n.strftime("%Y"),
             client, ctype, ident, officer, overall_of([r["status"] for r in results]), detail_of(results)))
        return cur.lastrowid


def update_screening(rec_id, results, pdf_bytes):
    with db() as con:
        con.execute("UPDATE screenings SET overall=?, detail=?, pdf=? WHERE id=?",
                    (overall_of([r["status"] for r in results]), detail_of(results), pdf_bytes, rec_id))


def load_df():
    with db() as con:
        df = pd.read_sql_query(
            "SELECT id,created,day,month,year,client,ctype,ident,officer,overall,detail,"
            "(pdf IS NOT NULL) AS has_pdf FROM screenings ORDER BY id DESC", con)
    if not df.empty:
        df["created_dt"] = pd.to_datetime(df["created"])
    return df


def get_pdf(rec_id):
    with db() as con:
        row = con.execute("SELECT pdf FROM screenings WHERE id=?", (rec_id,)).fetchone()
    return row[0] if row and row[0] else None


def restore_csv(file):
    df = pd.read_csv(file, dtype=str).fillna("")
    need = {"created", "client", "ctype", "ident", "officer", "overall", "detail"}
    if not need.issubset(df.columns):
        return 0, "CSV is missing required columns."
    added = 0
    with db() as con:
        for _, r in df.iterrows():
            exists = con.execute("SELECT 1 FROM screenings WHERE created=? AND client=? AND ident=?",
                                 (r["created"], r["client"], r["ident"])).fetchone()
            if exists:
                continue
            d = pd.to_datetime(r["created"])
            con.execute(
                "INSERT INTO screenings(created,day,month,year,client,ctype,ident,officer,overall,detail) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (r["created"], d.strftime("%Y-%m-%d"), d.strftime("%Y-%m"), d.strftime("%Y"),
                 r["client"], r["ctype"], r["ident"], r["officer"], r["overall"], r["detail"]))
            added += 1
    return added, ""


# ----------------------------------------------------------------------------
# Browser setup
# ----------------------------------------------------------------------------
@st.cache_resource(show_spinner="Preparing browser engine (first run only)...")
def ensure_browser():
    try:
        subprocess.run([sys.executable, "-m", "playwright", "install", "chromium"],
                       check=True, capture_output=True, timeout=600)
        return True
    except Exception as e:  # noqa
        return f"Browser install failed: {e}"


# ----------------------------------------------------------------------------
# Image helpers
# ----------------------------------------------------------------------------
def font(size):
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def hex_rgb(h):
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def stamp(img, lines):
    img = img.convert("RGB")
    f = font(max(14, img.width // 70))
    pad = 8
    line_h = getattr(f, "size", 12) + 6
    banner_h = pad * 2 + line_h * len(lines)
    out = Image.new("RGB", (img.width, img.height + banner_h), "white")
    d = ImageDraw.Draw(out)
    d.rectangle([0, 0, img.width, banner_h], fill=(224, 240, 237))
    y = pad
    for ln in lines:
        d.text((pad, y), ln, fill=hex_rgb(INK), font=f)
        y += line_h
    out.paste(img, (0, banner_h))
    return out


def stack(images, gap=12):
    if len(images) == 1:
        return images[0]
    w = max(i.width for i in images)
    h = sum(i.height for i in images) + gap * (len(images) - 1)
    out = Image.new("RGB", (w, h), (200, 200, 200))
    y = 0
    for im in images:
        out.paste(im, (0, y))
        y += im.height + gap
    return out


def placeholder(text):
    img = Image.new("RGB", (1366, 500), (250, 240, 240))
    ImageDraw.Draw(img).text((40, 40), text, fill=(150, 0, 0), font=font(26))
    return img


# ----------------------------------------------------------------------------
# Web automation (Playwright)
# ----------------------------------------------------------------------------
ID_RE = re.compile(r"cnic|\bnic\b|ntn|passport|identity|identification|national.?id|\bid\b|id.?(no|num)|registration|number|computerized", re.I)
NAME_RE = re.compile(r"name|entity|individual|person|title|keyword|search", re.I)
BTN_RE = re.compile(r"search|submit|find|check|screen|go\b", re.I)
BLOCK_RE = re.compile(r"web page blocked|access denied|request blocked|you have been blocked|"
                      r"attack id|forbidden|verify you are human|captcha", re.I)
BLOCK_MSG = ("BLOCKED: the website refused access from this server (likely a Pakistan-only / IP restriction "
             "or captcha). Run the app from a Pakistani network or upload a manual screenshot.")
PERSON_RX = re.compile(r"^\s*(?:[\w\-\.]+\s+){0,3}(?:person|persons|individual|individuals|people)\s*$", re.I)
ENTITY_RX = re.compile(r"^\s*(?:[\w\-\.]+\s+){0,3}(?:entity|entities|organi[sz]ations?|compan(?:y|ies)|firms?|business|businesses)\s*$", re.I)


def label_of(ctype):
    return "Person" if ctype == "person" else "Entity"


def id_label(ctype):
    return "CNIC" if ctype == "person" else "NTN"


def is_blocked(page, max_len=None):
    try:
        body = page.inner_text("body")
        if max_len and len(body) > max_len:
            return False
        return bool(BLOCK_RE.search(body))
    except Exception:
        return False


def viewport_shot(page):
    return Image.open(io.BytesIO(page.screenshot(full_page=False)))


def page_shot(page):
    img = Image.open(io.BytesIO(page.screenshot(full_page=True)))
    if img.height > 2000:
        img = img.crop((0, 0, img.width, 2000))
    return img


def settle(page):
    try:
        page.wait_for_load_state("networkidle", timeout=15000)
    except Exception:
        pass
    page.wait_for_timeout(2000)


def select_section(page, ctype):
    rx = PERSON_RX if ctype == "person" else ENTITY_RX
    cands = [page.get_by_role("tab", name=rx), page.get_by_role("link", name=rx),
             page.get_by_role("button", name=rx), page.get_by_role("radio", name=rx),
             page.get_by_label(rx), page.get_by_text(rx)]
    for c in cands:
        try:
            for i in range(min(c.count(), 6)):
                el = c.nth(i)
                if el.is_visible():
                    el.click(timeout=3000)
                    page.wait_for_timeout(1000)
                    return True
        except Exception:
            continue
    try:
        sels = page.locator("select:visible")
        for i in range(min(sels.count(), 5)):
            for o in sels.nth(i).locator("option").all_inner_texts():
                if rx.search(o.strip()):
                    sels.nth(i).select_option(label=o.strip())
                    page.wait_for_timeout(1000)
                    return True
    except Exception:
        pass
    return False


def find_boxes(page):
    loc = page.locator("input:visible")
    boxes = []
    for i in range(min(loc.count(), 25)):
        el = loc.nth(i)
        t = (el.get_attribute("type") or "text").lower()
        if t not in ("text", "search", "number", "tel", "email", ""):
            continue
        hint = " ".join(filter(None, [el.get_attribute(a) for a in
                                      ("placeholder", "name", "id", "aria-label", "title")]))
        try:
            hint += " " + el.evaluate("e => (e.labels && e.labels.length ? e.labels[0].innerText : '')")
        except Exception:
            pass
        is_id, is_name = bool(ID_RE.search(hint)), bool(NAME_RE.search(hint))
        kind = "combo" if (is_id and is_name) else "id" if is_id else "name" if is_name else "unknown"
        boxes.append({"el": el, "kind": kind, "hint": hint.strip()})
    return boxes


def pick_boxes(boxes):
    name_box = next((b for b in boxes if b["kind"] == "name"), None) or \
        next((b for b in boxes if b["kind"] == "combo"), None)
    id_box = next((b for b in boxes if b["kind"] == "id" and b is not name_box), None) or \
        next((b for b in boxes if b["kind"] == "combo" and b is not name_box), None)
    if len(boxes) == 2 and any(b["kind"] == "unknown" for b in boxes):
        if name_box is None and id_box is None:
            name_box, id_box = boxes[0], boxes[1]
        elif name_box is None:
            name_box = next(b for b in boxes if b is not id_box)
        elif id_box is None:
            id_box = next(b for b in boxes if b is not name_box)
    return name_box, id_box


def submit(page, last_box):
    btn = page.locator("button:visible, a.btn:visible, a[role=button]:visible").filter(has_text=BTN_RE)
    if btn.count():
        btn.first.click()
        return
    sub = page.locator("input[type=submit]:visible, input[type=button]:visible")
    if sub.count():
        sub.first.click()
        return
    last_box.press("Enter")


def effective_mode(src, ctype, mode):
    if mode in (MODE_ID, MODE_BOTH) and not src["has_id"][ctype]:
        return MODE_NAME, (f"{id_label(ctype)} search is not available in this site's "
                           f"{label_of(ctype)} section - searched by name only.")
    return mode, ""


def run_pass(page, src, ctype, fields, timeout_ms):
    page.goto(src["url"], wait_until="domcontentloaded", timeout=timeout_ms)
    try:
        page.wait_for_load_state("networkidle", timeout=15000)
    except Exception:
        pass
    if is_blocked(page):
        return viewport_shot(page), BLOCK_MSG

    sec_ok = select_section(page, ctype)
    sec_note = (f"{label_of(ctype)} section selected." if sec_ok else
                f"WARNING: could not find a Person/Entity switch - searched on the default view; "
                f"verify it is the {label_of(ctype)} section.")

    boxes = find_boxes(page)
    if not boxes:
        return None, sec_note + " No search box detected."
    name_box, id_box = pick_boxes(boxes)
    single = boxes[0] if len(boxes) == 1 else None
    values = dict(fields)

    if len(fields) == 2:
        if not name_box or not id_box or name_box["el"] == id_box["el"]:
            return None, sec_note + " Section has no separate Name and ID boxes."
        name_box["el"].fill(values["name"])
        id_box["el"].fill(values["id"])
        submit(page, id_box["el"])
        note = f"{sec_note} Both fields filled (name: '{name_box['hint']}', id: '{id_box['hint']}')."
    else:
        kind, value = fields[0]
        box = (name_box if kind == "name" else id_box) or single
        if box is None:
            return None, sec_note + f" No {'Name' if kind == 'name' else 'CNIC/NTN'} box found in this section."
        box["el"].fill(value)
        submit(page, box["el"])
        note = f"{sec_note} Searched by {'Name' if kind == 'name' else 'CNIC/NTN'} in box '{box['hint'] or 'only input'}'."
    settle(page)
    if is_blocked(page):
        return viewport_shot(page), BLOCK_MSG
    return page_shot(page), note


def scan_list(page, src, ctype, name, ident, eff, timeout_ms):
    shots, notes = [], []
    page.goto(src["url"], wait_until="domcontentloaded", timeout=timeout_ms)
    settle(page)
    if is_blocked(page, max_len=6000):
        return [(viewport_shot(page), "blocked")], [BLOCK_MSG]

    ok = select_section(page, ctype)
    notes.append(f"{label_of(ctype)} table selected." if ok else
                 f"WARNING: could not click the {label_of(ctype)} tab - verify the screenshot.")
    pane = page.locator(src["panes"][ctype])

    queries = []
    if eff in (MODE_NAME, MODE_BOTH):
        queries.append(("Name", name))
    if eff in (MODE_ID, MODE_BOTH) and ident:
        queries.append(("CNIC/NTN", ident))

    sbox = None
    for cand in (pane.locator("input[type=search]:visible"), page.locator("input[type=search]:visible")):
        try:
            if cand.count():
                sbox = cand.first
                break
        except Exception:
            pass

    for label, q in queries:
        hits, method, hit_idx = [], "", []
        used_box = False
        if sbox is not None:
            try:
                sbox.fill("")
                sbox.fill(q)
                page.wait_for_timeout(1500)
                vis = [t.strip() for t in pane.locator("tbody tr:visible").all_inner_texts()]
                hits = [t for t in vis if t and not re.search(r"no matching records|no data available", t, re.I)]
                method, used_box = "table search box", True
            except Exception:
                used_box = False
        if not used_box:
            rows = pane.locator("tbody tr")
            try:
                orig = rows.all_inner_texts()
            except Exception:
                orig = []
            toks = [t for t in re.findall(r"\w+", q.lower()) if len(t) > 2]
            digits = re.sub(r"\D", "", q)
            for i, t in enumerate(orig):
                tl = t.lower()
                if label == "Name" and toks and all(tok in tl for tok in toks):
                    hit_idx.append(i)
                elif label == "CNIC/NTN" and digits and digits in re.sub(r"\D", "", t):
                    hit_idx.append(i)
            hits = [orig[i] for i in hit_idx]
            method = f"page scan of {len(orig)} rows (table may be paginated)"
            for i in hit_idx[:5]:
                try:
                    rows.nth(i).evaluate("e => e.style.outline = '3px solid red'")
                except Exception:
                    pass
            try:
                if hit_idx:
                    rows.nth(hit_idx[0]).scroll_into_view_if_needed(timeout=3000)
            except Exception:
                pass
        try:
            if not hits:
                pane.locator("table").first.scroll_into_view_if_needed(timeout=3000)
        except Exception:
            pass
        codes = ", ".join(h.split("\t")[0].strip() for h in hits[:3])
        notes.append(f"{label} '{q}': {len(hits)} matching row(s) via {method}" + (f" - e.g. {codes}" if hits else "") + ".")
        shots.append((viewport_shot(page), label))
    return shots, notes


def screenshot_site(src, name, ident, mode, ctype, timeout_ms=45000):
    from playwright.sync_api import sync_playwright

    eff, mode_note = effective_mode(src, ctype, mode)
    shots, notes = [], ([mode_note] if mode_note else [])
    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--no-sandbox", "--disable-dev-shm-usage"])
        ctx = browser.new_context(viewport={"width": 1366, "height": 900}, ignore_https_errors=True)
        page = ctx.new_page()
        try:
            if src["kind"] == "list":
                s2, n2 = scan_list(page, src, ctype, name, ident, eff, timeout_ms)
                shots += s2
                notes += n2
            else:
                if eff == MODE_NAME:
                    plans = [[("name", name)]]
                elif eff == MODE_ID:
                    plans = [[("id", ident)]]
                else:
                    plans = [[("name", name), ("id", ident)]]
                for fields in plans:
                    img, note = run_pass(page, src, ctype, fields, timeout_ms)
                    if img is not None:
                        label = " + ".join("Name" if k == "name" else "CNIC/NTN" for k, _ in fields)
                        shots.append((img, label))
                        notes.append(note)
                    elif len(fields) == 2:
                        notes.append(note + " Running two separate searches instead.")
                        for f in fields:
                            img2, note2 = run_pass(page, src, ctype, [f], timeout_ms)
                            notes.append(note2)
                            if img2 is not None:
                                shots.append((img2, "Name" if f[0] == "name" else "CNIC/NTN"))
                    else:
                        notes.append(note)
                        shots.append((viewport_shot(page), "page (not searched)"))
        except Exception as e:
            notes.append(f"Could not load: {e}")
        finally:
            browser.close()
    return shots, " | ".join(n for n in notes if n), eff


# ----------------------------------------------------------------------------
# One-page report
# ----------------------------------------------------------------------------
def build_report(client, ident, kind, ctype, officer, now, items):
    W, H = 1240, 1754
    page = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(page)

    d.rectangle([0, 0, W, 190], fill=hex_rgb(TEAL))
    d.text((40, 20), "DNFBP SANCTIONS / TFS SCREENING REPORT", fill="white", font=font(38))
    d.text((40, 80), f"Client / Entity: {client}", fill="white", font=font(26))
    d.text((40, 115), f"Client type: {label_of(ctype)}   |   {kind}: {ident or 'N/A'}", fill="white", font=font(26))
    d.text((40, 150), f"Screened on: {now.strftime('%d-%b-%Y  %H:%M:%S')} (PKT)   |   Officer: {officer or 'N/A'}",
           fill=(210, 240, 235), font=font(20))

    margin, gap = 30, 20
    cell_w = (W - 2 * margin - gap) // 2
    cell_h = 600
    top = 215
    for i, it in enumerate(items):
        r, c = divmod(i, 2)
        x = margin + c * (cell_w + gap)
        y = top + r * (cell_h + 90 + gap)
        d.text((x, y), it["title"], fill=hex_rgb(TEAL_DARK), font=font(17))
        thumb = it["image"].copy()
        thumb.thumbnail((cell_w, cell_h))
        d.rectangle([x - 1, y + 29, x + cell_w, y + 30 + cell_h], outline=(150, 150, 150))
        page.paste(thumb, (x, y + 30))
        d.text((x, y + 38 + cell_h), f"Result: {it['status']}", fill=hex_rgb(STATUS_COLOR[it["status"]]), font=font(20))
        d.text((x, y + 62 + cell_h), f"Searched by: {it['mode']}", fill=(60, 60, 60), font=font(17))

    fy = H - 130
    d.line([40, fy, W - 40, fy], fill=(120, 120, 120), width=2)
    d.text((40, fy + 15), "Prepared by: ______________________", fill="black", font=font(20))
    d.text((460, fy + 15), "Reviewed by (Compliance Officer): ______________________", fill="black", font=font(20))
    d.text((40, fy + 70),
           "System-generated screening record. Screenshots captured at time of search. Retain for audit.",
           fill=(90, 90, 90), font=font(16))
    return page


# ----------------------------------------------------------------------------
# Look & feel (CSS + small HTML helpers)
# ----------------------------------------------------------------------------
CSS = f"""
<style>
@import url('https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@400;500;600;700;800&display=swap');
:root {{ --teal:{TEAL}; --teal-d:{TEAL_DARK}; --ink:{INK}; --muted:{MUTED}; --line:{LINE}; }}
html, body, [class*="css"], .stApp {{ font-family:'Plus Jakarta Sans', system-ui, sans-serif; color:var(--ink); }}
.stApp {{
  background-color:{BG};
  background-image:
    radial-gradient(circle at 8% 12%, rgba(15,118,110,.10), transparent 38%),
    linear-gradient(rgba(15,118,110,.045) 1px, transparent 1px),
    linear-gradient(90deg, rgba(15,118,110,.045) 1px, transparent 1px);
  background-size:auto, 48px 48px, 48px 48px;
}}
header[data-testid="stHeader"] {{ background:transparent; }}
#MainMenu, footer {{ visibility:hidden; }}
.block-container {{ padding-top:1.2rem; max-width:1250px; }}

/* top bar */
.topbar {{ display:flex; align-items:center; gap:12px; padding:10px 0 14px; border-bottom:1px solid var(--line); margin-bottom:26px; }}
.logo {{ width:36px; height:36px; border-radius:10px; background:var(--teal); display:flex; align-items:center; justify-content:center; }}
.brand-main {{ font-weight:800; letter-spacing:.14em; font-size:.95rem; }}
.brand-sub {{ font-weight:500; letter-spacing:.14em; font-size:.95rem; color:var(--muted); margin-left:6px; }}
.clock {{ margin-left:auto; color:var(--muted); font-size:.85rem; font-weight:500; }}

.eyebrow {{ color:var(--teal); font-weight:800; font-size:.72rem; letter-spacing:.2em; text-transform:uppercase; }}
.h1 {{ font-size:2.5rem; font-weight:800; letter-spacing:-.02em; line-height:1.1; margin:.35rem 0 .55rem; }}
.sub {{ color:var(--muted); font-size:1rem; margin-bottom:1.1rem; }}

/* pill navigation (any radio whose key starts with pill_) */
[class*="st-key-pill_"] div[role="radiogroup"] {{
  background:#fff; border:1px solid var(--line); border-radius:999px; padding:4px; gap:2px;
  display:inline-flex; flex-wrap:wrap; box-shadow:0 6px 18px rgba(15,60,50,.08); }}
[class*="st-key-pill_"] label {{ border-radius:999px; padding:6px 18px; margin:0; cursor:pointer; }}
[class*="st-key-pill_"] label > div:first-child {{ display:none; }}
[class*="st-key-pill_"] label p {{ font-weight:600; font-size:.92rem; color:var(--ink); margin:0; }}
[class*="st-key-pill_"] label:has(input:checked) {{ background:var(--teal); }}
[class*="st-key-pill_"] label:has(input:checked) p {{ color:#fff; font-weight:700; }}

/* inputs */
.stTextInput input, .stSelectbox div[data-baseweb="select"] > div, .stTextArea textarea {{
  border-radius:12px !important; border:1px solid #BFE0D9 !important; background:rgba(231,245,242,.55) !important; }}
.stTextInput input:focus {{ border-color:var(--teal) !important; box-shadow:0 0 0 2px rgba(15,118,110,.18) !important; }}
[data-testid="stForm"] {{ background:#fff; border:1px solid var(--line); border-radius:18px; padding:22px; box-shadow:0 8px 24px rgba(15,60,50,.06); }}

/* buttons */
.stButton > button, .stDownloadButton > button, [data-testid="stFormSubmitButton"] > button {{
  border-radius:12px; font-weight:700; border:1px solid var(--line); }}
.stButton > button[kind="primary"], [data-testid="stFormSubmitButton"] > button[kind="primary"],
[data-testid="stBaseButton-primary"], [data-testid="stBaseButton-primaryFormSubmit"] {{
  background:var(--teal) !important; border-color:var(--teal) !important; color:#fff !important; }}
.stButton > button[kind="primary"]:hover, [data-testid="stBaseButton-primary"]:hover,
[data-testid="stBaseButton-primaryFormSubmit"]:hover {{ background:var(--teal-d) !important; }}
.stDownloadButton > button {{ background:#fff; color:var(--teal-d); }}

/* stat cards */
.grid5 {{ display:grid; grid-template-columns:repeat(5, minmax(0,1fr)); gap:16px; margin:14px 0 22px; }}
@media (max-width:1000px) {{ .grid5 {{ grid-template-columns:repeat(2, minmax(0,1fr)); }} }}
.grid5.one {{ grid-template-columns:1fr; margin:0 0 22px; }}
.card {{ position:relative; overflow:hidden; background:#fff; border:1px solid var(--line); border-radius:18px;
  padding:18px 18px 16px; box-shadow:0 8px 22px rgba(15,60,50,.06); }}
.card .blob {{ position:absolute; right:-26px; top:-26px; width:92px; height:92px; border-radius:50%; }}
.card .val {{ font-size:2rem; font-weight:800; margin-top:10px; letter-spacing:-.02em; }}
.card .lbl {{ color:var(--muted); font-size:.85rem; font-weight:600; }}
.badge {{ display:inline-block; padding:3px 12px; border-radius:999px; font-weight:700; font-size:.8rem; }}
.sec-title {{ font-weight:800; font-size:1.15rem; margin:.4rem 0 .2rem; }}
.note {{ color:var(--muted); font-size:.85rem; }}
[data-testid="stImage"] img {{ border-radius:12px; border:1px solid var(--line); }}
</style>
"""

ICONS = {
    "calendar": '<rect x="3" y="4" width="18" height="18" rx="2"/><path d="M16 2v4M8 2v4M3 10h18"/>',
    "check": '<circle cx="12" cy="12" r="9"/><path d="M8 12l3 3 5-6"/>',
    "alert": '<path d="M12 3l10 18H2z"/><path d="M12 10v5M12 18h.01"/>',
    "clock": '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
    "user": '<circle cx="12" cy="8" r="4"/><path d="M4 21c0-4 4-6 8-6s8 2 8 6"/>',
    "building": '<rect x="5" y="3" width="14" height="18" rx="1"/><path d="M9 7h2M13 7h2M9 11h2M13 11h2M9 15h2M13 15h2"/>',
    "inbox": '<path d="M22 12h-6l-2 3h-4l-2-3H2"/><path d="M5 5h14l3 7v7H2v-7z"/>',
    "shield": '<path d="M12 3l8 3v6c0 5-3.5 8-8 9-4.5-1-8-4-8-9V6z"/><path d="M12 8v5M12 16h.01"/>',
    "hourglass": '<path d="M6 2h12M6 22h12"/><path d="M7 2c0 6 5 6 5 10s-5 4-5 10M17 2c0 6-5 6-5 10s5 4 5 10"/>',
}


def svg(name, color, size=22):
    return (f'<svg viewBox="0 0 24 24" width="{size}" height="{size}" fill="none" stroke="{color}" '
            f'stroke-width="2" stroke-linecap="round" stroke-linejoin="round">{ICONS[name]}</svg>')


def cards(items):
    """items: list of (icon, value, label, color)"""
    html = '<div class="grid5">'
    for icon, value, label, color in items:
        html += (f'<div class="card"><span class="blob" style="background:{color}1F"></span>{svg(icon, color)}'
                 f'<div class="val">{value}</div><div class="lbl">{label}</div></div>')
    return html + "</div>"


def badge(status):
    c = STATUS_COLOR.get(status, SLATE)
    return f'<span class="badge" style="background:{c}1A;color:{c}">{status}</span>'


def header(eyebrow, title, sub):
    now = datetime.now(TZ)
    st.markdown(
        f'''<div class="topbar"><div class="logo">{svg("shield", "#fff", 20)}</div>
        <div><span class="brand-main">DNFBP</span><span class="brand-sub">RISK MANAGER</span></div>
        <div class="clock">{now.strftime("%a, %d %b %Y  %H:%M")} PKT</div></div>
        <div class="eyebrow">{eyebrow}</div><div class="h1">{title}</div><div class="sub">{sub}</div>''',
        unsafe_allow_html=True)


# ----------------------------------------------------------------------------
# Page: Screening
# ----------------------------------------------------------------------------
def page_screening():
    left, right = st.columns([3, 2])
    with right:
        pass
    ctype_label = st.radio("Client type", [TYPE_PERSON, TYPE_ENTITY], horizontal=True,
                           key="pill_ctype", label_visibility="collapsed")
    ctype = "person" if ctype_label == TYPE_PERSON else "entity"
    id_kind = id_label(ctype)

    with st.form("screen"):
        c1, c2 = st.columns(2)
        client = c1.text_input("Person name" if ctype == "person" else "Entity / Company name",
                               placeholder="Full name as on CNIC" if ctype == "person" else "Registered company name")
        ident = c2.text_input(f"{id_kind} Number", placeholder="e.g. 42201-0000000-0" if ctype == "person" else "e.g. 1234567-8")
        officer = c1.text_input("Screening officer name (optional)")

        st.markdown(f"**Search mode for each website** - section used: **{label_of(ctype)}**")
        cfg = {}
        cols = st.columns(len(SOURCES))
        for col, s in zip(cols, SOURCES):
            with col:
                use = st.checkbox(f"Use: {s['title']}", value=True, key=f"use_{s['key']}")
                mode = st.selectbox("Search by", MODES, index=MODES.index(s["default_mode"]), key=f"mode_{s['key']}")
                if not s["has_id"][ctype]:
                    st.caption(f"ℹ️ No {id_kind} field in this site's {label_of(ctype)} section - name search only.")
                cfg[s["key"]] = (use, mode)
        run = st.form_submit_button("🔍 Run Screening", type="primary")

    st.markdown('<div class="sec-title">4th source - PRAL DNFBP app screenshot</div>', unsafe_allow_html=True)
    st.markdown('<div class="note">Search the client in the PRAL DNFBP app on your phone, then upload the screenshot here.</div>',
                unsafe_allow_html=True)
    app_shot = st.file_uploader("Upload app screenshot (PNG/JPG)", type=["png", "jpg", "jpeg"])

    manual = {}
    with st.expander("Website blocked from the server? Upload your own screenshot instead"):
        st.caption("Search the site yourself in your browser, then upload the screenshot. "
                   "If you upload one, the app will not try to open that site automatically.")
        for s in SOURCES:
            manual[s["key"]] = st.file_uploader(f"Manual screenshot for {s['title']}",
                                                type=["png", "jpg", "jpeg"], key=f"man_{s['key']}")

    if run:
        client, ident = client.strip(), ident.strip()
        active = [(s, cfg[s["key"]][1]) for s in SOURCES if cfg[s["key"]][0] or manual.get(s["key"])]
        needs_id = any(m in (MODE_ID, MODE_BOTH) and s["has_id"][ctype]
                       for s, m in active if not manual.get(s["key"]))
        if not client:
            st.error("Please enter the client name (it is shown on the report).")
            st.stop()
        if needs_id and not ident:
            st.error(f"A selected website is set to search by {id_kind} - please enter the number.")
            st.stop()

        ready = ensure_browser()
        if ready is not True:
            st.error(ready)
            st.stop()

        now = datetime.now(TZ)
        results = []
        prog = st.progress(0.0, text="Starting...")
        sec_tag = f"[{label_of(ctype)} section]"

        for i, (s, mode) in enumerate(active):
            prog.progress(i / (len(active) + 1), text=f"Screening {s['title']} ({label_of(ctype)}) ...")
            man = manual.get(s["key"])
            if man:
                shots, note = [(Image.open(man), "Manual upload")], "Screenshot uploaded manually by officer"
                used_mode = "Manual upload"
            else:
                shots, note, eff = screenshot_site(s, client, ident, mode, ctype)
                used_mode = SHORT_MODE.get(eff, eff)
            blocked = "BLOCKED" in note
            if shots:
                stamped = [stamp(img, [
                    f"Client: {client}   |   Type: {label_of(ctype)}   |   {id_kind}: {ident or 'N/A'}   |   Searched by: {label}",
                    f"{now.strftime('%d-%b-%Y %H:%M:%S')} PKT   |   {s['url']}"]) for img, label in shots]
                image, status = stack(stamped), (STATUS_OPTIONS[3] if blocked else STATUS_OPTIONS[4])
            else:
                image, status = placeholder(f"{s['title']}\n\n{note}"), STATUS_OPTIONS[3]
            results.append({"title": f"{s['title']} {sec_tag}", "image": image, "note": note,
                            "status": status, "mode": used_mode})

        prog.progress(0.95, text="Adding app screenshot...")
        if app_shot:
            aimg = stamp(Image.open(app_shot), [
                f"Client: {client}   |   Type: {label_of(ctype)}   |   {id_kind}: {ident or 'N/A'}",
                f"{now.strftime('%d-%b-%Y %H:%M:%S')} PKT   |   PRAL DNFBP App"])
            results.append({"title": APP_TITLE, "image": aimg, "note": "Uploaded by officer",
                            "status": STATUS_OPTIONS[4], "mode": "Manual (app)"})
        else:
            results.append({"title": APP_TITLE, "image": placeholder("PRAL DNFBP app screenshot not uploaded"),
                            "note": "Not uploaded", "status": STATUS_OPTIONS[3], "mode": "Manual (app)"})
        prog.progress(1.0, text="Done")

        rec_id = insert_screening(now, client, ctype, ident, officer, results)  # counted on dashboard immediately
        st.session_state["data"] = dict(client=client, ident=ident, kind=id_kind, ctype=ctype,
                                        officer=officer, now=now, results=results, rec_id=rec_id)

    if "data" in st.session_state:
        D = st.session_state["data"]
        st.markdown('<div class="sec-title" style="margin-top:1.4rem">Review results</div>', unsafe_allow_html=True)
        st.markdown('<div class="note">Check each screenshot (and that the right Person/Entity section was used), '
                    'set the result status, then save the final result to records.</div>', unsafe_allow_html=True)

        cols = st.columns(2)
        for i, r in enumerate(D["results"]):
            with cols[i % 2]:
                with st.container(border=True):
                    st.markdown(f"**{r['title']}**  \nSearched by: *{r['mode']}*")
                    st.image(r["image"], use_container_width=True)
                    st.caption(r["note"])
                    r["status"] = st.selectbox("Result", STATUS_OPTIONS,
                                               index=STATUS_OPTIONS.index(r["status"]), key=f"st{i}")
                    st.markdown(badge(r["status"]), unsafe_allow_html=True)

        page = build_report(D["client"], D["ident"], D["kind"], D["ctype"], D["officer"], D["now"], D["results"])
        st.markdown('<div class="sec-title" style="margin-top:1rem">One-page report</div>', unsafe_allow_html=True)
        st.image(page, use_container_width=True)

        stamp_name = D["now"].strftime("%Y%m%d_%H%M%S")
        safe = "".join(ch if ch.isalnum() else "_" for ch in D["client"])[:40]
        png_buf, pdf_buf = io.BytesIO(), io.BytesIO()
        page.save(png_buf, "PNG")
        page.save(pdf_buf, "PDF", resolution=150)

        if any(r["status"] in ("Pending review", "Source unavailable") for r in D["results"]):
            st.warning("Some sources are still 'Pending review' or 'Source unavailable'. "
                       "Screening is not complete until every source has a checked result.")

        d1, d2, d3 = st.columns(3)
        if d1.button("💾 Save final result to records", type="primary"):
            update_screening(D["rec_id"], D["results"], pdf_buf.getvalue())
            st.success("Saved. This screening and its PDF report are now in Records and on the Dashboard.")
        d2.download_button("⬇️ Download PNG (record)", png_buf.getvalue(),
                           f"screening_{safe}_{stamp_name}.png", "image/png")
        d3.download_button("⬇️ Download PDF (print / audit)", pdf_buf.getvalue(),
                           f"screening_{safe}_{stamp_name}.pdf", "application/pdf")


# ----------------------------------------------------------------------------
# Page: Dashboard
# ----------------------------------------------------------------------------
def pivot_counts(df, col):
    pv = df.pivot_table(index=col, columns="overall", values="id", aggfunc="count", fill_value=0)
    for c in OUTCOMES:
        if c not in pv.columns:
            pv[c] = 0
    return pv[OUTCOMES]


def page_dashboard():
    df_all = load_df()
    now = datetime.now(TZ).replace(tzinfo=None)

    rng = st.radio("Range", ["7 days", "30 days", "90 days", "All time"], index=1, horizontal=True,
                   key="pill_range", label_visibility="collapsed")
    days = {"7 days": 7, "30 days": 30, "90 days": 90, "All time": None}[rng]

    if df_all.empty:
        st.info("No screenings recorded yet. Run a screening and it will appear here.")
        return

    today_s, month_s, year_s = now.strftime("%Y-%m-%d"), now.strftime("%Y-%m"), now.strftime("%Y")
    st.markdown('<div class="sec-title">Screened - by period</div>', unsafe_allow_html=True)
    st.markdown(cards([
        ("calendar", int((df_all["day"] == today_s).sum()), "Today", TEAL),
        ("calendar", int((df_all["month"] == month_s).sum()), f"This month ({now.strftime('%b %Y')})", BLUE),
        ("calendar", int((df_all["year"] == year_s).sum()), f"This year ({year_s})", PURPLE),
        ("inbox", len(df_all), "All time", TEAL_DARK),
        ("clock", int(df_all["created_dt"].ge(now - timedelta(days=days)).sum()) if days else len(df_all),
         f"Selected range ({rng})", SLATE),
    ]), unsafe_allow_html=True)

    df = df_all if days is None else df_all[df_all["created_dt"] >= now - timedelta(days=days)]

    st.markdown(f'<div class="sec-title">Outcomes - {rng}</div>', unsafe_allow_html=True)
    cnt = df["overall"].value_counts()
    st.markdown(cards([
        ("inbox", len(df), "Screened", TEAL),
        ("check", int(cnt.get("Clear", 0)), "Clear (no match)", GREEN),
        ("alert", int(cnt.get("Possible match", 0)), "Possible matches", AMBER),
        ("shield", int(cnt.get("Confirmed match", 0)), "Confirmed matches", RED),
        ("hourglass", int(cnt.get("Incomplete", 0)), "Incomplete / pending", SLATE),
    ]), unsafe_allow_html=True)

    t1, t2 = st.columns(2)
    t1.markdown(cards([("user", int((df["ctype"] == "person").sum()), "Persons screened", PURPLE)]).replace("grid5", "grid5 one"),
                unsafe_allow_html=True)
    t2.markdown(cards([("building", int((df["ctype"] == "entity").sum()), "Entities screened", BLUE)]).replace("grid5", "grid5 one"),
                unsafe_allow_html=True)

    st.markdown('<div class="sec-title">Screening trend</div>', unsafe_allow_html=True)
    grp = st.radio("Group", ["Daily", "Monthly", "Yearly"], horizontal=True, key="pill_group",
                   label_visibility="collapsed")
    colors = [OUTCOME_COLOR[o] for o in OUTCOMES]

    if grp == "Daily":
        src_df, col = df, "day"
        st.caption(f"Daily counts for the selected range ({rng}).")
    elif grp == "Monthly":
        src_df, col = df_all, "month"
        st.caption("Monthly counts - all time.")
    else:
        src_df, col = df_all, "year"
        st.caption("Yearly counts - all time.")

    if src_df.empty:
        st.info("No data in this range.")
    else:
        pv = pivot_counts(src_df, col)
        if grp == "Daily" and days:
            idx = [(now - timedelta(days=d)).strftime("%Y-%m-%d") for d in range(days - 1, -1, -1)]
            pv = pv.reindex(idx, fill_value=0)
        pv = pv.sort_index()
        st.bar_chart(pv, color=colors, stack=True, height=330)

        table = pv.copy()
        table["Total"] = table.sum(axis=1)
        table = table.sort_index(ascending=False)
        table.index.name = {"Daily": "Date", "Monthly": "Month", "Yearly": "Year"}[grp]
        with st.expander(f"{grp} table"):
            st.dataframe(table, use_container_width=True)
            st.download_button("⬇️ Download table (CSV)", table.to_csv().encode(),
                               f"screenings_{grp.lower()}.csv", "text/csv")

    st.markdown('<div class="sec-title" style="margin-top:1rem">Latest screenings</div>', unsafe_allow_html=True)
    latest = df.head(8).copy()
    latest["Outcome"] = latest["overall"].map(lambda o: f"{OUTCOME_DOT.get(o, '')} {o}")
    latest["Type"] = latest["ctype"].str.title()
    st.dataframe(latest[["created", "client", "Type", "ident", "officer", "Outcome"]].rename(
        columns={"created": "Date / time", "client": "Client", "ident": "CNIC / NTN", "officer": "Officer"}),
        use_container_width=True, hide_index=True)


# ----------------------------------------------------------------------------
# Page: Records
# ----------------------------------------------------------------------------
def page_records():
    df = load_df()
    c1, c2, c3 = st.columns([3, 1.4, 1.4])
    q = c1.text_input("Search", placeholder="Client name, CNIC/NTN, officer…", label_visibility="collapsed")
    out_f = c2.selectbox("Outcome", ["Any outcome"] + OUTCOMES, label_visibility="collapsed")
    type_f = c3.selectbox("Type", ["Any type", "Person", "Entity"], label_visibility="collapsed")

    if df.empty:
        st.info("No records yet.")
    else:
        v = df.copy()
        if q.strip():
            ql = q.strip().lower()
            v = v[v.apply(lambda r: ql in f"{r['client']} {r['ident']} {r['officer']}".lower(), axis=1)]
        if out_f != "Any outcome":
            v = v[v["overall"] == out_f]
        if type_f != "Any type":
            v = v[v["ctype"] == type_f.lower()]

        show = v.copy()
        show["Outcome"] = show["overall"].map(lambda o: f"{OUTCOME_DOT.get(o, '')} {o}")
        show["Type"] = show["ctype"].str.title()
        show["Report"] = show["has_pdf"].map(lambda x: "✅ saved" if x else "—")
        st.dataframe(show[["id", "created", "client", "Type", "ident", "officer", "Outcome", "Report"]].rename(
            columns={"id": "ID", "created": "Date / time", "client": "Client", "ident": "CNIC / NTN", "officer": "Officer"}),
            use_container_width=True, hide_index=True)
        st.caption(f"{len(v)} of {len(df)} records")

        if len(v):
            st.markdown('<div class="sec-title">Download a saved report</div>', unsafe_allow_html=True)
            opts = {f"#{r.id} - {r.client} - {r.created}": int(r.id) for r in v.itertuples()}
            pick = st.selectbox("Record", list(opts.keys()), label_visibility="collapsed")
            pdf = get_pdf(opts[pick])
            if pdf:
                st.download_button("⬇️ Download PDF report", pdf, f"screening_record_{opts[pick]}.pdf", "application/pdf")
            else:
                st.info("No report saved for this record. Open it on the Screening page and click "
                        "'Save final result to records' to keep the PDF.")

    with st.expander("Backup / restore records"):
        st.caption("Streamlit Cloud can erase saved files when the app restarts or is redeployed. "
                   "Download a backup regularly. (The CSV holds the log only, not the PDF reports.)")
        if not df.empty:
            st.download_button("⬇️ Download backup (CSV)",
                               df[["created", "client", "ctype", "ident", "officer", "overall", "detail"]].to_csv(index=False).encode(),
                               "screenings_backup.csv", "text/csv")
        up = st.file_uploader("Restore from backup CSV", type=["csv"])
        if up is not None and st.button("Restore now"):
            n, err = restore_csv(up)
            st.error(err) if err else st.success(f"Restored {n} new record(s).")


# ----------------------------------------------------------------------------
# App shell
# ----------------------------------------------------------------------------
st.set_page_config(page_title="DNFBP Risk Manager", page_icon="🛡️", layout="wide")
st.markdown(CSS, unsafe_allow_html=True)

PAGES = {
    "Screening": ("COMPLIANCE SCREENING · DNFBP", "Sanctions Screening — Hotline",
                  "Screen a person or entity against FIC SA, NACTA, SECDIV (UNSC) and the PRAL DNFBP app."),
    "Dashboard": ("SCREENING ANALYTICS", "Screening Dashboard",
                  "How many clients have been screened - by day, month and year. Counts are as of now."),
    "Records": ("AUDIT TRAIL", "Screening Records",
                "Every screening with its outcome. Re-download saved one-page PDF reports for audit."),
}

nav_col_l, nav_col_r = st.columns([1, 1])
with nav_col_r:
    page_name = st.radio("Navigation", list(PAGES.keys()), horizontal=True, key="pill_nav",
                         label_visibility="collapsed")
header(*PAGES[page_name])

if page_name == "Screening":
    page_screening()
elif page_name == "Dashboard":
    page_dashboard()
else:
    page_records()

st.markdown('<div class="note" style="margin-top:2rem">Automated screenshots are supporting evidence only. '
            'Sites may use captchas or change layout; always verify results and follow your AML/CFT procedures. '
            'Keep client data confidential.</div>', unsafe_allow_html=True)
