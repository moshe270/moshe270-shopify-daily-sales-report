#!/usr/bin/env python3
"""
Daily Sales Report from Shopify Orders
======================================
Pulls every order from Shopify, cleans it, and builds the morning sales report:
revenue, top products, refunds. Delivered as PDF + Slack message + email.

  python report.py                 demo mode: generates realistic test orders
  python report.py --live          real store (set SHOPIFY_STORE and SHOPIFY_TOKEN)
  python report.py --send          also post to Slack / send the email (see SETTINGS)

Outputs (./output): orders_raw.json, orders_clean.csv, report.html, report.pdf,
                    slack_message.json, email.eml, run_summary.json

Needs Python 3.9+. The PDF needs `pip install reportlab` (everything else is stdlib).
Schedule it overnight with cron:   0 5 * * *  cd /path/to/shopify_report && python report.py --live --send
"""
import os, sys, json, csv, time, random, smtplib, ssl, html, re
import urllib.request, urllib.parse
from datetime import datetime, timedelta, timezone
from collections import defaultdict, Counter
from email.message import EmailMessage
from pathlib import Path

try:
    from zoneinfo import ZoneInfo
except ImportError:
    ZoneInfo = None

# ------------------------------------------------------------------ SETTINGS
BASE = Path(__file__).parent
OUT = BASE / "output"
STORE_NAME = os.getenv("STORE_NAME", "Northwind Goods")
STORE_TZ = os.getenv("STORE_TZ", "America/New_York")
API_VERSION = "2025-10"          # update to a current Shopify Admin API version
# Slack:  export SLACK_WEBHOOK_URL=https://hooks.slack.com/services/...
# Email:  export SMTP_HOST SMTP_PORT SMTP_USER SMTP_PASS REPORT_TO REPORT_FROM


def money(x):
    return f"${x:,.2f}"


def pct(x):
    return f"{x:+.1f}%"


def store_tz():
    try:
        return ZoneInfo(STORE_TZ)
    except Exception:
        return timezone(timedelta(hours=-5))


# ------------------------------------------------------------------ 1. GET ORDERS
def fetch_live(days=10):
    store, token = os.environ["SHOPIFY_STORE"], os.environ["SHOPIFY_TOKEN"]
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    url = (f"https://{store}.myshopify.com/admin/api/{API_VERSION}/orders.json?" +
           urllib.parse.urlencode({"status": "any", "limit": 250, "created_at_min": since}))
    orders = []
    while url:                                   # follow Shopify pagination
        req = urllib.request.Request(url, headers={"X-Shopify-Access-Token": token})
        with urllib.request.urlopen(req, timeout=30) as r:
            orders += json.load(r)["orders"]
            m = re.search(r'<([^>]+)>;\s*rel="next"', r.headers.get("Link", ""))
            url = m.group(1) if m else None
    return orders


PRODUCTS = [("Classic Tee", 28), ("Canvas Tote", 22), ("Ceramic Mug", 16), ("Pullover Hoodie", 64),
            ("Wool Beanie", 19), ("Steel Water Bottle", 25), ("Notebook 3-Pack", 14),
            ("Sticker Pack", 6), ("Trail Sneakers", 89), ("Denim Jacket", 98), ("Candle Set", 34),
            ("Leather Wallet", 52)]


