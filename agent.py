"""
Night-chart agent  -  TDS GA6 Q2 "The chart without a CSV"
============================================================
Runs inside GitHub Actions while your laptop is off.

What it does, in plain words:
  1. Opens your GA6 page in a headless Chrome that is already logged in
     (using the login "cookies" you saved once with save_login.py).
  2. Every POLL_SECONDS it clicks "Refresh status" on question 2.
  3. When a chart is open, it opens "Open your chart" and reads the numbers
     in several independent ways:
       a. straight out of the chart library (Chart.js / ECharts / Plotly / Highcharts)
       b. from any JSON the page downloaded
       c. by moving the mouse across the chart and recording every tooltip
          (both HTML tooltips and text drawn on a <canvas>)
       d. (optional) by asking an LLM to read a cleaned-up dump of the page
  4. Writes report.json + README.md + extract.txt, commits and pushes them,
     builds the permalink  https://github.com/<you>/<repo>/blob/<commit>/report.json
  5. Pastes that permalink into the GA6 box and clicks "Submit and grade".
  6. If the score is below 1 it tries the next candidate answer. When the
     best score reaches 1 it writes a DONE file so the night shift stops.

Secrets come from environment variables and are never printed:
  GA6_URL          full URL of your GA6 page
  LOGIN_STATE_B64  output of save_login.py (gzip + base64 of the login state)
  AIPIPE_TOKEN     optional: AI Pipe token for the LLM fallback
  LLM_URL          optional: default https://aipipe.org/openai/v1/chat/completions
  LLM_MODEL        optional: default gpt-4.1-mini
  RUN_MINUTES      how long one run keeps watching (default 340)
  POLL_SECONDS     default 30
  MODE             "watch" (default) or "check" (login test only)
  TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID   optional: send progress messages to Telegram
"""

import base64
import gzip
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin, urlparse, parse_qs

from playwright.sync_api import sync_playwright

GA6_URL = os.environ.get("GA6_URL", "").strip()
MODE = os.environ.get("MODE", "watch").strip() or "watch"
RUN_MINUTES = float(os.environ.get("RUN_MINUTES", "340"))
POLL_SECONDS = float(os.environ.get("POLL_SECONDS", "30"))
QUESTION_TITLE = "The chart without a CSV"
NO_CHART_TEXT = "No chart currently available"
HEARTBEAT_MINUTES = float(os.environ.get("HEARTBEAT_MINUTES", "30"))
IST = timezone(timedelta(hours=5, minutes=30))

CODE_RE = re.compile(r"\bD\d{1,3}\b")
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
NUM_RE = re.compile(r"(-?\$?\s?\d[\d,]*(?:\.\d+)?)(\s?[kKmMbB]\b)?")
OTHER_SERIES = ("cost", "expense", "profit", "target", "forecast", "budget",
                "units", "orders", "margin", "avg", "average", "previous", "last year")

SECRETS = []  # strings we must never print or publish


def log(msg):
    for s in SECRETS:
        if s:
            msg = msg.replace(s, "[hidden]")
    msg = EMAIL_RE.sub("[email]", msg)
    print(f"[{datetime.now(timezone.utc):%H:%M:%S}] {msg}", flush=True)


def mask(value):
    """Tell GitHub Actions to hide this value in logs, and remember it."""
    if value and value not in SECRETS:
        SECRETS.append(value)
        print(f"::add-mask::{value}", flush=True)


def scrub(text):
    for s in SECRETS:
        if s:
            text = text.replace(s, "[hidden]")
    text = EMAIL_RE.sub("[email]", text)
    text = re.sub(r"quizSign=[^&\s\"']+", "quizSign=[hidden]", text)
    return text


_LAST_SENT = {}


def notify(msg):
    """Log the message and also send it to Telegram (if the two secrets are set).
    The same message is sent at most once every 30 minutes, so errors don't spam."""
    log(msg)
    if time.time() - _LAST_SENT.get(msg, 0) < 1800:
        return
    _LAST_SENT[msg] = time.time()
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat:
        return
    mask(token)
    run = os.environ.get("GITHUB_RUN_NUMBER", "")
    text = scrub(f"🤖 GA6 chart robot{(' #' + run) if run else ''}\n{msg}")[:4000]
    data = json.dumps({"chat_id": chat, "text": text, "disable_web_page_preview": True}).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=data,
                                 headers={"Content-Type": "application/json"})
    try:
        urllib.request.urlopen(req, timeout=20).read()
    except Exception as e:
        log(f"Telegram message failed: {type(e).__name__}")


