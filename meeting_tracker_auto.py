import csv
import hashlib
import html
import io
import os
import re
import secrets
import smtplib
import sqlite3
import threading
import time
from datetime import date, datetime
from email.message import EmailMessage
from http.cookies import SimpleCookie
from urllib.parse import parse_qs
from wsgiref.simple_server import make_server

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "university_meetings_auto.db")
DEFAULT_USER = "john"
DEFAULT_PASS = "john2026"
AUTO_CHECK_INTERVAL_SECONDS = 300  # 5 minutes

SESSIONS = {}  # token -> username


def get_conn():
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def hash_pw(password):
    return hashlib.sha256(password.encode("utf-8")).hexdigest()


def init_db():
    with get_conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'admin'
            );

            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS meetings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                meeting_date TEXT NOT NULL,
                department TEXT NOT NULL DEFAULT 'Department of Information Technology',
                chairperson TEXT NOT NULL DEFAULT '',
                attendees TEXT NOT NULL DEFAULT '',
                agenda TEXT NOT NULL DEFAULT '',
                minutes_text TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS action_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                meeting_id INTEGER NOT NULL,
                task TEXT NOT NULL,
                assignee TEXT NOT NULL DEFAULT '',
                assignee_email TEXT NOT NULL DEFAULT '',
                due_date TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'Pending',
                reminder_sent INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (meeting_id) REFERENCES meetings(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS automation_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_time TEXT NOT NULL,
                event_type TEXT NOT NULL,
                details TEXT NOT NULL
            );
            """
        )
        conn.execute(
            "INSERT OR IGNORE INTO users (username, password_hash, role) VALUES (?, ?, 'admin')",
            (DEFAULT_USER, hash_pw(DEFAULT_PASS)),
        )
        defaults = {
            "smtp_host": "smtp.gmail.com",
            "smtp_port": "587",
            "smtp_user": "",
            "smtp_pass": "",
            "auto_email_enabled": "0",
            "auto_extract_enabled": "1",
            "last_scan_time": "Never",
        }
        for k, v in defaults.items():
            conn.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (k, v))


def get_settings():
    with get_conn() as conn:
        rows = conn.execute("SELECT key, value FROM settings").fetchall()
    return {r["key"]: r["value"] for r in rows}


def set_setting(key, value):
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value)),
        )


def log_event(event_type, details):
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO automation_logs (event_time, event_type, details) VALUES (?, ?, ?)",
            (now, event_type, details),
        )


def extract_actions_from_minutes(minutes_text):
    """
    Auto-parses lines starting with ACTION:, TODO:, or ASSIGNED:
    Example: ACTION: Finalize alumni DB schema | Owner: Amare | Due: 2026-12-25 | Email: a@example.com
    """
    extracted = []
    if not minutes_text:
        return extracted
    for raw_line in minutes_text.splitlines():
        line = raw_line.strip()
        m = re.match(r"^(?:ACTION|TODO|ASSIGNED)\s*[:\-]\s*(.+)$", line, flags=re.IGNORECASE)
        if not m:
            continue
        body = m.group(1)
        parts = [p.strip() for p in body.split("|")]
        task = parts[0]
        assignee, due_date, email_addr = "", "", ""
        for p in parts[1:]:
            if re.match(r"^(owner|assignee|to)\s*:", p, re.I):
                assignee = p.split(":", 1)[1].strip()
            elif re.match(r"^due\s*:", p, re.I):
                due_date = p.split(":", 1)[1].strip()
            elif re.match(r"^email\s*:", p, re.I):
                email_addr = p.split(":", 1)[1].strip()
        if not due_date:
            dm = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", body)
            if dm:
                due_date = dm.group(1)
        if not email_addr:
            em = re.search(r"[\w\.-]+@[\w\.-]+\.\w+", body)
            if em:
                email_addr = em.group(0)
        if task:
            extracted.append((task, assignee, email_addr, due_date))
    return extracted


def send_email_smtp(to_addr, subject, body, settings):
    if not (settings.get("smtp_user") and settings.get("smtp_pass") and to_addr):
        return False, "SMTP credentials or recipient missing"
    try:
        msg = EmailMessage()
        msg["From"] = settings["smtp_user"]
        msg["To"] = to_addr
        msg["Subject"] = subject
        msg.set_content(body)
        host = settings.get("smtp_host") or "smtp.gmail.com"
        port = int(settings.get("smtp_port") or 587)
        with smtplib.SMTP(host, port, timeout=15) as server:
            server.starttls()
            server.login(settings["smtp_user"], settings["smtp_pass"])
            server.send_message(msg)
        return True, "Sent"
    except Exception as exc:
        return False, str(exc)


def run_automation_cycle():
    """Marks overdue items and sends automated reminder emails if enabled."""
    today_str = date.today().isoformat()
    settings = get_settings()
    overdue_count = 0
    emailed_count = 0

    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT a.id, a.task, a.assignee, a.assignee_email, a.due_date, a.reminder_sent,
                   m.title AS meeting_title, m.meeting_date
            FROM action_items a
            JOIN meetings m ON m.id = a.meeting_id
            WHERE a.status != 'Completed' AND a.due_date != '' AND a.due_date < ?
            """,
            (today_str,),
        ).fetchall()

        for r in rows:
            overdue_count += 1
            if settings.get("auto_email_enabled") == "1" and r["assignee_email"] and r["reminder_sent"] == 0:
                subj = f"[OVERDUE] Action Item: {r['task']}"
                body = (
                    f"Hello {r['assignee'] or 'Team Member'},\n\n"
                    f"This is an automated reminder from the University Meeting Tracker.\n\n"
                    f"Meeting: {r['meeting_title']} ({r['meeting_date']})\n"
                    f"Task: {r['task']}\n"
                    f"Due Date: {r['due_date']}\n\n"
                    f"Please update the status once completed."
                )
                ok, info = send_email_smtp(r["assignee_email"], subj, body, settings)
                if ok:
                    conn.execute("UPDATE action_items SET reminder_sent = 1 WHERE id = ?", (r["id"],))
                    emailed_count += 1
                else:
                    log_event("EMAIL_ERROR", f"Failed to email {r['assignee_email']}: {info}")

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    set_setting("last_scan_time", now_str)
    log_event("AUTO_SCAN", f"Checked deadlines: {overdue_count} overdue, {emailed_count} reminders emailed.")
    return overdue_count, emailed_count