def make_demo(days=9, per_day=85, seed=31):
    """Realistic Shopify-format orders, including the mess a real store has."""
    rng = random.Random(seed)
    end = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    start = end - timedelta(days=days)
    hours = [1, 1, 1, 1, 1, 2, 3, 4, 5, 6, 6, 6, 7, 7, 6, 6, 6, 7, 8, 9, 9, 7, 4, 2]
    orders, oid = [], 5001000
    for d in range(days):
        day = start + timedelta(days=d)
        n = int(rng.gauss(per_day + (18 if day.weekday() >= 5 else 0), 9))
        for _ in range(n):
            h = rng.choices(range(24), weights=hours)[0]
            t = day + timedelta(hours=h, minutes=rng.randint(0, 59), seconds=rng.randint(0, 59))
            items = []
            for _ in range(rng.choice([1, 1, 2, 3])):
                title, price = rng.choice(PRODUCTS)
                items.append({"title": title, "quantity": rng.choice([1, 1, 1, 2]), "price": f"{price:.2f}"})
            sub = sum(i["quantity"] * float(i["price"]) for i in items)
            disc = round(sub * rng.choice([.1, .15, .2]), 2) if rng.random() < .15 else 0.0
            oid += 1
            o = {"id": oid, "name": f"#{oid - 5000000 + 1000}", "created_at": t.isoformat().replace("+00:00", "Z"),
                 "financial_status": "paid", "cancelled_at": None, "test": False,
                 "total_discounts": f"{disc:.2f}", "currency": "USD", "line_items": items, "refunds": [],
                 "customer": None if rng.random() < .05 else {"id": rng.randint(1, 600),
                                                              "orders_count": rng.choice([1, 1, 1, 2, 3, 5])}}
            r = rng.random()
            if r < .045:                                  # refunded some days later
                rt = t + timedelta(days=rng.randint(0, 3), hours=rng.randint(1, 8))
                if rt < end:
                    full = rng.random() < .4
                    chosen = items if full else items[:1]
                    amt = sum(i["quantity"] * float(i["price"]) for i in chosen)
                    o["financial_status"] = "refunded" if full else "partially_refunded"
                    o["refunds"].append({"id": oid * 10, "created_at": rt.isoformat().replace("+00:00", "Z"),
                                         "transactions": [{"amount": f"{amt:.2f}"}],
                                         "refund_line_items": [{"quantity": i["quantity"], "line_item": {"title": i["title"]}}
                                                               for i in chosen]})
            elif r < .065:
                o["cancelled_at"], o["financial_status"] = o["created_at"], "voided"
            elif r < .075:
                o["test"] = True
            elif r < .095:
                o["financial_status"] = "pending"
            orders.append(o)
            if rng.random() < .012:                       # pagination overlap duplicate
                orders.append(dict(o))
    return orders


# ------------------------------------------------------------------ 2. CLEAN
def parse_ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(store_tz())


def clean(raw):
    seen, log, rows = set(), Counter(), []
    for o in raw:
        if o["id"] in seen:
            log["duplicate rows removed"] += 1
            continue
        seen.add(o["id"])
        if o.get("test"):
            log["test orders removed"] += 1
            continue
        if o.get("cancelled_at"):
            log["cancelled orders removed"] += 1
            continue
        if o["financial_status"] in ("pending", "voided", "authorized"):
            log["unpaid orders held back"] += 1
            continue
        t = parse_ts(o["created_at"])
        items = [dict(title=i["title"], qty=int(i["quantity"]), price=float(i["price"])) for i in o["line_items"]]
        refunds = []
        for rf in o.get("refunds", []):
            refunds.append(dict(order=o["name"], date=parse_ts(rf["created_at"]).date(),
                                amount=sum(float(x["amount"]) for x in rf["transactions"]),
                                items=", ".join(f'{x["quantity"]} x {x["line_item"]["title"]}'
                                                for x in rf["refund_line_items"])))
        c = o.get("customer")
        rows.append(dict(id=o["id"], name=o["name"], date=t.date(), time=t.strftime("%H:%M"), items=items,
                         gross=sum(i["qty"] * i["price"] for i in items), discount=float(o["total_discounts"]),
                         refunds=refunds, returning=bool(c and c.get("orders_count", 1) > 1),
                         status=o["financial_status"]))
    return rows, log


