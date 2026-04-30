"""Fetch Enbridge Gas bill history (past 24 months export) for a user-specified
period and write a CSV with overlap-pro-rated amounts in the same format as
hydro_bill.py.

Usage:
    python enbridge_gas_calculator.py
    # then enter start/end dates at the prompts.
    In the pop up website, enter your email and password. 
    Once signed in, press Enter in terminal.

Notes:
    - The Enbridge export only contains issue date + amount, no service period.
      For bills fully inside the requested range, period_start/period_end are
      left blank and adjusted_amount equals total_amount. For bills at either
      boundary of the range, the script downloads that bill's PDF, parses out
      the printed billing period, and pro-rates using those exact dates. If the
      PDF can't be auto-fetched/parsed it falls back to asking interactively.
    - PDF text patterns are best-guess. If they miss, the
      script will prompt for manual entry rather than failing.
"""

import csv
import re
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

from playwright.sync_api import sync_playwright

LOGIN_URL = "https://myaccount.enbridgegas.com/"


def parse_iso(s: str) -> date:
    return datetime.strptime(s.strip(), "%Y-%m-%d").date()


def parse_any_date(s: str) -> date:
    s = s.strip().replace("Sept", "Sep").replace(",", "")
    for fmt in (
        "%Y-%m-%d",
        "%m/%d/%Y",
        "%d/%m/%Y",
        "%b %d %Y",
        "%B %d %Y",
        "%d %b %Y",
        "%d %B %Y",
        "%Y/%m/%d",
    ):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    raise ValueError(f"unrecognised date: {s!r}")


def parse_amount(s: str) -> float:
    return float(re.sub(r"[^\d.\-]", "", s))


def total_days(p_start: date, p_end: date) -> int:
    """Convention matches Hydro Ottawa: start exclusive, end inclusive.
    May need adjusting if Enbridge counts differently — verify against a row
    where the export shows a 'days' column."""
    return (p_end - p_start).days


def overlap_days(p_start: date, p_end: date, g_start: date, g_end: date) -> int:
    eff_start = max(p_start + timedelta(days=1), g_start)
    eff_end = min(p_end, g_end)
    if eff_end < eff_start:
        return 0
    return (eff_end - eff_start).days + 1


def adjusted_amount(amount: float, p_start: date, p_end: date, g_start: date, g_end: date) -> float:
    td = total_days(p_start, p_end)
    if td <= 0:
        return 0.0
    od = overlap_days(p_start, p_end, g_start, g_end)
    return round(amount * od / td, 2)


def prompt_period() -> tuple[date, date]:
    print("Enter the date range to extract Enbridge Gas bills for.")
    while True:
        try:
            start = parse_iso(input("Start date (YYYY-MM-DD): "))
            end = parse_iso(input("End date   (YYYY-MM-DD): "))
            if end < start:
                print("End date must be on or after start date. Try again.\n")
                continue
            return start, end
        except ValueError as e:
            print(f"Invalid date: {e}. Try again.\n")


def read_enbridge_export(raw_csv: Path) -> list[dict]:
    """Parse Enbridge's UTF-16-LE account-activity export. Returns Bills rows
    only, each as {issue_date, amount}. The export only carries issue date and
    amount — no service-period start/end."""
    bills = []
    # File is UTF-16 little-endian, no BOM, with a leading blank line — so we
    # skip empty rows and pull the header manually rather than using DictReader.
    with raw_csv.open("r", newline="", encoding="utf-16-le") as f:
        reader = csv.reader(f)
        header: list[str] | None = None
        for raw in reader:
            if not any(c.strip() for c in raw):
                continue
            if header is None:
                header = [c.strip() for c in raw]
                continue
            row = dict(zip(header, (c.strip() for c in raw)))
            if row.get("Activity", "").lower() != "bills":
                continue
            try:
                issue_date = datetime.strptime(row["Date"], "%m/%d/%Y %I:%M %p").date()
                amount = parse_amount(row["Payment Amount"])
            except (KeyError, ValueError) as e:
                print(f"  skip row {row}: {e}", file=sys.stderr)
                continue
            bills.append({"issue_date": issue_date, "amount": amount})
    return bills


