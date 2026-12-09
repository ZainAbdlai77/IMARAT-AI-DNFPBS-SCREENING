"""
DNFBP Risk Manager - Sanctions / Compliance Screening Assistant  (v2)
---------------------------------------------------------------------
Per-website search mode:  Name only | CNIC/NTN only | Both

  1. FIC South Africa TFS      https://tfs.fic.gov.za/Pages/Search
  2. NACTA (Pakistan)          https://nfs.nacta.gov.pk/
  3. SECDIV UNSC list          https://secdiv.gov.pk/unsc_sanctions_list
  4. PRAL DNFBP mobile app     (screenshot uploaded manually)

Output: one-page report (PNG + PDF) with all screenshots, client name,
CNIC/NTN and system date/time (Asia/Karachi) for audit records.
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

# default_mode = what each site is set to at start (changeable in the UI)
SOURCES = [
    {"key": "fic", "title": "1. FIC South Africa - TFS Search",
     "url": "https://tfs.fic.gov.za/Pages/Search", "search": True, "default_mode": MODE_BOTH},
    {"key": "nacta", "title": "2. NACTA - National Foreign Sanctions (NFS)",
     "url": "https://nfs.nacta.gov.pk/", "search": True, "default_mode": MODE_ID},
    {"key": "secdiv", "title": "3. SECDIV - UNSC Sanctions List",
     "url": "https://secdiv.gov.pk/unsc_sanctions_list", "search": False, "default_mode": MODE_NAME},
]
APP_TITLE = "4. PRAL DNFBP Mobile App (manual screenshot)"
STATUS_OPTIONS = ["No match found", "Possible match - needs review",
                  "Confirmed match - ESCALATE", "Source unavailable"]


# ----------------------------------------------------------------------------
# Browser setup (installs Chromium once on Streamlit Cloud)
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
    """Audit banner (client, ID, query, URL, timestamp) above a screenshot."""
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
# Web search logic (Playwright)
# ----------------------------------------------------------------------------
ID_RE = re.compile(r"cnic|\bnic\b|ntn|passport|identity|national.?id|\bid\b|id.?(no|num)|registration|number|computerized", re.I)
NAME_RE = re.compile(r"name|entity|individual|person|title|keyword|search", re.I)
BTN_RE = re.compile(r"search|submit|find|check|screen|go\b", re.I)


def find_boxes(page):
    """Return visible text-like inputs with a guessed kind: name / id / combo / unknown."""
    loc = page.locator("input:visible")
    boxes = []
    for i in range(min(loc.count(), 20)):
        el = loc.nth(i)
        t = (el.get_attribute("type") or "text").lower()
        if t not in ("text", "search", "number", "tel", "email", ""):
            continue
        hint = " ".join(filter(None, [el.get_attribute(a) for a in
                                      ("placeholder", "name", "id", "aria-label", "title")]))
        try:
            hint += " " + el.evaluate(
                "e => (e.labels && e.labels.length ? e.labels[0].innerText : '')")
        except Exception:
            pass
        is_id, is_name = bool(ID_RE.search(hint)), bool(NAME_RE.search(hint))
        kind = "combo" if (is_id and is_name) else "id" if is_id else "name" if is_name else "unknown"
        boxes.append({"el": el, "kind": kind, "hint": hint.strip()})
    return boxes


def pick_boxes(boxes):
    """Choose the name box and the id box (may be None)."""
    name_box = next((b for b in boxes if b["kind"] in ("name",)), None)
    id_box = next((b for b in boxes if b["kind"] == "id"), None)
    if name_box is None:
        name_box = next((b for b in boxes if b["kind"] in ("combo", "unknown") and b is not id_box), None)
    if id_box is None:
        id_box = next((b for b in boxes if b["kind"] in ("combo", "unknown") and b is not name_box), None)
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


def settle(page):
    try:
        page.wait_for_load_state("networkidle", timeout=15000)
    except Exception:
        pass
    page.wait_for_timeout(2500)


def run_pass(page, url, fields, timeout_ms):
    """Load page and search once. fields = [("name", text)] / [("id", text)] / both.
    Returns (PIL image | None, note)."""
    page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
    try:
        page.wait_for_load_state("networkidle", timeout=15000)
    except Exception:
        pass

    boxes = find_boxes(page)
    if not boxes:
        return None, "No search box detected on page."
    name_box, id_box = pick_boxes(boxes)
    kinds = [k for k, _ in fields]

    if len(fields) == 2:  # both in the same form
        if not name_box or not id_box or name_box["el"] == id_box["el"]:
            return None, "Page has no separate Name and ID boxes."
        name_box["el"].fill(dict(fields)["name"])
        id_box["el"].fill(dict(fields)["id"])
        submit(page, id_box["el"])
        note = f"Both fields filled (name box: '{name_box['hint']}', id box: '{id_box['hint']}')."
    else:
        kind, value = fields[0]
        box = (name_box if kind == "name" else id_box) or boxes[0]
        box["el"].fill(value)
        submit(page, box["el"])
        note = f"Searched by {'Name' if kind == 'name' else 'CNIC/NTN'} in box '{box['hint'] or 'first input'}'."
    settle(page)
    img = Image.open(io.BytesIO(page.screenshot(full_page=False)))
    return img, note


def screenshot_site(src, name, ident, mode, timeout_ms=45000):
    """Returns (list of (PIL image, banner_label), note)."""
    from playwright.sync_api import sync_playwright

    url = src["url"]
    shots, notes = [], []
    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--no-sandbox", "--disable-dev-shm-usage"])
        ctx = browser.new_context(viewport={"width": 1366, "height": 900}, ignore_https_errors=True)
        page = ctx.new_page()
        try:
            if not src["search"]:
                # Listing page: capture it and scan text for name / id
                page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
                settle(page)
                body = page.inner_text("body").lower()
                found = []
                if mode in (MODE_NAME, MODE_BOTH):
                    toks = [t for t in name.lower().split() if len(t) > 2]
                    found += [f"name:'{t}'" for t in toks if t in body]
                if mode in (MODE_ID, MODE_BOTH) and ident:
                    digits = re.sub(r"\D", "", ident)
                    if ident.lower() in body or (digits and digits in re.sub(r"\D", "", body)):
                        found.append(f"id:'{ident}'")
                notes.append("Found on page text: " + ", ".join(found) if found
                             else "Not found in visible page text (list may be a downloadable file/PDF).")
                shots.append((Image.open(io.BytesIO(page.screenshot(full_page=False))), "page scan"))
            else:
                if mode == MODE_NAME:
                    plans = [[("name", name)]]
                elif mode == MODE_ID:
                    plans = [[("id", ident)]]
                else:
                    plans = [[("name", name), ("id", ident)]]

                for fields in plans:
                    img, note = run_pass(page, url, fields, timeout_ms)
                    if img is not None:
                        label = " + ".join("Name" if k == "name" else "CNIC/NTN" for k, _ in fields)
                        shots.append((img, label))
                        notes.append(note)
                    elif len(fields) == 2:
                        # No separate boxes -> fall back to two separate searches
                        notes.append(note + " Running two separate searches instead.")
                        for f in fields:
                            img2, note2 = run_pass(page, url, [f], timeout_ms)
                            if img2 is not None:
                                shots.append((img2, "Name" if f[0] == "name" else "CNIC/NTN"))
                                notes.append(note2)
                            else:
                                notes.append(note2)
                    else:
                        notes.append(note)
                        # still capture the page for the record
                        shots.append((Image.open(io.BytesIO(page.screenshot(full_page=False))), "page (not searched)"))
        except Exception as e:
            notes.append(f"Could not load: {e}")
        finally:
            browser.close()
    return shots, " | ".join(notes)


# ----------------------------------------------------------------------------
# Report
# ----------------------------------------------------------------------------
def build_report(client, ident, kind, officer, now, items):
    W, H = 1240, 1754
    page = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(page)

    d.rectangle([0, 0, W, 190], fill=(20, 40, 90))
    d.text((40, 20), "DNFBP SANCTIONS / TFS SCREENING REPORT", fill="white", font=font(38))
    d.text((40, 80), f"Client / Entity: {client}", fill="white", font=font(26))
    d.text((40, 115), f"{kind}: {ident or 'N/A'}", fill="white", font=font(26))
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
        d.text((x, y), it["title"], fill=(20, 40, 90), font=font(19))
        thumb = it["image"].copy()
        thumb.thumbnail((cell_w, cell_h))
        d.rectangle([x - 1, y + 29, x + cell_w, y + 30 + cell_h], outline=(150, 150, 150))
        page.paste(thumb, (x, y + 30))
        color = (0, 120, 0) if it["status"].startswith("No match") else (190, 0, 0)
        d.text((x, y + 38 + cell_h), f"Result: {it['status']}", fill=color, font=font(20))
        d.text((x + 330, y + 38 + cell_h), f"Searched: {it['mode']}", fill=(60, 60, 60), font=font(18))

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
st.caption("Choose per website whether to search by Name, CNIC/NTN, or Both. "
           "Produces a printable one-page audit report.")

with st.form("screen"):
    c1, c2 = st.columns(2)
    client = c1.text_input("Client / Entity Name")
    id_kind = c2.radio("ID type", ["CNIC", "NTN"], horizontal=True)
    ident = c2.text_input(f"{id_kind} Number")
    officer = c1.text_input("Screening officer name (optional)")

    st.markdown("**Search mode for each website**")
    cfg = {}
    cols = st.columns(len(SOURCES))
    for col, s in zip(cols, SOURCES):
        with col:
            use = st.checkbox(f"Use: {s['title']}", value=True, key=f"use_{s['key']}")
            mode = st.selectbox("Search by", MODES, index=MODES.index(s["default_mode"]),
                                key=f"mode_{s['key']}")
            cfg[s["key"]] = (use, mode)
    run = st.form_submit_button("🔍 Run Screening", type="primary")

st.subheader("4th source - PRAL DNFBP app screenshot")
st.write("Search the client in the PRAL DNFBP app on your phone, then upload the screenshot here.")
app_shot = st.file_uploader("Upload app screenshot (PNG/JPG)", type=["png", "jpg", "jpeg"])

if run:
    client, ident = client.strip(), ident.strip()
    active = [(s, cfg[s["key"]][1]) for s in SOURCES if cfg[s["key"]][0]]
    needs_name = any(m in (MODE_NAME, MODE_BOTH) for _, m in active)
    needs_id = any(m in (MODE_ID, MODE_BOTH) for _, m in active)
    if not client:
        st.error("Please enter the client / entity name (it is shown on the report).")
        st.stop()
    if needs_id and not ident:
        st.error("A selected website is set to search by CNIC/NTN - please enter the number.")
        st.stop()

    ready = ensure_browser()
    if ready is not True:
        st.error(ready)
        st.stop()

    now = datetime.now(TZ)
    results = []
    prog = st.progress(0.0, text="Starting...")

    for i, (s, mode) in enumerate(active):
        prog.progress(i / (len(active) + 1), text=f"Screening {s['title']} ...")
        shots, note = screenshot_site(s, client, ident, mode)
        if shots:
            stamped = []
            for img, label in shots:
                q = {"Name": client, "CNIC/NTN": ident}.get(label, f"{client} + {ident}" if "+" in label else client)
                stamped.append(stamp(img, [
                    f"Client: {client}   |   {id_kind}: {ident or 'N/A'}   |   Searched by: {label}",
                    f"{now.strftime('%d-%b-%Y %H:%M:%S')} PKT   |   {s['url']}",
                ]))
            image, status = stack(stamped), STATUS_OPTIONS[0]
        else:
            image, status = placeholder(f"{s['title']}\n\n{note}"), STATUS_OPTIONS[3]
        results.append({"title": s["title"], "image": image, "note": note, "status": status, "mode": mode})

    prog.progress(0.95, text="Adding app screenshot...")
    if app_shot:
        aimg = stamp(Image.open(app_shot), [
            f"Client: {client}   |   {id_kind}: {ident or 'N/A'}",
            f"{now.strftime('%d-%b-%Y %H:%M:%S')} PKT   |   PRAL DNFBP App"])
        results.append({"title": APP_TITLE, "image": aimg, "note": "Uploaded by officer",
                        "status": STATUS_OPTIONS[0], "mode": "Manual (app)"})
    else:
        results.append({"title": APP_TITLE, "image": placeholder("PRAL DNFBP app screenshot not uploaded"),
                        "note": "Not uploaded", "status": STATUS_OPTIONS[3], "mode": "Manual (app)"})
    prog.progress(1.0, text="Done")

    st.session_state["data"] = dict(client=client, ident=ident, kind=id_kind,
                                    officer=officer, now=now, results=results)

if "data" in st.session_state:
    D = st.session_state["data"]
    st.divider()
    st.subheader("Review results")
    st.info("Check each screenshot, then set the result status. The report uses your selection.")

    cols = st.columns(2)
    for i, r in enumerate(D["results"]):
        with cols[i % 2]:
            st.markdown(f"**{r['title']}**  \nSearched by: *{r['mode']}*")
            st.image(r["image"], use_container_width=True)
            st.caption(r["note"])
            r["status"] = st.selectbox("Result", STATUS_OPTIONS,
                                       index=STATUS_OPTIONS.index(r["status"]), key=f"st{i}")

    page = build_report(D["client"], D["ident"], D["kind"], D["officer"], D["now"], D["results"])
    st.subheader("One-page report")
    st.image(page, use_container_width=True)

    stamp_name = D["now"].strftime("%Y%m%d_%H%M%S")
    safe = "".join(ch if ch.isalnum() else "_" for ch in D["client"])[:40]
    png_buf, pdf_buf = io.BytesIO(), io.BytesIO()
    page.save(png_buf, "PNG")
    page.save(pdf_buf, "PDF", resolution=150)

    d1, d2 = st.columns(2)
    d1.download_button("⬇️ Download PNG (record)", png_buf.getvalue(),
                       f"screening_{safe}_{stamp_name}.png", "image/png")
    d2.download_button("⬇️ Download PDF (print / audit)", pdf_buf.getvalue(),
                       f"screening_{safe}_{stamp_name}.pdf", "application/pdf")

st.divider()
st.caption("Automated screenshots are supporting evidence only. Sites may use captchas or change layout; "
           "always verify results and follow your AML/CFT procedures. Keep client data confidential.")
