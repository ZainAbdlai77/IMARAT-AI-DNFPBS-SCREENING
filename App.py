"""
DNFBP Risk Manager - Sanctions / Compliance Screening Assistant  (v4)
---------------------------------------------------------------------
* Client type:  Person (CNIC)  or  Entity (NTN)  ->  the app clicks the matching
  Person / Entity section on each website before searching.
* Per-website search mode: Name only | CNIC/NTN only | Both
* Blocked sites are detected (never recorded as "No match").
* Manual screenshot upload for any site / the PRAL DNFBP app.
* One-page report (PNG + PDF) with Pakistan system date/time.

Sources
  1. FIC South Africa TFS   https://tfs.fic.gov.za/Pages/Search   (tabs: Search Person / Search Entity)
  2. NACTA                  https://nfs.nacta.gov.pk/
  3. SECDIV UNSC list       https://secdiv.gov.pk/unsc_sanctions_list (tabs: Sanctioned Persons / Entities)
  4. PRAL DNFBP app         (screenshot uploaded manually)
"""

import io
import re
import subprocess
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

import streamlit as st
from PIL import Image, ImageDraw, ImageFont

TZ = ZoneInfo("Asia/Karachi")

MODE_NAME = "Name only"
MODE_ID = "CNIC / NTN only"
MODE_BOTH = "Both (Name + CNIC/NTN)"
MODES = [MODE_NAME, MODE_ID, MODE_BOTH]
SHORT_MODE = {MODE_NAME: "Name", MODE_ID: "CNIC/NTN", MODE_BOTH: "Name + CNIC/NTN"}

TYPE_PERSON = "Person (Individual) - CNIC"
TYPE_ENTITY = "Entity (Company / Firm / Organisation) - NTN"

# has_id: does that site's Person / Entity section have an ID-number field to search?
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