def derive_periods(bills: list[dict]) -> list[dict]:
    """Approximate each bill's billing period as the interval between
    consecutive issue dates: period = (prev_issue_date, this_issue_date].
    The oldest bill defaults to a 30-day look-back since there is no prior."""
    bills = sorted(bills, key=lambda b: b["issue_date"])
    out = []
    prev = None
    for b in bills:
        p_end = b["issue_date"]
        p_start = prev if prev is not None else p_end - timedelta(days=30)
        out.append({
            "billing_date": p_end,
            "period_start": p_start,
            "period_end": p_end,
            "amount": b["amount"],
        })
        prev = p_end
    return out


def classify(p_start: date, p_end: date, g_start: date, g_end: date) -> str:
    """Classify the bill's approximate period vs the requested range.

    Returns 'outside' (skip), 'inside' (fully covered) or 'border' (crosses one
    end of the range — needs the real billing period from the bill PDF).
    Periods use the (start_excl, end_incl] convention, so the actual coverage
    is [start+1, end]."""
    if overlap_days(p_start, p_end, g_start, g_end) == 0:
        return "outside"
    actual_start = p_start + timedelta(days=1)
    if g_start <= actual_start and p_end <= g_end:
        return "inside"
    return "border"


def to_internal_period(p_start_inclusive: date, p_end_inclusive: date) -> tuple[date, date]:
    """Convert a printed bill period (both ends inclusive, e.g. 'Apr 1 - Apr 30')
    to the (start_excl, end_incl] form expected by overlap_days/adjusted_amount.
    Subtracting 1 day from the start makes the day count work out right."""
    return p_start_inclusive - timedelta(days=1), p_end_inclusive


VIEW_BILL_API = "https://myaccount.enbridgegas.com/api/MyBillInfo/ViewBill"


def pre_login_flow(page) -> None:
    """Auto-handle the parts of Enbridge login the user shouldn't have to do
    manually: cookie banner, MFA skip, OK confirmation. Pauses once for the
    user to type their email and password."""
    # Accept cookies (best-effort; banner may not always appear)
    try:
        page.get_by_role("button", name=re.compile(r"accept all", re.I)).click(timeout=8000)
        print("  cookie banner: accepted")
    except Exception:
        pass

    print("\nEnter your email and password in the browser. Once signed in, press Enter here...")
    input()

    # Skip MFA — selectors are best-guess; try a few names
    for sel in (
        lambda: page.get_by_role("button", name=re.compile(r"skip.*mfa|skip", re.I)).first,
        lambda: page.get_by_role("link", name=re.compile(r"skip.*mfa|skip", re.I)).first,
    ):
        try:
            sel().click(timeout=10000)
            print("  Skip MFA: clicked")
            break
        except Exception:
            continue
    else:
        print("  Skip MFA button not found", file=sys.stderr)

    page.wait_for_timeout(1000)

    # Click OK on the post-MFA confirmation
    for sel in (
        lambda: page.get_by_role("button", name=re.compile(r"^ok$", re.I)).first,
        lambda: page.get_by_role("link", name=re.compile(r"^ok$", re.I)).first,
    ):
        try:
            sel().click(timeout=10000)
            print("  OK: clicked")
            break
        except Exception:
            continue
    else:
        print("  OK button not found", file=sys.stderr)


def find_contract_id(page) -> str | None:
    """Scrape contractId from any bill row's link href."""
    try:
        href = page.locator(".filter-results a[href*='contractId']").first.get_attribute("href", timeout=5000)
    except Exception:
        href = None
    if not href:
        return None
    m = re.search(r"contractId=(\d+)", href)
    return m.group(1) if m else None