# --------------------------------------------------------------------------
# Browser hooks: record every piece of text drawn on a <canvas>, frame by frame
# --------------------------------------------------------------------------
CANVAS_HOOK = r"""
(() => {
  window.__frames = []; let cur = [];
  const push = () => { if (cur.length) { window.__frames.push(cur); cur = [];
                       if (window.__frames.length > 30000) window.__frames.shift(); } };
  const P = CanvasRenderingContext2D.prototype;
  const oc = P.clearRect;
  P.clearRect = function (...a) { push(); return oc.apply(this, a); };
  for (const fn of ['fillText', 'strokeText']) {
    const orig = P[fn];
    P[fn] = function (t, ...a) { try { cur.push(String(t)); } catch (e) {} return orig.call(this, t, ...a); };
  }
  window.__flush = () => { push(); return window.__frames; };
})();
"""

COLLECT_JS = r"""
() => {
  const out = {series: [], notes: [], d3: [], attrs: [], scripts: [], text: ''};
  const arr = v => Array.from(v || []);
  const push = (src, name, labels, values) =>
    out.series.push({src, name: String(name ?? ''), labels: arr(labels).map(x => String(x ?? '')),
                     values: arr(values).map(v => (v === null || v === undefined) ? null : v)});
  // Chart.js
  try { if (window.Chart && Chart.instances) {
    for (const c of Object.values(Chart.instances)) {
      const d = c.data || (c.config && c.config.data) || {};
      for (const ds of (d.datasets || [])) {
        const data = arr(ds.data);
        const vals = data.map(v => (v && typeof v === 'object') ? (v.y ?? v.value ?? v.revenue ?? null) : v);
        const labs = (d.labels && d.labels.length) ? d.labels
                   : data.map(v => (v && typeof v === 'object') ? (v.x ?? v.label ?? v.date ?? '') : '');
        push('chartjs', ds.label, labs, vals);
      }
    } } } catch (e) { out.notes.push('chartjs: ' + e); }
  // ECharts
  try { if (window.echarts) {
    document.querySelectorAll('[_echarts_instance_]').forEach(el => {
      const ch = echarts.getInstanceByDom(el); if (!ch) return;
      const o = ch.getOption();
      const xa = (o.xAxis || [])[0] || {}, ya = (o.yAxis || [])[0] || {};
      const cats = xa.data || ya.data || [];
      (o.series || []).forEach(s => {
        const labs = [], vals = [];
        (s.data || []).forEach((v, i) => {
          let lab = cats[i], val = v;
          if (Array.isArray(v)) { lab = v[0]; val = v[1]; }
          else if (v && typeof v === 'object') {
            if (Array.isArray(v.value)) { lab = v.value[0]; val = v.value[1]; }
            else { val = v.value; lab = v.name ?? lab; }
          }
          labs.push(lab && typeof lab === 'object' ? (lab.value ?? '') : lab); vals.push(val);
        });
        push('echarts', s.name, labs, vals);
      });
      if (o.dataset) out.notes.push('echarts dataset: ' + JSON.stringify(o.dataset).slice(0, 20000));
    }); } } catch (e) { out.notes.push('echarts: ' + e); }
  // Plotly
  try { document.querySelectorAll('.js-plotly-plot').forEach(el => (el.data || []).forEach(t => {
      const h = t.orientation === 'h';
      push('plotly', t.name, h ? t.y : t.x, h ? t.x : t.y);
      out.notes.push('plotly extras: ' + JSON.stringify({customdata: t.customdata, hovertext: t.hovertext,
                     text: t.text, hovertemplate: t.hovertemplate}).slice(0, 10000));
    })); } catch (e) { out.notes.push('plotly: ' + e); }
  // Highcharts
  try { if (window.Highcharts) (Highcharts.charts || []).forEach(c => c && c.series.forEach(s =>
      push('highcharts', s.name, s.points.map(p => p.category ?? p.name ?? p.x), s.points.map(p => p.y)))); }
  catch (e) { out.notes.push('highcharts: ' + e); }
  // D3-style data bound to SVG elements
  try { const seen = new Set();
    document.querySelectorAll('svg *').forEach(el => {
      if (el.__data__ !== undefined && el.__data__ !== null && typeof el.__data__ === 'object') {
        try { seen.add(JSON.stringify(el.__data__).slice(0, 400)); } catch (e) {} } });
    out.d3 = Array.from(seen).slice(0, 800); } catch (e) {}
  // attributes that often carry values
  try { const seen = new Set();
    document.querySelectorAll('[aria-label],[data-value],[data-date],[data-revenue],[title],title,desc').forEach(el => {
      const bits = [];
      for (const a of el.attributes || []) if (/^(aria-label|title|data-)/.test(a.name)) bits.push(a.name + '=' + a.value);
      if (['title', 'desc'].includes(el.tagName.toLowerCase())) bits.push(el.textContent);
      if (bits.length) seen.add(bits.join(' | ').slice(0, 400)); });
    out.attrs = Array.from(seen).slice(0, 1500); } catch (e) {}
  out.scripts = Array.from(document.querySelectorAll('script:not([src])')).map(s => s.textContent.slice(0, 40000));
  out.scriptSrcs = Array.from(document.querySelectorAll('script[src]')).map(s => s.src);
  out.text = (document.body && document.body.innerText || '').slice(0, 30000);
  return out;
}
"""

