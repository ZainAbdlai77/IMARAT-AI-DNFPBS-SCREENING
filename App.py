"""
DNFBP Risk Manager - Sanctions / Compliance Screening Assistant
----------------------------------------------------------------
Screens a client / entity against:
  1. FIC South Africa TFS      https://tfs.fic.gov.za/Pages/Search
  2. NACTA (Pakistan)          https://nfs.nacta.gov.pk/
  3. SECDIV UNSC list          https://secdiv.gov.pk/unsc_sanctions_list
  4. PRAL DNFBP mobile app     (screenshot uploaded manually - apps cannot be automated from a server)

Output: a one-page report (PNG + PDF) with the 4 screenshots, client name,
CNIC/NTN, and system date/time (Asia/Karachi) for audit records.
"""

import io
import subprocess
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

import streamlit as st
from PIL import Image, ImageDraw, ImageFont

TZ = ZoneInfo("Asia/Karachi")

SOURCES = [
    {"key": "fic", "title": "1. FIC South Africa - TFS Search",
     "url": "https://tfs.fic.gov.za/Pages/Search", "search": True},
    {"key": "nacta", "title": "2. NACTA - National Foreign Sanctions (NFS)",
     "url": "https://nfs.nacta.gov.pk/", "search": True},
    {"key": "secdiv", "title": "3. SECDIV - UNSC Sanctions List",
     "url": "https://secdiv.gov.pk/unsc_sanctions_list", "search": False},
]
APP_TITLE = "4. PRAL DNFBP Mobile App (manual screenshot)"
STATUS_OPTIONS = ["No match found", "Possible match - needs review", "Confirmed match - ESCALATE", "Source unavailable"]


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
# Helpers
# ----------------------------------------------------------------------------
def font(size):
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # very old Pillow
        return ImageFont.load_default()