def download_bill_pdf(page, issue_date: date, contract_id: str) -> Path | None:
    """Click the bill row link to open Enbridge's HTML viewer, then click
    'Save to Print' on the viewer to trigger the actual PDF download.

    The viewer page (secure6.i-doxs.net/.../ViewBill.aspx) is HTML, not a PDF.
    The PDF is generated only when the user clicks the 'Save to Print' anchor
    (`<a class=\"saveToPrint\" onclick=\"SaveClicked()\">`).
    """
    bill_date_str = f"{issue_date.month}/{issue_date.day}/{issue_date.year} 12:00:00 AM"
    link = None
    for date_form in (bill_date_str, bill_date_str.replace(" ", "%20")):
        try:
            loc = page.locator(f"a[href*='billDate={date_form}']")
            if loc.count() > 0:
                link = loc.first
                break
        except Exception:
            continue
    if link is None:
        print(f"  could not find bill link in DOM for {issue_date}", file=sys.stderr)
        return None

    popup = None
    try:
        with page.context.expect_page(timeout=30000) as new_page_info:
            link.click()
        popup = new_page_info.value
        try:
            popup.wait_for_load_state("load", timeout=30000)
        except Exception:
            pass

        # The 'Save to Print' anchor calls SaveClicked() which clicks an
        # <img id="main_PDF">. That img's onclick (a) shows a confirm() dialog
        # and (b) sets document.location.href to a __ImageGrabber.axd URL that
        # serves the actual PDF. We skip the dialog entirely by extracting that
        # URL from the onclick attribute and GETting it with the context's
        # cookies (already established by the popup loading ViewBill.aspx).
        onclick_attr = popup.evaluate(
            "() => document.getElementById('main_PDF')?.getAttribute('onclick')"
        )
        if not onclick_attr:
            print(f"  main_PDF onclick not found for {issue_date}", file=sys.stderr)
            return None
        m = re.search(r"document\.location\.href\s*=\s*['\"]([^'\"]+)['\"]", onclick_attr)
        if not m:
            print(f"  could not parse PDF URL from onclick for {issue_date}", file=sys.stderr)
            return None
        from urllib.parse import urljoin
        pdf_url = urljoin(popup.url, m.group(1))

        resp = page.context.request.get(pdf_url, timeout=30000)
        if not resp.ok:
            print(f"  PDF GET returned HTTP {resp.status} for {issue_date}", file=sys.stderr)
            return None
        body = resp.body()
        if not body.startswith(b"%PDF"):
            print(f"  PDF GET for {issue_date} returned non-PDF (first bytes: {body[:8]!r})",
                  file=sys.stderr)
            return None
        dest = Path("/tmp") / f"enbridge_bill_{issue_date.isoformat()}.pdf"
        dest.write_bytes(body)
        return dest
    except Exception as e:
        print(f"  PDF popup flow failed for {issue_date}: {e}", file=sys.stderr)
        return None
    finally:
        if popup is not None:
            try:
                popup.close()
            except Exception:
                pass


def extract_period_from_pdf(pdf_path: Path) -> tuple[date, date] | None:
    """Search the first few pages of an Enbridge bill PDF for a billing period.
    Returns (start_inclusive, end_inclusive) or None."""
    try:
        import pypdf
    except ImportError:
        print("pypdf is not installed — run: pip install pypdf", file=sys.stderr)
        return None
    try:
        reader = pypdf.PdfReader(str(pdf_path))
    except Exception as e:
        print(f"  failed to open PDF {pdf_path}: {e}", file=sys.stderr)
        return None
    # pypdf's extracted text sprinkles spurious spaces inside words
    # ('Billing P eriod', 'Char ges'), so keyword-anchored regex is unreliable.
    # Instead, find the first <Date> - <Date> pair on page 1 — on Enbridge
    # bills that's the billing period (Bill Date and Withdrawn-On are singular).
    page1 = re.sub(r"\s+", " ", reader.pages[0].extract_text() or "")
    date_word = r"[A-Z][a-z]{2,8}\.?\s+\d{1,2},?\s*\d{4}"
    m = re.search(rf"({date_word})\s*[-–—]\s*({date_word})", page1)
    if m:
        try:
            return parse_any_date(m.group(1)), parse_any_date(m.group(2))
        except ValueError:
            pass
    return None


def prompt_period_for(issue_date: date, amount: float) -> tuple[date, date]:
    """Interactive fallback when PDF auto-extraction fails."""
    print(f"\nNeed actual billing period for border bill {issue_date} (${amount:.2f}).")
    print("Open the bill PDF in your browser and read the printed period dates.")
    while True:
        try:
            s = parse_iso(input("  Period start (YYYY-MM-DD): "))
            e = parse_iso(input("  Period end   (YYYY-MM-DD): "))
            if e < s:
                print("  end must be on or after start.")
                continue
            return s, e
        except ValueError as ex:
            print(f"  invalid: {ex}")