# ------------------------------------------------------------------ 3. ANALYSE
def summarise(rows):
    days = sorted({r["date"] for r in rows})[1:]            # first day is partial in local time
    by = defaultdict(lambda: dict(orders=0, gross=0.0, disc=0.0, refunds=0.0))
    for r in rows:
        d = by[r["date"]]
        d["orders"] += 1; d["gross"] += r["gross"]; d["disc"] += r["discount"]
        for rf in r["refunds"]:
            by[rf["date"]]["refunds"] += rf["amount"]
    for d in by.values():
        d["net"] = d["gross"] - d["disc"] - d["refunds"]
    day = days[-1]
    trend = [(d, by[d]) for d in days[-7:]]
    today, prev = by[day], by[days[-2]]
    avg = sum(by[d]["net"] for d in days[-7:-1]) / len(days[-7:-1])
    day_rows = [r for r in rows if r["date"] == day]
    prod = defaultdict(lambda: dict(rev=0.0, units=0))
    for r in day_rows:
        for i in r["items"]:
            prod[i["title"]]["rev"] += i["qty"] * i["price"]
            prod[i["title"]]["units"] += i["qty"]
    top = sorted(prod.items(), key=lambda kv: kv[1]["rev"], reverse=True)[:5]
    refunds = [rf for r in rows for rf in r["refunds"] if rf["date"] == day]
    k = dict(day=day, orders=today["orders"], gross=today["gross"], discounts=today["disc"],
             refunds=today["refunds"], net=today["net"],
             aov=(today["gross"] - today["disc"]) / max(today["orders"], 1),
             units=sum(v["units"] for v in prod.values()),
             returning=100 * sum(r["returning"] for r in day_rows) / max(len(day_rows), 1),
             vs_prev=100 * (today["net"] / prev["net"] - 1) if prev["net"] else 0,
             vs_avg=100 * (today["net"] / avg - 1) if avg else 0)
    return k, trend, top, refunds


# ------------------------------------------------------------------ 4. DELIVER
CSS = """
:root{--bg:#f6f7f9;--card:#fff;--text:#14181f;--muted:#5b6575;--line:#e3e6eb;--accent:#2457d6;--bad:#c4342d;--good:#1f8a4c}
@media (prefers-color-scheme:dark){:root{--bg:#0f1218;--card:#181d26;--text:#eef1f6;--muted:#9aa5b8;--line:#2a3140;--accent:#6e96ff;--bad:#ff7a72;--good:#4cc27f}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:15px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
.wrap{max-width:960px;margin:0 auto;padding:32px 20px 60px}h1{font-size:26px;margin:0}h2{font-size:17px;margin:30px 0 8px}
.sub{color:var(--muted);margin:2px 0 20px}.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(145px,1fr));gap:12px}
.kpi,.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px 16px}.card{overflow-x:auto}
.kpi b{display:block;font-size:26px}.kpi span{color:var(--muted);font-size:13px}.up{color:var(--good)}.down{color:var(--bad)}
table{border-collapse:collapse;width:100%;font-size:14px}th,td{text-align:left;padding:7px 10px;border-bottom:1px solid var(--line);white-space:nowrap}
th{color:var(--muted);font-size:12px;text-transform:uppercase;letter-spacing:.04em}
.bars{display:flex;align-items:flex-end;gap:10px;height:150px}.bars div{flex:1;text-align:center;font-size:12px;color:var(--muted)}
.bars i{display:block;background:var(--accent);border-radius:5px 5px 0 0;margin-bottom:4px}.bars div.last i{background:var(--good)}
.foot{color:var(--muted);font-size:13px;margin-top:24px}
"""


def delta(x):
    return f'<span class="{"up" if x >= 0 else "down"}">{pct(x)}</span>'