def stamp(img, lines):
    img = img.convert("RGB")
    f = font(max(14, img.width // 70))
    pad = 8
    line_h = getattr(f, "size", 12) + 6
    banner_h = pad * 2 + line_h * len(lines)
    out = Image.new("RGB", (img.width, img.height + banner_h), "white")
    d = ImageDraw.Draw(out)
    d.rectangle([0, 0, img.width, banner_h], fill=(235, 240, 250))
    y = pad
    for ln in lines:
        d.text((pad, y), ln, fill=(20, 20, 60), font=f)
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

# Section switches: matches "Person", "Search Person", "UNSC Sanctioned Persons", "Individuals" ...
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
    """Full page (cropped to 2000px height) so results below the form are visible."""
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
    """Click the Person / Entity tab, link, button, radio or dropdown option. Returns True if done."""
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
    try:  # dropdown <select> with Person/Entity options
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
    """If the section has no ID field, an ID search is impossible -> search by name only."""
    if mode in (MODE_ID, MODE_BOTH) and not src["has_id"][ctype]:
        return MODE_NAME, (f"{id_label(ctype)} search is not available in this site's "
                           f"{label_of(ctype)} section - searched by name only.")
    return mode, ""


def run_pass(page, src, ctype, fields, timeout_ms):
    """Open site, switch to Person/Entity section, fill field(s), search. Returns (img|None, note)."""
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
    """For list pages (SECDIV): open Persons/Entities tab, search the table, screenshot."""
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
    """Returns (list of (PIL image, label), note, effective_mode)."""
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
# Report
# ----------------------------------------------------------------------------
def build_report(client, ident, kind, ctype, officer, now, items):
    W, H = 1240, 1754
    page = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(page)

    d.rectangle([0, 0, W, 190], fill=(20, 40, 90))
    d.text((40, 20), "DNFBP SANCTIONS / TFS SCREENING REPORT", fill="white", font=font(38))
    d.text((40, 80), f"Client / Entity: {client}", fill="white", font=font(26))
    d.text((40, 115), f"Client type: {label_of(ctype)}   |   {kind}: {ident or 'N/A'}", fill="white", font=font(26))
    d.text((40, 150), f"Screened on: {now.strftime('%d-%b-%Y  %H:%M:%S')} (PKT)   |   Officer: {officer or 'N/A'}",
           fill=(200, 215, 255), font=font(20))

    margin, gap = 30, 20
    cell_w = (W - 2 * margin - gap) // 2
    cell_h = 600
    top = 215
    for i, it in enumerate(items):
        r, c = divmod(i, 2)
        x = margin + c * (cell_w + gap)
        y = top + r * (cell_h + 90 + gap)
        d.text((x, y), it["title"], fill=(20, 40, 90), font=font(17))
        thumb = it["image"].copy()
        thumb.thumbnail((cell_w, cell_h))
        d.rectangle([x - 1, y + 29, x + cell_w, y + 30 + cell_h], outline=(150, 150, 150))
        page.paste(thumb, (x, y + 30))
        color = (0, 120, 0) if it["status"].startswith("No match") else (190, 0, 0)
        d.text((x, y + 38 + cell_h), f"Result: {it['status']}", fill=color, font=font(20))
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
# UI
# ----------------------------------------------------------------------------
st.set_page_config(page_title="DNFBP Risk Manager", page_icon="🛡️", layout="wide")
st.title("🛡️ DNFBP Risk Manager - Sanctions Screening")
st.caption("Pick Person or Entity: the app opens the matching section on each website. "
           "Choose per website whether to search by Name, CNIC/NTN, or Both.")

ctype_label = st.radio("Client type", [TYPE_PERSON, TYPE_ENTITY], horizontal=True)
ctype = "person" if ctype_label == TYPE_PERSON else "entity"
id_kind = id_label(ctype)

with st.form("screen"):
    c1, c2 = st.columns(2)
    client = c1.text_input("Person name" if ctype == "person" else "Entity / Company name")
    ident = c2.text_input(f"{id_kind} Number")
    officer = c1.text_input("Screening officer name (optional)")

    st.markdown(f"**Search mode for each website** (section used: **{label_of(ctype)}**)")
    cfg = {}
    cols = st.columns(len(SOURCES))
    for col, s in zip(cols, SOURCES):
        with col:
            use = st.checkbox(f"Use: {s['title']}", value=True, key=f"use_{s['key']}")
            mode = st.selectbox("Search by", MODES, index=MODES.index(s["default_mode"]),
                                key=f"mode_{s['key']}")
            if not s["has_id"][ctype]:
                st.caption(f"ℹ️ No {id_kind} field in this site's {label_of(ctype)} section - will search by name.")
            cfg[s["key"]] = (use, mode)
    run = st.form_submit_button("🔍 Run Screening", type="primary")

st.subheader("4th source - PRAL DNFBP app screenshot")
st.write("Search the client in the PRAL DNFBP app on your phone, then upload the screenshot here.")
app_shot = st.file_uploader("Upload app screenshot (PNG/JPG)", type=["png", "jpg", "jpeg"])

manual = {}
with st.expander("If a website is blocked from the server: upload your own screenshot for it instead"):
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
            shots, note, eff = [(Image.open(man), "Manual upload")], "Screenshot uploaded manually by officer", "Manual upload"
            used_mode = "Manual upload"
        else:
            shots, note, eff = screenshot_site(s, client, ident, mode, ctype)
            used_mode = SHORT_MODE.get(eff, eff)
        blocked = "BLOCKED" in note
        if shots:
            stamped = []
            for img, label in shots:
                stamped.append(stamp(img, [
                    f"Client: {client}   |   Type: {label_of(ctype)}   |   {id_kind}: {ident or 'N/A'}   |   Searched by: {label}",
                    f"{now.strftime('%d-%b-%Y %H:%M:%S')} PKT   |   {s['url']}",
                ]))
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

    st.session_state["data"] = dict(client=client, ident=ident, kind=id_kind, ctype=ctype,
                                    officer=officer, now=now, results=results)

if "data" in st.session_state:
    D = st.session_state["data"]
    st.divider()
    st.subheader("Review results")
    st.info("Check each screenshot (and that the right Person/Entity section was used), "
            "then set the result status. The report uses your selection.")

    cols = st.columns(2)
    for i, r in enumerate(D["results"]):
        with cols[i % 2]:
            st.markdown(f"**{r['title']}**  \nSearched by: *{r['mode']}*")
            st.image(r["image"], use_container_width=True)
            st.caption(r["note"])
            r["status"] = st.selectbox("Result", STATUS_OPTIONS,
                                       index=STATUS_OPTIONS.index(r["status"]), key=f"st{i}")

    page = build_report(D["client"], D["ident"], D["kind"], D["ctype"], D["officer"], D["now"], D["results"])
    st.subheader("One-page report")
    st.image(page, use_container_width=True)

    stamp_name = D["now"].strftime("%Y%m%d_%H%M%S")
    safe = "".join(ch if ch.isalnum() else "_" for ch in D["client"])[:40]
    png_buf, pdf_buf = io.BytesIO(), io.BytesIO()
    page.save(png_buf, "PNG")
    page.save(pdf_buf, "PDF", resolution=150)

    if any(r["status"] in ("Pending review", "Source unavailable") for r in D["results"]):
        st.warning("Some sources are still 'Pending review' or 'Source unavailable'. "
                   "Screening is not complete until every source has a checked result.")

    d1, d2 = st.columns(2)
    d1.download_button("⬇️ Download PNG (record)", png_buf.getvalue(),
                       f"screening_{safe}_{stamp_name}.png", "image/png")
    d2.download_button("⬇️ Download PDF (print / audit)", pdf_buf.getvalue(),
                       f"screening_{safe}_{stamp_name}.pdf", "application/pdf")

st.divider()
st.caption("Automated screenshots are supporting evidence only. Sites may use captchas or change layout; "
           "always verify results and follow your AML/CFT procedures. Keep client data confidential.")
