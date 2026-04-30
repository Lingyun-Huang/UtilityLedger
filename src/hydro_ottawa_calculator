import csv
import re
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

from playwright.sync_api import sync_playwright

DASHBOARD_URL = "https://account.hydroottawa.com/management/dashboard"
BILLING_URL = "https://account.hydroottawa.com/management/billing/billingOverview"


def parse_iso(s: str) -> date:
    return datetime.strptime(s.strip(), "%Y-%m-%d").date()


def parse_site_date(s: str) -> date:
    s = s.strip().replace("Sept", "Sep")
    for fmt in ("%d %b %Y", "%d %B %Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    raise ValueError(f"unrecognised date: {s!r}")


def total_days(period_start: date, period_end: date) -> int:
    """Hydro Ottawa convention: start exclusive, end inclusive (matches the
    No. of days column on the site)."""
    return (period_end - period_start).days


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
    print("Enter the date range to extract Hydro Ottawa bills for.")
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


def extract_billing_rows(page) -> list[list[str]]:
    js = """
    () => {
      const tbl = Array.from(document.querySelectorAll('table'))
        .find(t => /Billing period/i.test(t.innerText));
      if (!tbl) return [];
      return Array.from(tbl.querySelectorAll('tr')).map(
        r => Array.from(r.querySelectorAll('th,td')).map(c => c.innerText.trim())
      );
    }
    """
    return page.evaluate(js)


def fetch_bills(g_start: date, g_end: date) -> list[dict]:
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=False)
        ctx = browser.new_context()
        page = ctx.new_page()

        page.goto(DASHBOARD_URL)
        print("\nA browser window opened. Log in to Hydro Ottawa in that window.")
        input("Once logged in, press Enter here to continue...")

        page.goto(BILLING_URL)
        page.wait_for_load_state("networkidle")

        # Expand the annual summary so the billing-history table renders.
        try:
            page.get_by_role("button", name=re.compile(r"^view bill$", re.I)).click(timeout=5000)
        except Exception:
            pass

        page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        page.wait_for_function(
            "() => Array.from(document.querySelectorAll('table'))"
            ".some(t => /Billing period/i.test(t.innerText))",
            timeout=15000,
        )

        rows = extract_billing_rows(page)
        browser.close()

    if not rows or len(rows) < 2:
        raise RuntimeError("billing history table not found or empty")

    records = []
    for r in rows[1:]:
        if len(r) < 5:
            continue
        try:
            amount = float(r[1])
            due_date = parse_site_date(r[2])
            m = re.match(r"(.+?)\s*-\s*(.+)", r[3])
            if not m:
                continue
            p_start = parse_site_date(m.group(1))
            p_end = parse_site_date(m.group(2))
        except ValueError as e:
            print(f"  skip row {r}: {e}", file=sys.stderr)
            continue

        adj = adjusted_amount(amount, p_start, p_end, g_start, g_end)
        if overlap_days(p_start, p_end, g_start, g_end) == 0:
            continue

        records.append({
            "due_date": due_date.isoformat(),
            "period_start": p_start.isoformat(),
            "period_end": p_end.isoformat(),
            "total_amount": f"{amount:.2f}",
            "adjusted_amount_within_given_period": f"{adj:.2f}",
        })

    records.sort(key=lambda x: x["due_date"])
    return records


def main() -> int:
    g_start, g_end = prompt_period()
    print(f"\nFiltering bills with billing date between {g_start} and {g_end}...")

    records = fetch_bills(g_start, g_end)

    out = Path(f"hydro_bill_{g_start.isoformat()}_{g_end.isoformat()}.csv")
    fieldnames = [
        "due_date",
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
            "due_date": "total",
            "period_start": "",
            "period_end": "",
            "total_amount": "",
            "adjusted_amount_within_given_period": f"{total:.2f}",
        })

    print(f"\nWrote {len(records)} rows to {out.resolve()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