TOOLTIP_WATCH_JS = r"""
() => {
  window.__tips = [];
  const grab = n => { if (!n) return; if (n.nodeType !== 1) n = n.parentElement; if (!n) return;
    const t = (n.innerText || n.textContent || '').trim();
    if (t && t.length < 400 && window.__tips[window.__tips.length - 1] !== t) window.__tips.push(t); };
  new MutationObserver(ms => ms.forEach(m => {
    if (m.type === 'characterData') grab(m.target);
    else if (m.type === 'attributes') grab(m.target);
    else m.addedNodes.forEach(grab);
  })).observe(document.body, {subtree: true, childList: true, characterData: true,
                               attributes: true, attributeFilter: ['style', 'class', 'opacity']});
}
"""


# --------------------------------------------------------------------------
# Small helpers for turning text into numbers
# --------------------------------------------------------------------------
def to_number(v):
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().replace("$", "").replace(",", "").replace(" ", "")
    try:
        return float(s)
    except ValueError:
        return None


def money_in(line):
    """Exact numbers in a line of text. Skips '12.3k' style rounded values."""
    found = []
    for m in NUM_RE.finditer(CODE_RE.sub(" ", line)):
        if m.group(2):  # k / M / B suffix -> not exact
            continue
        n = to_number(m.group(1))
        if n is not None:
            found.append(n)
    return found


def parse_sequences(sequences):
    """sequences = list of lists of strings (one list per tooltip / canvas frame)."""
    strong, weak = defaultdict(Counter), defaultdict(Counter)
    for seq in sequences:
        code = None
        for chunk in seq:
            for line in re.split(r"[\r\n]+", str(chunk)):
                m = CODE_RE.search(line)
                if m:
                    code = m.group(0)
                if not code:
                    continue
                nums = money_in(line)
                if not nums:
                    continue
                low = line.lower()
                if "revenue" in low:
                    strong[code][int(round(nums[-1]))] += 1
                elif not any(w in low for w in OTHER_SERIES) and len(nums) == 1:
                    weak[code][int(round(nums[0]))] += 1
    values = {}
    for code in set(strong) | set(weak):
        src = strong[code] if strong[code] else weak[code]
        values[code] = src.most_common(1)[0][0]
    return values


def series_candidates(series):
    """Turn library series into {code: value} dicts, revenue-named ones first."""
    cands = []
    for s in series:
        vals = {}
        for lab, v in zip(s["labels"], s["values"]):
            m = CODE_RE.search(lab)
            n = to_number(v)
            if m and n is not None:
                vals[m.group(0)] = int(round(n))
        if vals:
            name = s["name"].lower()
            rank = 0 if "revenue" in name else (2 if any(w in name for w in OTHER_SERIES) else 1)
            cands.append((rank, f"library:{s['src']}:{s['name']}", vals))
    cands.sort(key=lambda c: (c[0], -len(c[2])))
    return [(label, vals) for _, label, vals in cands]