def stamp(img: Image.Image, lines):
    """Add an audit banner (query + timestamp + URL) on top of a screenshot."""
    img = img.convert("RGB")
    f = font(max(14, img.width // 70))
    pad = 8
    line_h = f.size + 6 if hasattr(f, "size") else 18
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


def screenshot_site(url, query, do_search, timeout_ms=45000):
    """Open site in headless Chromium, optionally run a search, return (PNG bytes, note)."""
    from playwright.sync_api import sync_playwright

    note = ""
    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--no-sandbox", "--disable-dev-shm-usage"])
        ctx = browser.new_context(viewport={"width": 1366, "height": 900}, ignore_https_errors=True)
        page = ctx.new_page()
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            try:
                page.wait_for_load_state("networkidle", timeout=15000)
            except Exception:
                pass

            if do_search:
                box = page.locator(
                    "input[type='text']:visible, input[type='search']:visible, "
                    "input:not([type]):visible"
                )
                if box.count() > 0:
                    box.first.fill(query)
                    box.first.press("Enter")
                    try:
                        page.wait_for_load_state("networkidle", timeout=15000)
                    except Exception:
                        pass
                    page.wait_for_timeout(2500)
                    note = "Search box found and query submitted."
                else:
                    note = "No search box detected - page captured as is. Search manually if needed."
            else:
                # Listing page: look for the query text on the page itself
                body = page.inner_text("body").lower()
                tokens = [t for t in query.lower().split() if len(t) > 2]
                hits = [t for t in tokens if t in body]
                note = (f"Text found on page for: {', '.join(hits)}" if hits
                        else "Name not found in visible page text (list may be a downloadable file/PDF).")
            png = page.screenshot(full_page=False)
        except Exception as e:
            png = None
            note = f"Could not load: {e}"
        finally:
            browser.close()
    return png, note


def placeholder(text):
    img = Image.new("RGB", (1366, 600), (250, 240, 240))
    d = ImageDraw.Draw(img)
    d.text((40, 40), text, fill=(150, 0, 0), font=font(28))
    return img


def build_report(client, ident, kind, officer, now, items):
    """items: list of dicts {title, image(PIL), status, note}. Returns PIL page (A4 @150dpi)."""
    W, H = 1240, 1754
    page = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(page)

    # header
    d.rectangle([0, 0, W, 190], fill=(20, 40, 90))
    d.text((40, 20), "DNFBP SANCTIONS / TFS SCREENING REPORT", fill="white", font=font(38))
    d.text((40, 80), f"Client / Entity: {client}", fill="white", font=font(26))
    d.text((40, 115), f"{kind}: {ident or 'N/A'}", fill="white", font=font(26))
    d.text((40, 150), f"Screened on: {now.strftime('%d-%b-%Y  %H:%M:%S')} (PKT)   |   Officer: {officer or 'N/A'}",
           fill=(200, 215, 255), font=font(20))

    # 2x2 grid
    margin, gap = 30, 20
    cell_w = (W - 2 * margin - gap) // 2
    cell_h = 600
    top = 215
    for i, it in enumerate(items):
        r, c = divmod(i, 2)
        x = margin + c * (cell_w + gap)
        y = top + r * (cell_h + 90 + gap)
        d.text((x, y), it["title"], fill=(20, 40, 90), font=font(20))
        thumb = it["image"].copy()
        thumb.thumbnail((cell_w, cell_h))
        d.rectangle([x - 1, y + 29, x + cell_w, y + 30 + cell_h], outline=(150, 150, 150))
        page.paste(thumb, (x, y + 30))
        color = (0, 120, 0) if it["status"].startswith("No match") else (190, 0, 0)
        d.text((x, y + 38 + cell_h), f"Result: {it['status']}", fill=color, font=font(20))

    # footer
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
st.caption("Screens a client against FIC SA, NACTA, SECDIV (UNSC) and PRAL DNFBP app, and produces a printable one-page audit report.")

with st.form("screen"):
    c1, c2 = st.columns(2)
    client = c1.text_input("Client / Entity Name *")
    id_kind = c2.radio("ID type", ["CNIC", "NTN"], horizontal=True)
    ident = c2.text_input(f"{id_kind} Number")
    officer = c1.text_input("Screening officer name (optional)")
    search_by = c2.radio("Search the websites using", ["Name", "CNIC / NTN"], horizontal=True)
    run = st.form_submit_button("🔍 Run Screening", type="primary")

st.subheader("4th source - PRAL DNFBP app screenshot")
st.write("Search the client in the PRAL DNFBP app on your phone, then upload the screenshot here "
         "(mobile apps cannot be opened automatically from a web server).")
app_shot = st.file_uploader("Upload app screenshot (PNG/JPG)", type=["png", "jpg", "jpeg"])

if run:
    if not client.strip():
        st.error("Please enter the client / entity name.")
        st.stop()
    if search_by == "CNIC / NTN" and not ident.strip():
        st.error("Please enter the CNIC / NTN to search by it.")
        st.stop()

    ready = ensure_browser()
    if ready is not True:
        st.error(ready)
        st.stop()

    now = datetime.now(TZ)
    query = client.strip() if search_by == "Name" else ident.strip()
    results = []
    prog = st.progress(0.0, text="Starting...")

    for i, s in enumerate(SOURCES):
        prog.progress(i / 4, text=f"Screening {s['title']} ...")
        png, note = screenshot_site(s["url"], query, s["search"])
        if png:
            img = Image.open(io.BytesIO(png))
            status_default = STATUS_OPTIONS[0]
        else:
            img = placeholder(f"{s['title']}\n\n{note}")
            status_default = STATUS_OPTIONS[3]
        img = stamp(img, [
            f"Client: {client}   |   {id_kind}: {ident or 'N/A'}   |   Searched: {query}",
            f"{now.strftime('%d-%b-%Y %H:%M:%S')} PKT   |   {s['url']}",
        ])
        results.append({"title": s["title"], "image": img, "note": note, "status": status_default})

    prog.progress(0.9, text="Adding app screenshot...")
    if app_shot:
        aimg = Image.open(app_shot)
        aimg = stamp(aimg, [f"Client: {client}   |   {id_kind}: {ident or 'N/A'}",
                            f"{now.strftime('%d-%b-%Y %H:%M:%S')} PKT   |   PRAL DNFBP App"])
        results.append({"title": APP_TITLE, "image": aimg, "note": "Uploaded by officer", "status": STATUS_OPTIONS[0]})
    else:
        results.append({"title": APP_TITLE, "image": placeholder("PRAL DNFBP app screenshot not uploaded"),
                        "note": "Not uploaded", "status": STATUS_OPTIONS[3]})
    prog.progress(1.0, text="Done")

    st.session_state["data"] = dict(client=client, ident=ident, kind=id_kind,
                                    officer=officer, now=now, results=results)

# ---- review + report -------------------------------------------------------
if "data" in st.session_state:
    D = st.session_state["data"]
    st.divider()
    st.subheader("Review results")
    st.info("Check each screenshot, then set the result status. The report uses your selection.")

    cols = st.columns(2)
    for i, r in enumerate(D["results"]):
        with cols[i % 2]:
            st.markdown(f"**{r['title']}**")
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
st.caption("Note: automated screenshots are supporting evidence only. Sites may use captchas or change layout; "
           "always verify results and apply your AML/CFT procedures. Do not share client data outside your organisation.")