def build_html(k, trend, top, refunds, log, meta):
    mx = max(v["net"] for _, v in trend) or 1
    bars = "".join(f'<div class="{"last" if d == k["day"] else ""}"><i style="height:{v["net"] / mx * 120:.0f}px"></i>'
                   f'{d:%a}<br><b>{money(v["net"])}</b></div>' for d, v in trend)
    toprows = "".join(f"<tr><td>{html.escape(t)}</td><td>{v['units']}</td><td>{money(v['rev'])}</td></tr>" for t, v in top)
    refrows = "".join(f"<tr><td>{r['order']}</td><td>{html.escape(r['items'])}</td><td>{money(r['amount'])}</td></tr>"
                      for r in refunds) or "<tr><td colspan=3>No refunds</td></tr>"
    cleaned = ", ".join(f"{v} {k2}" for k2, v in log.items()) or "nothing to fix"
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Daily Sales Report</title><style>{CSS}</style></head><body><div class="wrap">
<h1>Daily Sales Report</h1><p class="sub">{html.escape(STORE_NAME)} · {k['day']:%A, %d %B %Y}</p>
<div class="kpis">
<div class="kpi"><b>{money(k['net'])}</b><span>Net sales · {delta(k['vs_prev'])} vs yesterday · {delta(k['vs_avg'])} vs 6-day avg</span></div>
<div class="kpi"><b>{k['orders']}</b><span>Orders</span></div>
<div class="kpi"><b>{money(k['aov'])}</b><span>Average order value</span></div>
<div class="kpi"><b>{money(k['refunds'])}</b><span>Refunds issued</span></div>
<div class="kpi"><b>{k['returning']:.0f}%</b><span>Returning customers</span></div></div>
<h2>Last 7 days, net sales</h2><div class="card"><div class="bars">{bars}</div></div>
<h2>Top products</h2><div class="card"><table><tr><th>Product</th><th>Units</th><th>Revenue</th></tr>{toprows}</table></div>
<h2>Refunds</h2><div class="card"><table><tr><th>Order</th><th>Items</th><th>Amount</th></tr>{refrows}</table></div>
<p class="foot">Data cleaning: {cleaned}. Generated from {meta['n']:,} orders in {meta['secs']:.1f}s. Net sales = items − discounts − refunds, excluding tax and shipping.</p>
</div></body></html>"""


def build_pdf(k, trend, top, refunds, log, meta, path):
    try:
        from reportlab.lib.pagesizes import letter
        from reportlab.lib import colors
        from reportlab.lib.styles import getSampleStyleSheet
        from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
        from reportlab.graphics.shapes import Drawing
        from reportlab.graphics.charts.barcharts import VerticalBarChart
    except ImportError:
        print("  (PDF skipped: pip install reportlab)")
        return False
    ss = getSampleStyleSheet()
    doc = SimpleDocTemplate(str(path), pagesize=letter, leftMargin=50, rightMargin=50, topMargin=34, bottomMargin=34,
                            title="Daily Sales Report")
    blue = colors.HexColor("#2457d6")

    def table(data, widths):
        t = Table(data, colWidths=widths)
        t.setStyle(TableStyle([("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"), ("FONTSIZE", (0, 0), (-1, -1), 10),
                               ("TEXTCOLOR", (0, 0), (-1, 0), colors.grey), ("LINEBELOW", (0, 0), (-1, -1), .4, colors.lightgrey),
                               ("ALIGN", (-1, 0), (-1, -1), "RIGHT"), ("TOPPADDING", (0, 0), (-1, -1), 5),
                               ("BOTTOMPADDING", (0, 0), (-1, -1), 5)]))
        return t

    kp = Table([[money(k["net"]), str(k["orders"]), money(k["aov"]), money(k["refunds"])],
                ["Net sales", "Orders", "Avg order", "Refunds"]], colWidths=[130] * 4)
    kp.setStyle(TableStyle([("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"), ("FONTSIZE", (0, 0), (-1, 0), 18),
                            ("FONTSIZE", (0, 1), (-1, 1), 9), ("TEXTCOLOR", (0, 1), (-1, 1), colors.grey),
                            ("BOX", (0, 0), (-1, -1), .5, colors.lightgrey), ("INNERGRID", (0, 0), (-1, -1), .5, colors.lightgrey),
                            ("TOPPADDING", (0, 0), (-1, -1), 8), ("BOTTOMPADDING", (0, 0), (-1, -1), 8)]))
    d = Drawing(480, 120)
    bc = VerticalBarChart()
    bc.x, bc.y, bc.width, bc.height = 30, 20, 430, 85
    bc.data = [[round(v["net"]) for _, v in trend]]
    bc.categoryAxis.categoryNames = [f"{day:%a}" for day, _ in trend]
    bc.bars[0].fillColor = blue
    bc.valueAxis.valueMin = 0
    bc.categoryAxis.labels.fontSize = bc.valueAxis.labels.fontSize = 8
    d.add(bc)
    cleaned = ", ".join(f"{v} {n}" for n, v in log.items()) or "nothing to fix"
    s = [Paragraph("Daily Sales Report", ss["Title"]),
         Paragraph(f"{STORE_NAME} - {k['day']:%A, %d %B %Y}", ss["Normal"]), Spacer(1, 14), kp, Spacer(1, 8),
         Paragraph(f"Net sales {pct(k['vs_prev'])} vs yesterday, {pct(k['vs_avg'])} vs the previous 6-day average. "
                   f"{k['returning']:.0f}% of orders came from returning customers.", ss["Normal"]),
         Spacer(1, 14), Paragraph("Last 7 days, net sales (USD)", ss["Heading3"]), d,
         Paragraph("Top products", ss["Heading3"]),
         table([["Product", "Units", "Revenue"]] + [[t, v["units"], money(v["rev"])] for t, v in top], [280, 80, 120]),
         Paragraph("Refunds", ss["Heading3"]),
         table([["Order", "Items", "Amount"]] + ([[r["order"], r["items"], money(r["amount"])] for r in refunds]
                                                  or [["-", "No refunds", "-"]]), [80, 300, 100]),
         Spacer(1, 14),
         Paragraph(f"Data cleaning: {cleaned}. Built from {meta['n']:,} orders in {meta['secs']:.1f}s. "
                   "Net sales = items - discounts - refunds, excluding tax and shipping.", ss["Italic"])]
    doc.build(s)
    return True


def slack_payload(k, top, refunds):
    arrow = ":chart_with_upwards_trend:" if k["vs_prev"] >= 0 else ":chart_with_downwards_trend:"
    toptxt = "\n".join(f"{n}. {t}: {v['units']} units, {money(v['rev'])}" for n, (t, v) in enumerate(top, 1))
    return {"text": f"Daily sales report {k['day']:%d %b}: {money(k['net'])} net",
            "blocks": [
                {"type": "header", "text": {"type": "plain_text", "text": f"{STORE_NAME}: {k['day']:%a %d %b}"}},
                {"type": "section", "fields": [
                    {"type": "mrkdwn", "text": f"*Net sales*\n{money(k['net'])} {arrow} {pct(k['vs_prev'])}"},
                    {"type": "mrkdwn", "text": f"*Orders*\n{k['orders']}"},
                    {"type": "mrkdwn", "text": f"*Avg order*\n{money(k['aov'])}"},
                    {"type": "mrkdwn", "text": f"*Refunds*\n{money(k['refunds'])} ({len(refunds)})"}]},
                {"type": "section", "text": {"type": "mrkdwn", "text": f"*Top products*\n{toptxt}"}},
                {"type": "context", "elements": [{"type": "mrkdwn", "text": "Full PDF report sent by email."}]}]}


def build_email(k, top, refunds, pdf_path):
    m = EmailMessage()
    m["Subject"] = f"{STORE_NAME} daily sales: {money(k['net'])} on {k['day']:%a %d %b}"
    m["From"] = os.getenv("REPORT_FROM", "reports@example.com")
    m["To"] = os.getenv("REPORT_TO", "owner@example.com")
    toptxt = "\n".join(f"  {t}: {v['units']} units, {money(v['rev'])}" for t, v in top)
    m.set_content(f"Good morning,\n\nYesterday ({k['day']:%A %d %B}):\n  Net sales: {money(k['net'])} ({pct(k['vs_prev'])} vs day before)\n"
                  f"  Orders: {k['orders']}   Avg order: {money(k['aov'])}\n  Refunds: {money(k['refunds'])} across {len(refunds)}\n\n"
                  f"Top products:\n{toptxt}\n\nFull report attached.\n")
    if pdf_path.exists():
        m.add_attachment(pdf_path.read_bytes(), maintype="application", subtype="pdf", filename="daily_sales_report.pdf")
    return m


def send_all(slack, email):
    url = os.getenv("SLACK_WEBHOOK_URL")
    if url:
        req = urllib.request.Request(url, data=json.dumps(slack).encode(), headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=20)
        print("  Slack message posted")
    else:
        print("  Slack: set SLACK_WEBHOOK_URL to post")
    if os.getenv("SMTP_HOST"):
        with smtplib.SMTP(os.environ["SMTP_HOST"], int(os.getenv("SMTP_PORT", "587"))) as s:
            s.starttls(context=ssl.create_default_context())
            s.login(os.environ["SMTP_USER"], os.environ["SMTP_PASS"])
            s.send_message(email)
        print("  Email sent")
    else:
        print("  Email: set SMTP_HOST, SMTP_USER, SMTP_PASS to send")


# ------------------------------------------------------------------ MAIN
def main():
    live, send = "--live" in sys.argv, "--send" in sys.argv
    OUT.mkdir(exist_ok=True)
    t0 = time.perf_counter()

    print("STEP 1  Getting orders", "from Shopify" if live else "(demo mode, generated test orders)")
    raw = fetch_live() if live else make_demo()
    (OUT / "orders_raw.json").write_text(json.dumps(raw, indent=1))
    print(f"  {len(raw):,} orders received")

    print("STEP 2  Cleaning")
    rows, log = clean(raw)
    for n, v in log.items():
        print(f"  {v:>4}  {n}")
    print(f"  {len(rows):,} valid paid orders")
    with open(OUT / "orders_clean.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["order", "date", "time", "items", "gross", "discount", "refunded", "returning_customer"])
        for r in rows:
            w.writerow([r["name"], r["date"], r["time"], sum(i["qty"] for i in r["items"]), f"{r['gross']:.2f}",
                        f"{r['discount']:.2f}", f"{sum(x['amount'] for x in r['refunds']):.2f}", r["returning"]])

    print("STEP 3  Building the report")
    k, trend, top, refunds = summarise(rows)
    meta = dict(n=len(raw), secs=0.0)
    pdf_path = OUT / "report.pdf"
    build_pdf(k, trend, top, refunds, log, meta, pdf_path)
    slack = slack_payload(k, top, refunds)
    (OUT / "slack_message.json").write_text(json.dumps(slack, indent=1))
    email = build_email(k, top, refunds, pdf_path)
    (OUT / "email.eml").write_bytes(bytes(email))

    meta["secs"] = time.perf_counter() - t0
    (OUT / "report.html").write_text(build_html(k, trend, top, refunds, log, meta), encoding="utf-8")
    build_pdf(k, trend, top, refunds, log, meta, pdf_path)          # rebuild with the final timing
    (OUT / "run_summary.json").write_text(json.dumps(dict(orders=len(raw), seconds=round(meta["secs"], 2),
                                                          net_sales=round(k["net"], 2), day=str(k["day"])), indent=1))
    if send:
        print("STEP 4  Delivering")
        send_all(slack, build_email(k, top, refunds, pdf_path))

    print(f"\n{k['day']:%A}: {money(k['net'])} net, {k['orders']} orders, {money(k['refunds'])} refunded")
    print("=" * 70)
    print(f"It took {meta['secs']:.1f} seconds to run on {len(raw):,} test orders.")
    print("=" * 70)


if __name__ == "__main__":
    main()