def json_candidates(obj, found=None, path="json"):
    """Find {code: number} maps or [{code-ish, number}] lists anywhere in JSON."""
    if found is None:
        found = []
    if isinstance(obj, dict):
        direct = {k: int(round(to_number(v))) for k, v in obj.items()
                  if CODE_RE.fullmatch(str(k)) and to_number(v) is not None}
        if len(direct) >= 3:
            found.append((path, direct))
        for k, v in obj.items():
            json_candidates(v, found, f"{path}.{k}")
    elif isinstance(obj, list):
        dicts = [x for x in obj if isinstance(x, dict)]
        if len(dicts) >= 3:
            keys = set().union(*[d.keys() for d in dicts])
            code_keys = [k for k in keys if sum(bool(CODE_RE.fullmatch(str(d.get(k, "")))) for d in dicts) >= len(dicts) * 0.8]
            num_keys = [k for k in keys if sum(to_number(d.get(k)) is not None for d in dicts) >= len(dicts) * 0.8]
            num_keys.sort(key=lambda k: (0 if "rev" in str(k).lower() else 1))
            for ck in code_keys:
                for nk in num_keys:
                    vals = {d[ck]: int(round(to_number(d[nk]))) for d in dicts
                            if CODE_RE.fullmatch(str(d.get(ck, ""))) and to_number(d.get(nk)) is not None}
                    if vals:
                        found.append((f"{path}[{ck}->{nk}]", vals))
        for i, x in enumerate(obj[:2000]):
            json_candidates(x, found, f"{path}[{i}]")
    return found


def find_assignment_id(texts):
    pats = [
        r"\"assignment\"\s*:\s*\"([^\"]{3,80})\"",
        r"(?i)assignment\s*(?:id)?\s*[:#=]\s*([A-Za-z0-9][A-Za-z0-9_.:-]{2,79})",
        r"(?i)\bID\s*[:#=]\s*([A-Za-z0-9][A-Za-z0-9_.:-]{2,79})",
    ]
    for p in pats:
        for t in texts:
            m = re.search(p, t or "")
            if m and "@" not in m.group(1):
                return m.group(1)
    return None


def ask_llm(dump):
    token = os.environ.get("AIPIPE_TOKEN", "").strip()
    if not token:
        return None
    url = os.environ.get("LLM_URL", "https://aipipe.org/openai/v1/chat/completions")
    body = {
        "model": os.environ.get("LLM_MODEL", "gpt-4.1-mini"),
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content":
             "You extract data from a dump of a web page that shows an interactive revenue chart. "
             "Return ONLY JSON: {\"assignment\": \"<the assignment ID shown on the page>\", "
             "\"values\": {\"D01\": 12345, ...}} with every date code and its EXACT revenue as a "
             "whole-dollar integer. Use exact values (tooltips / raw data), never axis ticks or "
             "rounded '12.3k' labels. Ignore non-revenue series such as cost or target."},
            {"role": "user", "content": dump[:150000]},
        ],
    }
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json",
                                          "Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=180) as r:
            content = json.loads(r.read())["choices"][0]["message"]["content"]
        data = json.loads(content)
        vals = {k: int(round(to_number(v))) for k, v in (data.get("values") or {}).items()
                if CODE_RE.fullmatch(k) and to_number(v) is not None}
        return {"assignment": data.get("assignment"), "values": vals}
    except Exception as e:
        log(f"LLM fallback failed: {type(e).__name__}")
        return None


# --------------------------------------------------------------------------
# Reading the chart page
# --------------------------------------------------------------------------
def hover_sweep(chart):
    chart.evaluate(TOOLTIP_WATCH_JS)
    for el in chart.locator("canvas, svg").all():
        try:
            el.scroll_into_view_if_needed(timeout=3000)
            box = el.bounding_box()
        except Exception:
            continue
        if not box or box["width"] < 150 or box["height"] < 80:
            continue
        for fy in (0.15, 0.3, 0.45, 0.6, 0.75, 0.9):
            y = box["y"] + box["height"] * fy
            x = box["x"] + 2
            while x < box["x"] + box["width"] - 2:
                chart.mouse.move(x, y)
                x += 3
            chart.wait_for_timeout(100)
    tips = chart.evaluate("() => window.__tips || []")
    frames = chart.evaluate("() => window.__flush ? window.__flush() : []")
    return tips, frames