def main() -> int:
    g_start, g_end = prompt_period()
    print(f"\nFiltering bills overlapping {g_start} to {g_end}...")

    raw_csv: Path
    border_pdfs: dict[date, Path] = {}

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=False)
        # ignore_https_errors handles Dell-corporate TLS inspection (self-signed
        # root cert in the chain) when calling the ViewBill API and following
        # the 302 to secure6.i-doxs.net.
        ctx = browser.new_context(accept_downloads=True, ignore_https_errors=True)
        page = ctx.new_page()

        page.goto(LOGIN_URL)
        print("\nA browser window opened. Driving the login flow now...")
        pre_login_flow(page)
        page.wait_for_load_state("load", timeout=30000)

        # Navigate to Previous Bills, filter to past 24 months, export CSV.
        page.get_by_role("link", name=re.compile(r"view previous bills", re.I)).click(timeout=20000)
        page.wait_for_load_state("load")
        page.locator("#periodList").select_option("PAST2YR", timeout=15000)
        page.locator("#filterButton").click(timeout=10000)
        page.wait_for_timeout(2000)
        with page.expect_download(timeout=30000) as dl_info:
            page.locator("#exportButton").click()
        raw_csv = Path("/tmp") / f"enbridge_export_{datetime.now():%Y%m%d_%H%M%S}.csv"
        dl_info.value.save_as(str(raw_csv))
        print(f"Downloaded raw export: {raw_csv}")

        # Classify all bills using approximate periods, find the border ones.
        bills = read_enbridge_export(raw_csv)
        derived = derive_periods(bills)
        border_dates = [
            b["billing_date"] for b in derived
            if classify(b["period_start"], b["period_end"], g_start, g_end) == "border"
        ]
        print(f"Border bills to PDF-fetch: {[d.isoformat() for d in border_dates] or 'none'}")

        # Lift contractId out of any visible bill row's link so we can hit the
        # ViewBill API directly with the authenticated session.
        contract_id = find_contract_id(page) if border_dates else None
        if border_dates and not contract_id:
            print("WARNING: could not find contractId on bills list — manual entry will be required",
                  file=sys.stderr)

        # Download just the border bills' PDFs while the browser session is live.
        for bd in border_dates:
            if not contract_id:
                break
            pdf = download_bill_pdf(page, bd, contract_id)
            if pdf:
                print(f"  {bd}: PDF saved to {pdf}")
                border_pdfs[bd] = pdf
            else:
                print(f"  {bd}: PDF download failed — will prompt for manual entry", file=sys.stderr)

        browser.close()

    # Parse PDFs (offline) for printed billing periods.
    actual_periods: dict[date, tuple[date, date]] = {}
    for bd, pdf in border_pdfs.items():
        period = extract_period_from_pdf(pdf)
        if period:
            actual_periods[bd] = period
            print(f"  {bd}: parsed period {period[0]} to {period[1]}")
        else:
            print(f"  {bd}: could not parse period from {pdf}", file=sys.stderr)

    # Build output records.
    records: list[dict] = []
    for b in derived:
        cls = classify(b["period_start"], b["period_end"], g_start, g_end)
        if cls == "outside":
            continue
        bd = b["billing_date"]
        amount = b["amount"]

        if cls == "inside":
            records.append({
                "billing_date": bd.isoformat(),
                "period_start": "",
                "period_end": "",
                "total_amount": f"{amount:.2f}",
                "adjusted_amount_within_given_period": f"{amount:.2f}",
            })
            continue

        # border: prefer parsed period, then prompt
        if bd in actual_periods:
            inc_start, inc_end = actual_periods[bd]
        else:
            inc_start, inc_end = prompt_period_for(bd, amount)
        int_start, int_end = to_internal_period(inc_start, inc_end)
        adj = adjusted_amount(amount, int_start, int_end, g_start, g_end)
        records.append({
            "billing_date": bd.isoformat(),
            "period_start": inc_start.isoformat(),
            "period_end": inc_end.isoformat(),
            "total_amount": f"{amount:.2f}",
            "adjusted_amount_within_given_period": f"{adj:.2f}",
        })

    out = Path(f"enbridge_bill_{g_start.isoformat()}_{g_end.isoformat()}.csv")
    fieldnames = [
        "billing_date",
        "period_start",
        "period_end",
        "total_amount",
        "adjusted_amount_within_given_period",
    ]
    total = sum(float(r["adjusted_amount_within_given_period"]) for r in records)
    with out.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        w.writerows(records)
        w.writerow({
            "billing_date": "total",
            "period_start": "",
            "period_end": "",
            "total_amount": "",
            "adjusted_amount_within_given_period": f"{total:.2f}",
        })

    print(f"\nWrote {len(records)} rows to {out.resolve()}")
    return 0

if __name__ == "__main__":
    sys.exit(main())