def background_scheduler():
    while True:
        try:
            run_automation_cycle()
        except Exception as exc:
            log_event("SCHEDULER_ERROR", str(exc))
        time.sleep(AUTO_CHECK_INTERVAL_SECONDS)


def parse_form_body(environ):
    try:
        length = int(environ.get("CONTENT_LENGTH") or 0)
    except ValueError:
        length = 0
    raw = environ["wsgi.input"].read(length).decode("utf-8", errors="replace")
    parsed = parse_qs(raw, keep_blank_values=True)
    return {k: v[0].strip() for k, v in parsed.items()}


def get_session_user(environ):
    cookie_header = environ.get("HTTP_COOKIE", "")
    if not cookie_header:
        return None
    cookie = SimpleCookie()
    cookie.load(cookie_header)
    morsel = cookie.get("mt_session")
    if morsel and morsel.value in SESSIONS:
        return SESSIONS[morsel.value]
    return None


def redirect(start_response, location="/", extra_headers=None):
    headers = [("Location", location)]
    if extra_headers:
        headers.extend(extra_headers)
    start_response("302 Found", headers)
    return [b""]


def render_login(error=""):
    err_html = f'<div class="flash err">{html.escape(error)}</div>' if error else ""
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Login — University Meeting Tracker</title>
<style>
  body {{ margin:0; font-family:system-ui,-apple-system,sans-serif; background:#0f172a; color:#f8fafc; display:grid; place-items:center; min-height:100vh; }}
  .box {{ background:#1e293b; border:1px solid #334155; border-radius:12px; padding:1.75rem; width:100%; max-width:360px; }}
  h1 {{ margin:0 0 0.25rem; font-size:1.25rem; }}
  p {{ margin:0 0 1rem; color:#94a3b8; font-size:0.86rem; }}
  label {{ display:block; font-size:0.82rem; color:#94a3b8; margin-top:0.7rem; }}
  input {{ width:100%; box-sizing:border-box; margin-top:0.25rem; padding:0.6rem; border-radius:8px; border:1px solid #334155; background:#0f172a; color:#fff; }}
  button {{ width:100%; margin-top:1.1rem; padding:0.65rem; border:0; border-radius:8px; background:#38bdf8; color:#0f172a; font-weight:700; cursor:pointer; }}
  .flash.err {{ background:#450a0a; border:1px solid #ef4444; color:#fca5a5; padding:0.55rem 0.75rem; border-radius:8px; margin-bottom:0.75rem; font-size:0.86rem; }}
</style></head><body>
<div class="box">
  <h1>Meeting Minutes &amp; Tracker</h1>
  <p>Automated Department System · Sign in to continue</p>
  {err_html}
  <form method="post" action="/login">
    <label>Username<input name="username" required value="admin"></label>
    <label>Password<input type="password" name="password" required placeholder="werabe2026"></label>
    <button type="submit">Sign In</button>
  </form>
</div></body></html>"""


def render_page(flash_msg="", filter_status="All", search_q="", selected_meeting_id=None, user="admin"):
    today_str = date.today().isoformat()
    settings = get_settings()
    with get_conn() as conn:
        meetings = conn.execute(
            """
            SELECT m.*, COUNT(a.id) AS total_actions,
                   SUM(CASE WHEN a.status = 'Completed' THEN 1 ELSE 0 END) AS done_actions
            FROM meetings m
            LEFT JOIN action_items a ON a.meeting_id = m.id
            GROUP BY m.id
            ORDER BY m.meeting_date DESC, m.id DESC
            """
        ).fetchall()

        sql = """
            SELECT a.*, m.title AS meeting_title, m.meeting_date
            FROM action_items a
            JOIN meetings m ON m.id = a.meeting_id
            WHERE 1=1
        """
        params = []
        if filter_status in ("Pending", "In Progress", "Completed"):
            sql += " AND a.status = ?"
            params.append(filter_status)
        if search_q:
            sql += " AND (a.task LIKE ? OR a.assignee LIKE ? OR m.title LIKE ? OR m.minutes_text LIKE ?)"
            like = f"%{search_q}%"
            params.extend([like, like, like, like])
        sql += " ORDER BY CASE a.status WHEN 'In Progress' THEN 1 WHEN 'Pending' THEN 2 ELSE 3 END, a.due_date ASC, a.id DESC"
        actions = conn.execute(sql, params).fetchall()

        stats = conn.execute(
            """
            SELECT
                (SELECT COUNT(*) FROM meetings) AS total_meetings,
                (SELECT COUNT(*) FROM action_items WHERE status != 'Completed') AS open_actions,
                (SELECT COUNT(*) FROM action_items WHERE status = 'Completed') AS done_actions,
                (SELECT COUNT(*) FROM action_items WHERE status != 'Completed' AND due_date != '' AND due_date < ?) AS overdue_actions
            """,
            (today_str,),
        ).fetchone()

        logs = conn.execute(
            "SELECT event_time, event_type, details FROM automation_logs ORDER BY id DESC LIMIT 8"
        ).fetchall()

    meeting_options = "".join(
        f'<option value="{m["id"]}" {"selected" if str(m["id"]) == str(selected_meeting_id) else ""}>'
        f'{html.escape(m["meeting_date"])} — {html.escape(m["title"])}</option>'
        for m in meetings
    )

    meetings_html = ""
    if not meetings:
        meetings_html = '<p class="muted">No meetings recorded yet.</p>'
    else:
        for m in meetings:
            done_c = m["done_actions"] or 0
            tot_c = m["total_actions"] or 0
            meetings_html += f"""
            <article class="card">
                <div class="card-head">
                    <div>
                        <span class="badge">{html.escape(m["meeting_date"])}</span>
                        <span class="badge subtle">{html.escape(m["department"])}</span>
                        <h3>{html.escape(m["title"])}</h3>
                        <p class="meta"><strong>Chair:</strong> {html.escape(m["chairperson"] or "N/A")} · <strong>Attendees:</strong> {html.escape(m["attendees"] or "N/A")}</p>
                    </div>
                    <div class="actions-inline">
                        <span class="pill">{done_c}/{tot_c} done</span>
                        <form method="post" action="/delete-meeting" onsubmit="return confirm('Delete meeting and actions?');">
                            <input type="hidden" name="id" value="{m["id"]}">
                            <button type="submit" class="btn danger small">Delete</button>
                        </form>
                    </div>
                </div>
                {f'<p><strong>Agenda:</strong> {html.escape(m["agenda"])}</p>' if m["agenda"] else ''}
                <div class="minutes-box">{html.escape(m["minutes_text"] or "No minutes text entered.")}</div>
            </article>
            """

    actions_rows = ""
    for a in actions:
        is_overdue = a["status"] != "Completed" and a["due_date"] and a["due_date"] < today_str
        status_cls = "overdue" if is_overdue else a["status"].lower().replace(" ", "-")
        actions_rows += f"""
        <tr>
            <td><strong>{html.escape(a["task"])}</strong>
                <div class="sub">{html.escape(a["meeting_title"])} ({html.escape(a["meeting_date"])})</div></td>
            <td>{html.escape(a["assignee"] or "Unassigned")}
                {f'<div class="sub">{html.escape(a["assignee_email"])}</div>' if a["assignee_email"] else ''}</td>
            <td>{html.escape(a["due_date"] or "—")}</td>
            <td><span class="status {status_cls}">{"Overdue" if is_overdue else html.escape(a["status"])}</span>
                {f'<div class="sub">Emailed</div>' if a["reminder_sent"] else ''}</td>
            <td>
                <form method="post" action="/update-action" class="inline-form">
                    <input type="hidden" name="id" value="{a["id"]}">
                    <select name="status" onchange="this.form.submit()">
                        <option value="Pending" {"selected" if a["status"] == "Pending" else ""}>Pending</option>
                        <option value="In Progress" {"selected" if a["status"] == "In Progress" else ""}>In Progress</option>
                        <option value="Completed" {"selected" if a["status"] == "Completed" else ""}>Completed</option>
                    </select>
                </form>
            </td>
            <td>
                <form method="post" action="/delete-action" class="inline-form">
                    <input type="hidden" name="id" value="{a["id"]}">
                    <button type="submit" class="btn danger small">×</button>
                </form>
            </td>
        </tr>
        """
    if not actions_rows:
        actions_rows = '<tr><td colspan="6" class="muted center">No matching action items.</td></tr>'

    logs_html = "".join(
        f'<li><span class="badge subtle">{html.escape(l["event_time"])}</span> '
        f'<strong>{html.escape(l["event_type"])}</strong>: {html.escape(l["details"])}</li>'
        for l in logs
    ) or '<li class="muted">No automation events yet.</li>'

    flash_html = f'<div class="flash">{html.escape(flash_msg)}</div>' if flash_msg else ""

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Automated University Meeting Minutes &amp; Tracker</title>
<style>
  :root {{ --bg:#0f172a; --panel:#1e293b; --card:#111827; --text:#f8fafc; --muted:#94a3b8; --accent:#38bdf8; --bad:#ef4444; --border:#334155; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif; background:var(--bg); color:var(--text); line-height:1.45; }}
  header {{ background:var(--panel); border-bottom:1px solid var(--border); padding:0.95rem 1.4rem; display:flex; flex-wrap:wrap; justify-content:space-between; align-items:center; gap:0.8rem; }}
  header h1 {{ margin:0; font-size:1.2rem; }}
  header p {{ margin:0.15rem 0 0; color:var(--muted); font-size:0.83rem; }}
  .container {{ max-width:1320px; margin:1.25rem auto; padding:0 1rem; }}
  .stats {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(170px,1fr)); gap:0.8rem; margin-bottom:1.1rem; }}
  .stat {{ background:var(--panel); border:1px solid var(--border); border-radius:10px; padding:0.9rem; }}
  .stat .num {{ font-size:1.65rem; font-weight:700; color:var(--accent); }}
  .stat .lbl {{ color:var(--muted); font-size:0.82rem; }}
  .grid {{ display:grid; grid-template-columns:390px 1fr; gap:1.15rem; align-items:start; }}
  @media (max-width:960px) {{ .grid {{ grid-template-columns:1fr; }} }}
  .panel {{ background:var(--panel); border:1px solid var(--border); border-radius:12px; padding:1rem; margin-bottom:1rem; }}
  h2 {{ margin:0 0 0.75rem; font-size:1.02rem; }}
  label {{ display:block; font-size:0.8rem; color:var(--muted); margin-top:0.55rem; }}
  input, select, textarea {{ width:100%; margin-top:0.2rem; padding:0.5rem 0.6rem; border-radius:8px; border:1px solid var(--border); background:var(--card); color:var(--text); font:inherit; font-size:0.88rem; }}
  textarea {{ min-height:105px; resize:vertical; }}
  .btn {{ display:inline-block; padding:0.5rem 0.85rem; border-radius:8px; border:1px solid transparent; background:var(--accent); color:#0f172a; font-weight:600; cursor:pointer; text-decoration:none; font-size:0.84rem; }}
  .btn.secondary {{ background:transparent; color:var(--text); border-color:var(--border); }}
  .btn.danger {{ background:var(--bad); color:#fff; }}
  .btn.small {{ padding:0.28rem 0.5rem; font-size:0.78rem; }}
  .mt {{ margin-top:0.75rem; }}
  .flash {{ background:#0c4a6e; border:1px solid var(--accent); padding:0.65rem 0.9rem; border-radius:8px; margin-bottom:1rem; font-size:0.9rem; }}
  .card {{ background:var(--card); border:1px solid var(--border); border-radius:10px; padding:0.9rem; margin-bottom:0.8rem; }}
  .card-head {{ display:flex; justify-content:space-between; gap:0.6rem; align-items:flex-start; }}
  .card h3 {{ margin:0.3rem 0 0.2rem; font-size:0.98rem; }}
  .meta, .sub, .muted {{ color:var(--muted); font-size:0.8rem; }}
  .minutes-box {{ white-space:pre-wrap; background:var(--panel); border-left:3px solid var(--accent); padding:0.65rem 0.8rem; border-radius:6px; margin-top:0.55rem; font-size:0.88rem; }}
  .badge {{ display:inline-block; font-size:0.72rem; padding:0.12rem 0.45rem; border-radius:999px; background:#0f172a; border:1px solid var(--border); }}
  .badge.subtle {{ color:var(--muted); }}
  .pill {{ font-size:0.76rem; color:var(--accent); white-space:nowrap; }}
  .actions-inline {{ display:flex; gap:0.4rem; align-items:center; flex-wrap:wrap; }}
  .toolbar {{ display:flex; flex-wrap:wrap; gap:0.45rem; margin-bottom:0.75rem; }}
  .toolbar input, .toolbar select {{ width:auto; margin:0; }}
  table {{ width:100%; border-collapse:collapse; font-size:0.86rem; }}
  th, td {{ text-align:left; padding:0.55rem 0.45rem; border-bottom:1px solid var(--border); vertical-align:top; }}
  th {{ color:var(--muted); font-size:0.76rem; text-transform:uppercase; }}
  .status {{ font-size:0.74rem; font-weight:600; padding:0.18rem 0.45rem; border-radius:6px; display:inline-block; }}
  .status.pending {{ background:#451a03; color:#fcd34d; }}
  .status.in-progress {{ background:#082f49; color:#7dd3fc; }}
  .status.completed {{ background:#052e16; color:#86efac; }}
  .status.overdue {{ background:#450a0a; color:#fca5a5; }}
  .inline-form {{ display:inline; }}
  .center {{ text-align:center; }}
  .logs {{ margin:0; padding-left:1rem; font-size:0.8rem; }}
  .logs li {{ margin-bottom:0.3rem; }}
  .hint {{ font-size:0.76rem; color:#94a3b8; margin-top:0.35rem; }}
  .chk {{ display:flex; align-items:center; gap:0.45rem; margin-top:0.6rem; font-size:0.82rem; color:var(--text); }}
  .chk input {{ width:auto; margin:0; }}
  @media print {{ header, .grid > div:first-child, .toolbar, .btn, form, .logs-panel {{ display:none !important; }} .grid {{ grid-template-columns:1fr; }} body {{ background:#fff; color:#000; }} .panel, .card, .minutes-box {{ background:#fff; color:#000; border-color:#ccc; }} }}
</style>
</head>
<body>
<header>
  <div>
    <h1>Automated University Meeting Minutes &amp; Tracker</h1>
    <p>Signed in as <strong>{html.escape(user)}</strong> · Last auto-scan: {html.escape(settings.get("last_scan_time", "Never"))}</p>
  </div>
  <div class="actions-inline">
    <form method="post" action="/run-automation" class="inline-form">
      <button type="submit" class="btn">Run Auto-Check Now</button>
    </form>
    <a class="btn secondary" href="/export.csv">Export CSV</a>
    <button class="btn secondary" onclick="window.print()">Print / PDF</button>
    <a class="btn secondary" href="/logout">Logout</a>
  </div>
</header>

<div class="container">
  {flash_html}
  <section class="stats">
    <div class="stat"><div class="num">{stats["total_meetings"]}</div><div class="lbl">Meetings Logged</div></div>
    <div class="stat"><div class="num">{stats["open_actions"]}</div><div class="lbl">Open Actions</div></div>
    <div class="stat"><div class="num">{stats["done_actions"]}</div><div class="lbl">Completed</div></div>
    <div class="stat"><div class="num">{stats["overdue_actions"]}</div><div class="lbl">Overdue (Auto-Flagged)</div></div>
  </section>

  <div class="grid">
    <div>
      <section class="panel">
        <h2>Log Meeting Minutes (Auto-Extract Enabled)</h2>
        <form method="post" action="/add-meeting">
          <label>Meeting Title *<input name="title" required placeholder="e.g., Senior Project & Exit Exam Review"></label>
          <label>Date *<input type="date" name="meeting_date" value="{today_str}" required></label>
          <label>Department<input name="department" value="Department of Information Technology"></label>
          <label>Chairperson<input name="chairperson" placeholder="e.g., Dept. Head"></label>
          <label>Attendees<input name="attendees" placeholder="Comma-separated names"></label>
          <label>Agenda<textarea name="agenda" style="min-height:55px"></textarea></label>
          <label>Minutes &amp; Decisions<textarea name="minutes_text" placeholder="Type notes normally. Start any line with ACTION: to auto-create tracker items!"></textarea></label>
          <div class="hint">Format: <code>ACTION: Finalize schema | Owner: Amare | Due: 2026-12-25 | Email: a@edu.et</code></div>
          <button type="submit" class="btn mt">Save Meeting &amp; Auto-Extract</button>
        </form>
      </section>

      <section class="panel">
        <h2>Add Action Item Manually</h2>
        <form method="post" action="/add-action">
          <label>Meeting *<select name="meeting_id" required><option value="">Select meeting...</option>{meeting_options}</select></label>
          <label>Task *<input name="task" required></label>
          <label>Assigned To<input name="assignee"></label>
          <label>Assignee Email (for auto-reminders)<input type="email" name="assignee_email" placeholder="name@university.edu"></label>
          <label>Due Date<input type="date" name="due_date"></label>
          <label>Status<select name="status"><option>Pending</option><option>In Progress</option><option>Completed</option></select></label>
          <button type="submit" class="btn mt">Add Action Item</button>
        </form>
      </section>

      <section class="panel">
        <h2>Automation &amp; Email Settings</h2>
        <form method="post" action="/save-settings">
          <label>SMTP Host<input name="smtp_host" value="{html.escape(settings.get('smtp_host', 'smtp.gmail.com'))}"></label>
          <label>SMTP Port<input name="smtp_port" value="{html.escape(settings.get('smtp_port', '587'))}"></label>
          <label>SMTP Email<input name="smtp_user" value="{html.escape(settings.get('smtp_user', ''))}"></label>
          <label>SMTP App Password<input type="password" name="smtp_pass" placeholder="Leave blank to keep saved"></label>
          <label class="chk"><input type="checkbox" name="auto_extract_enabled" value="1" {"checked" if settings.get("auto_extract_enabled") == "1" else ""}> Auto-extract ACTION lines from minutes</label>
          <label class="chk"><input type="checkbox" name="auto_email_enabled" value="1" {"checked" if settings.get("auto_email_enabled") == "1" else ""}> Auto-email overdue reminders (every 5 min)</label>
          <button type="submit" class="btn mt">Save Settings</button>
        </form>
      </section>
    </div>

    <div>
      <section class="panel">
        <h2>Action Item Tracker</h2>
        <form method="get" action="/" class="toolbar">
          <input name="q" value="{html.escape(search_q)}" placeholder="Search tasks, owners, minutes...">
          <select name="status">
            <option value="All" {"selected" if filter_status == "All" else ""}>All Statuses</option>
            <option value="Pending" {"selected" if filter_status == "Pending" else ""}>Pending</option>
            <option value="In Progress" {"selected" if filter_status == "In Progress" else ""}>In Progress</option>
            <option value="Completed" {"selected" if filter_status == "Completed" else ""}>Completed</option>
          </select>
          <button type="submit" class="btn small">Filter</button>
          <a href="/" class="btn secondary small">Reset</a>
        </form>
        <div style="overflow-x:auto">
          <table>
            <thead><tr><th>Action Item</th><th>Owner</th><th>Due</th><th>State</th><th>Update</th><th></th></tr></thead>
            <tbody>{actions_rows}</tbody>
          </table>
        </div>
      </section>

      <section class="panel">
        <h2>Recorded Meeting Minutes</h2>
        {meetings_html}
      </section>

      <section class="panel logs-panel">
        <h2>Recent Automation Logs</h2>
        <ul class="logs">{logs_html}</ul>
      </section>
    </div>
  </div>
</div>
</body></html>"""


def application(environ, start_response):
    method = environ["REQUEST_METHOD"].upper()
    path = environ.get("PATH_INFO", "/")
    qs = parse_qs(environ.get("QUERY_STRING", ""))

    if path == "/login" and method == "GET":
        body = render_login().encode("utf-8")
        start_response("200 OK", [("Content-Type", "text/html; charset=utf-8")])
        return [body]

    if path == "/login" and method == "POST":
        data = parse_form_body(environ)
        with get_conn() as conn:
            row = conn.execute("SELECT password_hash FROM users WHERE username = ?", (data.get("username", ""),)).fetchone()
        if row and row["password_hash"] == hash_pw(data.get("password", "")):
            token = secrets.token_hex(24)
            SESSIONS[token] = data["username"]
            return redirect(start_response, "/", [("Set-Cookie", f"mt_session={token}; Path=/; HttpOnly")])
        body = render_login("Invalid username or password.").encode("utf-8")
        start_response("401 Unauthorized", [("Content-Type", "text/html; charset=utf-8")])
        return [body]

    if path == "/logout":
        cookie_header = environ.get("HTTP_COOKIE", "")
        if cookie_header:
            c = SimpleCookie()
            c.load(cookie_header)
            if "mt_session" in c:
                SESSIONS.pop(c["mt_session"].value, None)
        return redirect(start_response, "/login", [("Set-Cookie", "mt_session=; Path=/; Max-Age=0")])

    user = get_session_user(environ)
    if not user:
        return redirect(start_response, "/login")

    if method == "GET" and path == "/":
        body = render_page(
            flash_msg=qs.get("msg", [""])[0],
            filter_status=qs.get("status", ["All"])[0],
            search_q=qs.get("q", [""])[0].strip(),
            selected_meeting_id=qs.get("meeting_id", [None])[0],
            user=user,
        ).encode("utf-8")
        start_response("200 OK", [("Content-Type", "text/html; charset=utf-8"), ("Content-Length", str(len(body)))])
        return [body]

    if method == "GET" and path == "/export.csv":
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["Meeting ID", "Date", "Title", "Department", "Chairperson", "Action ID", "Task", "Assignee", "Email", "Due Date", "Status", "Reminder Sent"])
        with get_conn() as conn:
            for r in conn.execute(
                """
                SELECT m.id, m.meeting_date, m.title, m.department, m.chairperson,
                       a.id, a.task, a.assignee, a.assignee_email, a.due_date, a.status, a.reminder_sent
                FROM meetings m LEFT JOIN action_items a ON a.meeting_id = m.id
                ORDER BY m.meeting_date DESC, m.id DESC
                """
            ).fetchall():
                writer.writerow(list(r))
        data = buf.getvalue().encode("utf-8")
        start_response(
            "200 OK",
            [("Content-Type", "text/csv; charset=utf-8"), ("Content-Disposition", 'attachment; filename="university_meetings_auto.csv"')],
        )
        return [data]

    if method == "POST" and path == "/add-meeting":
        data = parse_form_body(environ)
        if not data.get("title") or not data.get("meeting_date"):
            return redirect(start_response, "/?msg=Title+and+date+are+required.")
        settings = get_settings()
        with get_conn() as conn:
            cur = conn.execute(
                """
                INSERT INTO meetings (title, meeting_date, department, chairperson, attendees, agenda, minutes_text)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    data["title"],
                    data["meeting_date"],
                    data.get("department") or "Department of Information Technology",
                    data.get("chairperson", ""),
                    data.get("attendees", ""),
                    data.get("agenda", ""),
                    data.get("minutes_text", ""),
                ),
            )
            mid = cur.lastrowid
            extracted_count = 0
            if settings.get("auto_extract_enabled") == "1":
                for task, assignee, email_addr, due_date in extract_actions_from_minutes(data.get("minutes_text", "")):
                    conn.execute(
                        "INSERT INTO action_items (meeting_id, task, assignee, assignee_email, due_date, status) VALUES (?, ?, ?, ?, ?, 'Pending')",
                        (mid, task, assignee, email_addr, due_date),
                    )
                    extracted_count += 1
        if extracted_count:
            log_event("AUTO_EXTRACT", f"Extracted {extracted_count} action item(s) from '{data['title']}'.")
        return redirect(start_response, f"/?meeting_id={mid}&msg=Meeting+saved.+Auto-extracted+{extracted_count}+action(s).")

    if method == "POST" and path == "/add-action":
        data = parse_form_body(environ)
        if not data.get("meeting_id") or not data.get("task"):
            return redirect(start_response, "/?msg=Meeting+and+task+are+required.")
        status = data.get("status", "Pending")
        if status not in ("Pending", "In Progress", "Completed"):
            status = "Pending"
        with get_conn() as conn:
            conn.execute(
                "INSERT INTO action_items (meeting_id, task, assignee, assignee_email, due_date, status) VALUES (?, ?, ?, ?, ?, ?)",
                (int(data["meeting_id"]), data["task"], data.get("assignee", ""), data.get("assignee_email", ""), data.get("due_date", ""), status),
            )
        return redirect(start_response, "/?msg=Action+item+added.")

    if method == "POST" and path == "/update-action":
        data = parse_form_body(environ)
        status = data.get("status", "Pending")
        if data.get("id") and status in ("Pending", "In Progress", "Completed"):
            with get_conn() as conn:
                conn.execute("UPDATE action_items SET status = ? WHERE id = ?", (status, int(data["id"])))
        return redirect(start_response, "/?msg=Status+updated.")

    if method == "POST" and path == "/delete-action":
        data = parse_form_body(environ)
        if data.get("id"):
            with get_conn() as conn:
                conn.execute("DELETE FROM action_items WHERE id = ?", (int(data["id"]),))
        return redirect(start_response, "/?msg=Action+item+removed.")

    if method == "POST" and path == "/delete-meeting":
        data = parse_form_body(environ)
        if data.get("id"):
            with get_conn() as conn:
                conn.execute("DELETE FROM meetings WHERE id = ?", (int(data["id"]),))
        return redirect(start_response, "/?msg=Meeting+deleted.")

    if method == "POST" and path == "/save-settings":
        data = parse_form_body(environ)
        set_setting("smtp_host", data.get("smtp_host", "smtp.gmail.com"))
        set_setting("smtp_port", data.get("smtp_port", "587"))
        set_setting("smtp_user", data.get("smtp_user", ""))
        if data.get("smtp_pass"):
            set_setting("smtp_pass", data["smtp_pass"])
        set_setting("auto_extract_enabled", "1" if data.get("auto_extract_enabled") == "1" else "0")
        set_setting("auto_email_enabled", "1" if data.get("auto_email_enabled") == "1" else "0")
        log_event("SETTINGS", "Updated automation & SMTP settings.")
        return redirect(start_response, "/?msg=Settings+saved.")

    if method == "POST" and path == "/run-automation":
        overdue_c, emailed_c = run_automation_cycle()
        return redirect(start_response, f"/?msg=Auto-check+done:+{overdue_c}+overdue,+{emailed_c}+email(s)+sent.")

    start_response("404 Not Found", [("Content-Type", "text/plain")])
    return [b"Not Found"]


if __name__ == "__main__":
    init_db()
    t = threading.Thread(target=background_scheduler, daemon=True)
    t.start()
    host, port = "0.0.0.0", 5000
    print(f"Automated Meeting Tracker running on http://127.0.0.1:{port} (LAN: http://<your-ip>:{port})")
    with make_server(host, port, application) as server:
        server.serve_forever()