def read_chart(context, chart_url):
    """Returns (assignment_id, [ (label, values_dict), ... ] in priority order)."""
    captured = []

    def on_response(resp):
        try:
            ct = (resp.headers or {}).get("content-type", "")
            if any(k in ct for k in ("json", "csv", "text/plain", "javascript")):
                body = resp.text()
                if len(body) < 2_000_000:
                    captured.append((urlparse(resp.url).path, ct, body))
        except Exception:
            pass

    chart = context.new_page()
    chart.on("response", on_response)
    chart.goto(chart_url, wait_until="networkidle", timeout=90000)
    chart.wait_for_timeout(5000)  # let animations finish

    info = chart.evaluate(COLLECT_JS)
    tips, frames = hover_sweep(chart)
    info_after = chart.evaluate(COLLECT_JS)  # some charts build data lazily
    chart.close()

    candidates = []
    # a. chart library
    candidates += series_candidates(info["series"] + info_after["series"])
    # b. downloaded JSON / inline scripts
    for path, ct, body in captured:
        try:
            for label, vals in json_candidates(json.loads(body), path=path):
                candidates.append((f"network:{label}", vals))
        except Exception:
            pass
    for i, sc in enumerate(info["scripts"]):
        for m in re.finditer(r"(\{[^{}]*\"D\d{1,3}\"\s*:\s*-?\d[^{}]*\}|\[\s*\{.*?\}\s*\])", sc, re.S):
            try:
                for label, vals in json_candidates(json.loads(m.group(1)), path=f"script{i}"):
                    candidates.append((f"script:{label}", vals))
            except Exception:
                pass
    # c. tooltips (HTML) and canvas-drawn text
    tip_vals = parse_sequences([[t] for t in tips])
    if tip_vals:
        candidates.append(("tooltips:html", tip_vals))
    if frames:
        freq = Counter(s for f in frames for s in set(f))
        common = {s for s, c in freq.items() if len(frames) >= 10 and c > 0.3 * len(frames)}
        seqs = []
        for f in frames:
            for i, s in enumerate(f):
                if s not in common:
                    # keep the few strings drawn just before it: the tooltip title (e.g. "D05")
                    # is often identical to an axis label, so it looks "common"
                    seqs.append(f[max(0, i - 3):i + 1])
        canvas_vals = parse_sequences(seqs)
        if canvas_vals:
            candidates.append(("tooltips:canvas", canvas_vals))
    d3_vals = parse_sequences([[s] for s in info["d3"] + info["attrs"]])
    if d3_vals:
        candidates.append(("svg-data/attributes", d3_vals))

    texts = [info["text"]] + [b for _, _, b in captured] + info["scripts"]
    assignment = find_assignment_id(texts)

    # d. LLM reads everything (also used to find the assignment ID if regexes failed)
    dump = scrub("\n\n".join([
        "PAGE TEXT:\n" + info["text"],
        "LIBRARY SERIES:\n" + json.dumps(info["series"] + info_after["series"])[:40000],
        "HTML TOOLTIPS SEEN WHILE HOVERING:\n" + "\n---\n".join(dict.fromkeys(tips))[:30000],
        "CANVAS TEXT (non-axis) WHILE HOVERING:\n" + "\n".join(
            " | ".join(f) for f in list(dict.fromkeys(tuple(x) for x in frames))[:3000])[:30000],
        "SVG DATA:\n" + "\n".join(info["d3"] + info["attrs"])[:20000],
        "NOTES:\n" + "\n".join(info["notes"])[:20000],
        "NETWORK:\n" + "\n".join(f"{p} {ct}\n{b[:20000]}" for p, ct, b in captured)[:40000],
        "INLINE SCRIPTS:\n" + "\n".join(info["scripts"])[:40000],
    ]))
    llm = ask_llm(dump) if (os.environ.get("AIPIPE_TOKEN") and (not candidates or not assignment)) else None
    if llm:
        if llm["values"]:
            candidates.append(("llm", llm["values"]))
        if not assignment and llm.get("assignment"):
            assignment = llm["assignment"]

    # remove duplicates, most complete first
    seen, unique = set(), []
    for label, vals in candidates:
        key = json.dumps(vals, sort_keys=True)
        if key not in seen:
            seen.add(key)
            unique.append((label, vals))
    if unique:
        top = max(len(v) for _, v in unique)
        unique = [c for c in unique if len(c[1]) >= 0.9 * top] + [c for c in unique if len(c[1]) < 0.9 * top]
    for label, vals in unique:
        log(f"candidate {label}: {len(vals)} dates")
    return assignment, unique, dump


# --------------------------------------------------------------------------
# GitHub publishing
# --------------------------------------------------------------------------
def heartbeat(stats):
    """Every HEARTBEAT_MINUTES: a short health report to Telegram, like a fitness tracker."""
    now = time.time()
    fmt = lambda t: datetime.fromtimestamp(t, IST).strftime("%I:%M %p") if t else "never"
    total = stats["period_ok"] + stats["period_fail"]
    expected = int((now - stats["period_start"]) / (POLL_SECONDS + 4))  # +~4 s for click/refresh
    healthy = stats["period_ok"] > 0 and stats["period_fail"] <= max(1, total // 10)
    up_min = int((now - stats["start"]) / 60)
    notify("💓 Heartbeat - monitoring " + ("healthy" if healthy else "having PROBLEMS") + "\n"
           f"Period: {fmt(stats['period_start'])} - {fmt(now)} IST\n"
           f"Checks: {stats['period_ok']} ok, {stats['period_fail']} failed (about {expected} expected)\n"
           f"Last successful check: {fmt(stats['last_ok'])} IST\n"
           f"Chart: {stats['chart']}\n"
           f"Question 2 best score: {stats['score'] if stats['score'] is not None else '?'}/1\n"
           f"Uptime this run: {up_min // 60}h {up_min % 60}m | lifetime checks: {stats['ok']}")
    stats.update(period_start=now, period_ok=0, period_fail=0)


def git(*args):
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout.strip()


def publish(assignment, values, source_label):
    report = {"assignment": assignment,
              "values": {k: int(values[k]) for k in sorted(values, key=lambda c: int(c[1:]))}}
    with open("report.json", "w") as f:
        json.dump(report, f, indent=2)
    with open("README.md", "w") as f:
        f.write(f"# GA6 night chart report\n\nAssignment: `{assignment}`\n\n"
                f"Extracted automatically at {datetime.now(timezone.utc).isoformat()} by a GitHub Actions "
                f"agent (headless Chromium + Playwright). Method used for this commit: `{source_label}`.\n\n"
                f"Dates extracted: {len(report['values'])}. See `extract.txt` for the full script and "
                f"how to reproduce it.\n")
    with open(__file__) as src, open("extract.txt", "w") as f:
        f.write("HOW TO REPRODUCE\n================\n"
                "1. Save a logged-in browser state with save_login.py.\n"
                "2. Put GA6_URL and LOGIN_STATE_B64 in GitHub Actions secrets.\n"
                "3. Run .github/workflows/night-watch.yml. It polls GA6, opens the chart,\n"
                "   reads exact revenue from the chart library / network data / tooltips,\n"
                "   writes report.json, commits, and submits the commit permalink.\n\n"
                "EXTRACTION SCRIPT (agent.py)\n============================\n\n")
        f.write(src.read())
    git("add", "report.json", "README.md", "extract.txt")
    try:
        git("commit", "-m", f"report for {assignment} ({source_label})")
    except subprocess.CalledProcessError:
        log("nothing new to commit (same answer as before)")
    try:
        git("pull", "--rebase", "-q")
    except subprocess.CalledProcessError:
        pass
    git("push", "-q")
    sha = git("rev-parse", "HEAD")
    repo = os.environ.get("GITHUB_REPOSITORY") or git("config", "--get", "remote.origin.url")
    repo = re.sub(r"^.*github\.com[:/]|\.git$", "", repo)
    link = f"https://github.com/{repo}/blob/{sha}/report.json"
    log(f"published {link}")
    time.sleep(5)
    return link


def mark_done():
    with open("DONE", "w") as f:
        f.write(datetime.now(timezone.utc).isoformat() + "\n")
    git("add", "DONE")
    git("commit", "-m", "best score reached 1 - stop watching")
    try:
        git("pull", "--rebase", "-q")
    except subprocess.CalledProcessError:
        pass
    git("push", "-q")


# --------------------------------------------------------------------------
# The GA6 page
# --------------------------------------------------------------------------
def question_block(page):
    """The card of question 2 only. Tries several ways, smallest container first:
    1. closest container around the title that also shows 'Best score' / the chart status
    2. closest container around the title with a Refresh / Submit / Check button
    3. (old way) any container around the title with a Submit button"""
    titles = [
        f"//*[text()[contains(normalize-space(.), '{QUESTION_TITLE}')]]",   # any text node of the element
        f"//*[contains(normalize-space(.), '{QUESTION_TITLE}') and not(*[contains(normalize-space(.), '{QUESTION_TITLE}')])]",
    ]
    marks = ("Best score", NO_CHART_TEXT, "Refresh status", "Submit and grade", "Open your chart")
    conds = [f"contains(normalize-space(.), '{m}')" for m in marks]
    conds += [f".//*[self::button or self::a or self::input][contains(normalize-space(.), '{b}') or contains(@value, '{b}')]"
              for b in ("Refresh", "Submit", "Check")]
    for title in titles:
        for cond in conds:
            loc = page.locator(f"xpath=({title})[1]/ancestor-or-self::*[{cond}][1]")
            try:
                if loc.count():
                    block = loc.first
                    text = block.inner_text()
                    marks = text.count("(1 mark)") + text.count(" marks)")
                    if QUESTION_TITLE in text and (marks <= 1 or text.count("Best score") <= 1) \
                            and "Check all" not in text:
                        return block
            except Exception:
                continue
    loc = page.locator(f"xpath={titles[0]}/ancestor::*[.//button[contains(normalize-space(.), 'Submit')]][1]")
    return loc.first if loc.count() else None


def best_score(block):
    m = re.search(r"Best score:\s*([\d.]+)", block.inner_text())
    return float(m.group(1)) if m else None


def chart_link(block, page=None):
    for scope in [block] + ([page] if page is not None else []):
        if scope is None:
            continue
        for sel in ("a:has-text('Open your chart')", "a[href*='questionData'][href*='night-chart']",
                    "a[href*='questionData']"):
            link = scope.locator(sel)
            if link.count():
                return link.first
    return None


def submit(page, link):
    block = question_block(page)
    box = block.locator("input[type='url']")
    if not box.count():
        box = block.locator("input[placeholder*='github' i], input[placeholder*='permalink' i], "
                            "input[aria-label*='permalink' i]")
    if not box.count():
        box = block.locator("input[type='text'], input:not([type]), textarea")
    box.last.fill(link)
    btn = block.get_by_role("button", name=re.compile(r"Submit", re.I))
    if not btn.count():
        btn = block.get_by_role("button", name=re.compile(r"grade|Check", re.I))
    btn.first.click()
    page.wait_for_timeout(15000)
    block = question_block(page)
    for line in block.inner_text().splitlines():
        if "score" in line.lower() or "correct" in line.lower() or "wrong" in line.lower():
            log("GA6 says: " + line.strip()[:200])
    return best_score(block)


def open_ga6(page):
    page.goto(GA6_URL, wait_until="networkidle", timeout=90000)
    try:  # questions may appear only after the page checks the login; wait up to 30 s
        page.get_by_text(QUESTION_TITLE).first.wait_for(timeout=30000)
    except Exception:
        pass
    page.wait_for_timeout(3000)
    for _ in range(3):
        block = question_block(page)
        if block:
            block.scroll_into_view_if_needed()
            return block
        page.mouse.wheel(0, 4000)
        page.wait_for_timeout(2000)
    return None


def main():
    if not GA6_URL or not os.environ.get("LOGIN_STATE_B64"):
        sys.exit("Missing GA6_URL or LOGIN_STATE_B64 secret.")
    mask(GA6_URL)
    state_path = "/tmp/login_state.json"
    with open(state_path, "wb") as f:
        f.write(gzip.decompress(base64.b64decode(os.environ["LOGIN_STATE_B64"])))

    deadline = time.time() + RUN_MINUTES * 60
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=["--disable-blink-features=AutomationControlled"])
        context = browser.new_context(storage_state=state_path, viewport={"width": 1400, "height": 1000})
        context.add_init_script(CANVAS_HOOK)
        page = context.new_page()

        block = open_ga6(page)
        if not block:
            body = page.locator("body").inner_text() if page.locator("body").count() else ""
            if QUESTION_TITLE in body:
                notify("❌ I can see question 2's title but could not pick out its box. "
                       "This is a code problem, not login. Send the Actions log to Claude.")
                sys.exit(1)
            seen = scrub(re.sub(r"\s+", " ", body))[:400]
            buttons = scrub(", ".join(b.strip() for b in page.locator("button, a").all_inner_texts() if b.strip())[:300])
            notify(f"🔍 What the robot sees -> URL: {urlparse(page.url).netloc}{urlparse(page.url).path} | "
                   f"title: {page.title()[:80]} | text: {seen} | buttons/links: {buttons}")
            notify("❌ Could not find question 2 on the GA6 page. Most likely the saved login has expired "
                "-> run save_login.py again and update LOGIN_STATE_B64.")
            sys.exit(1)
        notify(f"✅ On duty. Logged in OK, question 2 found. Best score now: {best_score(block)}. "
               f"Checking every {int(POLL_SECONDS)}s for the next {int(RUN_MINUTES)} min.")
        if MODE == "check":
            status = "NO chart open" if NO_CHART_TEXT in block.inner_text() else "chart MAY be open"
            notify(f"Login check finished. Status: {status}.")
            return

        tried = set()
        last_reload = time.time()
        stats = {"ok": 0, "fail": 0, "last_ok": None, "chart": "Unavailable", "score": best_score(block),
                 "start": time.time(), "period_start": time.time(), "period_ok": 0, "period_fail": 0}
        last_beat = time.time()
        while time.time() < deadline:
            if time.time() - last_beat >= HEARTBEAT_MINUTES * 60:
                heartbeat(stats)
                last_beat = time.time()
            try:
                if time.time() - last_reload > 600:  # reload every 10 min to keep the session fresh
                    block = open_ga6(page)
                    last_reload = time.time()
                    if not block:
                        notify("⚠️ Lost question 2 on the GA6 page (login expired?). Retrying in a minute. "
                               "If this repeats, run save_login.py again and update LOGIN_STATE_B64.")
                        time.sleep(60)
                        continue
                block = question_block(page)
                if block is None:
                    block = open_ga6(page)
                    last_reload = time.time()
                    if block is None:
                        raise RuntimeError("question 2 box not found")
                score = best_score(block)
                if score is not None and score >= 1:
                    notify("🏆 Best score is already 1. Marking DONE, robot stops.")
                    mark_done()
                    return
                refresh = block.get_by_role("button", name=re.compile("Refresh", re.I))
                if not refresh.count():
                    refresh = block.get_by_text(re.compile(r"Refresh status", re.I))
                try:
                    if refresh.count() and refresh.first.is_visible():
                        refresh.first.click(timeout=3000)
                        page.wait_for_timeout(3000)
                except Exception:
                    pass  # no clickable Refresh button (e.g. chart already open) -> just look at the page
                block = question_block(page)
                if block is None:
                    block = open_ga6(page)
                    last_reload = time.time()
                    if block is None:
                        raise RuntimeError("question 2 box not found after refresh")
                stats["score"] = best_score(block)
                stats["ok"] += 1
                stats["period_ok"] += 1
                stats["last_ok"] = time.time()
                if NO_CHART_TEXT in block.inner_text():
                    stats["chart"] = "Unavailable"
                    time.sleep(POLL_SECONDS)
                    continue
                stats["chart"] = "OPEN"

                link_el = chart_link(block, page)
                if not link_el:
                    notify("🔍 Question 2 no longer says 'No chart', but I can't find the chart link. It says: "
                           + scrub(re.sub(r"\s+", " ", block.inner_text()))[:600])
                    time.sleep(POLL_SECONDS)
                    continue
                url = urljoin(page.url, link_el.get_attribute("href"))
                for vals in parse_qs(urlparse(url).query).values():
                    for v in vals:
                        mask(v)
                notify("📈 Chart is OPEN! Reading it now...")
                assignment, candidates, dump = read_chart(context, url)
                if not assignment:
                    notify("⚠️ Could not find the assignment ID on the chart page; will retry.")
                    time.sleep(POLL_SECONDS)
                    continue
                mask_free = [c for c in candidates if json.dumps(c[1], sort_keys=True) not in tried]
                if not mask_free:
                    # every library/tooltip answer already failed -> ask the LLM even if we have data
                    llm = ask_llm(dump)
                    if llm and llm["values"] and json.dumps(llm["values"], sort_keys=True) not in tried:
                        mask_free = [("llm", llm["values"])]
                if not mask_free:
                    notify("⚠️ No new candidate answers. Waiting and re-reading the chart.")
                    time.sleep(POLL_SECONDS * 2)
                    continue
                label, values = mask_free[0]
                tried.add(json.dumps(values, sort_keys=True))
                notify(f"📝 Submitting answer from {label} with {len(values)} dates.")
                link = publish(assignment, values, label)
                score = submit(page, link)
                notify(f"🎯 Submitted {link}\nBest score after submit: {score}" + (" 🎉" if score and score >= 1 else ""))
                if score is not None and score >= 1:
                    mark_done()
                    return
            except Exception as e:
                stats["fail"] += 1
                stats["period_fail"] += 1
                notify(f"⚠️ Error ({type(e).__name__}): {scrub(str(e))[:300]} - continuing.")
                time.sleep(POLL_SECONDS)
        heartbeat(stats)
        notify("🔁 Shift over (no chart yet). Handing over to a fresh run.")
        browser.close()


if __name__ == "__main__":
    main()
