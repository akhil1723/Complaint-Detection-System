from flask import Flask, render_template, request, jsonify, session, redirect, url_for, send_from_directory
import sqlite3
import os
import re
import json
import base64
import requests
import threading
import time
import hashlib
import secrets
from datetime import datetime, timezone, timedelta
from dotenv import load_dotenv
from werkzeug.utils import secure_filename

load_dotenv()

app = Flask(__name__)
app.secret_key = secrets.token_hex(32)

DB_PATH = "tickets.db"
ATTACHMENTS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "attachments")
os.makedirs(ATTACHMENTS_DIR, exist_ok=True)

ADMIN_EMAIL = os.getenv("ADMIN_EMAIL", "admin@yourcompany.com")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "changeme")
ALLOWED_DOMAIN = os.getenv("ALLOWED_DOMAIN", "yourcompany.com")
MAX_FILE_SIZE_MB = 20
app.config['MAX_CONTENT_LENGTH'] = MAX_FILE_SIZE_MB * 1024 * 1024

# Internal domains to SKIP (our own team - not customers). Set in .env: INTERNAL_DOMAINS=yourcompany.com
# Leave empty to monitor everyone. Comma-separated for multiple domains.
INTERNAL_DOMAINS = [d.strip().lower() for d in os.getenv("INTERNAL_DOMAINS", os.getenv("ALLOWED_DOMAIN", "yourcompany.com")).split(",") if d.strip()]

# Default SLA hours (admin can change in settings)
DEFAULT_SLA = {"high": 4, "medium": 24, "low": 72}


# ─────────────────────────────────────────
# DATABASE
# ─────────────────────────────────────────
def init_db():
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()

    c.execute('''CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL, email TEXT UNIQUE NOT NULL, password TEXT NOT NULL,
        role TEXT DEFAULT 'sales', created_at TEXT
    )''')

    c.execute('''CREATE TABLE IF NOT EXISTS tickets (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ticket_number TEXT UNIQUE, email_id TEXT, subject TEXT,
        sender_email TEXT, sender_name TEXT, body TEXT,
        category TEXT, severity TEXT, ai_reason TEXT,
        status TEXT DEFAULT 'Open', assigned_to_id INTEGER DEFAULT NULL,
        notes TEXT DEFAULT '', due_date TEXT DEFAULT NULL,
        resolved_at TEXT DEFAULT NULL,
        created_at TEXT, updated_at TEXT
    )''')

    c.execute('''CREATE TABLE IF NOT EXISTS comments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ticket_id INTEGER, author TEXT, message TEXT, created_at TEXT
    )''')

    c.execute('''CREATE TABLE IF NOT EXISTS attachments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ticket_id INTEGER, filename TEXT, stored_name TEXT,
        source TEXT DEFAULT 'upload', uploaded_by TEXT, created_at TEXT
    )''')

    c.execute('''CREATE TABLE IF NOT EXISTS settings (
        key TEXT PRIMARY KEY, value TEXT
    )''')

    c.execute('''CREATE TABLE IF NOT EXISTS audit_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        actor TEXT, actor_email TEXT, action TEXT,
        target_type TEXT, target_id TEXT, details TEXT,
        created_at TEXT
    )''')

    c.execute('''CREATE TABLE IF NOT EXISTS skipped_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        sender TEXT, subject TEXT, reason TEXT, created_at TEXT
    )''')

    c.execute('''CREATE TABLE IF NOT EXISTS notifications (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        for_role TEXT DEFAULT 'admin',
        ticket_id INTEGER, ticket_number TEXT,
        message TEXT, is_read INTEGER DEFAULT 0,
        created_at TEXT
    )''')

    c.execute('''CREATE TABLE IF NOT EXISTS mailbox_map (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        mailbox TEXT UNIQUE,
        user_id INTEGER,
        created_at TEXT
    )''')

    # Migrations for older DBs
    for col, typ in [("email_id", "TEXT"), ("due_date", "TEXT"), ("resolved_at", "TEXT"), ("recipient_email", "TEXT"), ("approval_state", "TEXT")]:
        try:
            c.execute(f"ALTER TABLE tickets ADD COLUMN {col} {typ}")
        except sqlite3.OperationalError:
            pass

    # Default SLA settings
    for sev, hrs in DEFAULT_SLA.items():
        c.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?,?)", (f"sla_{sev}", str(hrs)))

    # Fixed admin
    c.execute("SELECT COUNT(*) FROM users WHERE email=?", (ADMIN_EMAIL,))
    if c.fetchone()[0] == 0:
        c.execute("INSERT INTO users (name, email, password, role, created_at) VALUES (?,?,?,?,?)",
                  ("Admin", ADMIN_EMAIL, hash_password(ADMIN_PASSWORD), "admin",
                   datetime.now().strftime('%Y-%m-%d %H:%M:%S')))
    conn.commit()
    conn.close()


def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def hash_password(pw):
    return hashlib.sha256(pw.encode()).hexdigest()


def generate_ticket_number():
    now = datetime.now()
    return f"TKT-{now.strftime('%Y%m%d')}-{now.strftime('%H%M%S')}"


def get_setting(key, default=None):
    conn = get_db()
    row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    conn.close()
    return row["value"] if row else default


def get_sla_hours():
    return {
        "high": int(get_setting("sla_high", 4)),
        "medium": int(get_setting("sla_medium", 24)),
        "low": int(get_setting("sla_low", 72)),
    }


def log_audit(action, target_type="", target_id="", details=""):
    """Record an action in the audit log."""
    try:
        conn = get_db()
        conn.execute('''INSERT INTO audit_log (actor, actor_email, action, target_type, target_id, details, created_at)
                        VALUES (?,?,?,?,?,?,?)''',
                     (session.get('name', 'System'), session.get('email', ''), action,
                      target_type, str(target_id), details,
                      datetime.now().strftime('%Y-%m-%d %H:%M:%S')))
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"⚠️ Audit log error: {e}")


def add_notification(message, ticket_id="", ticket_number="", for_role="admin"):
    """Create an in-app notification (shows in the bell for the given role)."""
    try:
        conn = get_db()
        conn.execute('''INSERT INTO notifications (for_role, ticket_id, ticket_number, message, is_read, created_at)
                        VALUES (?,?,?,?,0,?)''',
                     (for_role, ticket_id or None, ticket_number, message,
                      datetime.now().strftime('%Y-%m-%d %H:%M:%S')))
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"⚠️ Notification error: {e}")


# ─────────────────────────────────────────
# AUTO DATABASE BACKUP
# ─────────────────────────────────────────
BACKUP_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "backups")
os.makedirs(BACKUP_DIR, exist_ok=True)

def backup_database():
    """Create a timestamped copy of the database."""
    import shutil
    try:
        if os.path.exists(DB_PATH):
            stamp = datetime.now().strftime('%Y%m%d_%H%M%S')
            dest = os.path.join(BACKUP_DIR, f"tickets_backup_{stamp}.db")
            shutil.copy2(DB_PATH, dest)
            print(f"💾 Database backed up: {dest}")
            # Keep only last 30 backups
            backups = sorted([f for f in os.listdir(BACKUP_DIR) if f.startswith("tickets_backup_")])
            for old in backups[:-30]:
                os.remove(os.path.join(BACKUP_DIR, old))
    except Exception as e:
        print(f"❌ Backup error: {e}")


def backup_scheduler():
    """Run a backup once every 24 hours."""
    while True:
        backup_database()
        time.sleep(24 * 60 * 60)  # 24 hours


# ─────────────────────────────────────────
# AUTH DECORATORS
# ─────────────────────────────────────────
def login_required(f):
    from functools import wraps
    @wraps(f)
    def d(*a, **k):
        if 'user_id' not in session:
            return redirect(url_for('login'))
        return f(*a, **k)
    return d


def admin_required(f):
    from functools import wraps
    @wraps(f)
    def d(*a, **k):
        if 'user_id' not in session:
            return redirect(url_for('login'))
        if session.get('role') != 'admin':
            return jsonify({"error": "Admin access required"}), 403
        return f(*a, **k)
    return d


# ─────────────────────────────────────────
# EMAIL + AI
# ─────────────────────────────────────────
processed_emails = set()

def clean_email_body(body):
    if not body:
        return body
    body = re.sub(r'CAUTION:\s*This email originated from outside of the organization.*?External Sender',
                  '', body, flags=re.IGNORECASE | re.DOTALL)
    body = re.sub(r'\[?EXTERNAL\]?\s*(EMAIL)?:?', '', body, flags=re.IGNORECASE)
    # Remove broken embedded CID images (signature logos that won't load outside Outlook)
    body = re.sub(r'<img[^>]*src=["\']cid:[^>]*>', '', body, flags=re.IGNORECASE)
    # Remove images with empty/missing source
    body = re.sub(r'<img[^>]*src=["\']\s*["\'][^>]*>', '', body, flags=re.IGNORECASE)
    body = body.strip()
    if '<' not in body:
        body = body.replace('\n', '<br>')
    return body


def is_automated_email(sender, subject):
    """Detect PROVEN automated/system emails that can never be a real customer complaint.
    Matches only on SENDER address and system SUBJECT patterns - never on body content,
    so a real person's complaint is never skipped."""
    sender = (sender or "").lower()
    subject = (subject or "").lower()

    auto_senders = ["no-reply", "noreply", "donotreply", "do-not-reply", "do_not_reply",
                    "mailer-daemon", "postmaster", "bounce", "bounces@",
                    "newsletter@", "marketing@", "notifications@", "notification@",
                    "mailchimp", "sendgrid", "automated@", "auto@", "system@"]
    if any(a in sender for a in auto_senders):
        return True

    auto_subjects = ["out of office", "automatic reply", "auto-reply", "auto reply",
                     "delivery failed", "undeliverable", "delivery status notification",
                     "mail delivery failed", "verify your email", "confirm your subscription",
                     "unsubscribe confirmation", "read receipt"]
    if any(a in subject for a in auto_subjects):
        return True

    return False


def prepare_body_for_ai(body):
    """Reduce tokens WITHOUT losing complaint content.
    - Strips HTML tags (formatting only)
    - Removes obvious trailing signature blocks
    - KEEPS all message text including replied/quoted threads
    """
    if not body:
        return body
    # Strip HTML tags -> plain text
    text = re.sub(r'<(script|style)[^>]*>.*?</\1>', ' ', body, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r'<[^>]+>', ' ', text)
    # Decode common HTML entities
    for a, b in [("&nbsp;", " "), ("&amp;", "&"), ("&lt;", "<"), ("&gt;", ">"), ("&quot;", '"'), ("&#39;", "'")]:
        text = text.replace(a, b)
    # Remove obvious signature block at the very END only (after common sign-offs)
    # Splits at the LAST occurrence so replies above are preserved
    signoff = re.search(r'\n\s*(regards|best regards|kind regards|thanks|thank you|sincerely|cheers|best|br)[,\s]*\n',
                        text, flags=re.IGNORECASE)
    if signoff:
        # Keep everything up to and including the sign-off word + one line (the name),
        # then drop the rest (phone/address/disclaimer). Only trims the tail.
        cut = signoff.end()
        tail = text[cut:]
        # keep just the first line after signoff (usually the name), drop the rest
        first_line = tail.split('\n')[0] if tail else ''
        text = text[:cut] + first_line
    # Collapse excess whitespace
    text = re.sub(r'[ \t]+', ' ', text)
    text = re.sub(r'\n{3,}', '\n\n', text)
    return text.strip()


_token_cache = {"token": None, "expires_at": 0}

def get_access_token():
    # Reuse cached token if still valid (saves auth calls every cycle)
    if _token_cache["token"] and time.time() < _token_cache["expires_at"]:
        return _token_cache["token"]
    url = f"https://login.microsoftonline.com/{os.getenv('TENANT_ID')}/oauth2/v2.0/token"
    data = {"grant_type": "client_credentials", "client_id": os.getenv("CLIENT_ID"),
            "client_secret": os.getenv("CLIENT_SECRET"), "scope": "https://graph.microsoft.com/.default"}
    for attempt in range(3):
        try:
            r = requests.post(url, data=data, timeout=30)
            j = r.json()
            token = j.get("access_token")
            if token:
                # Cache for (expires_in - 5 min) safety margin
                expires_in = int(j.get("expires_in", 3600))
                _token_cache["token"] = token
                _token_cache["expires_at"] = time.time() + expires_in - 300
                return token
            print(f"⚠️ Token response had no token: {j}")
        except requests.exceptions.Timeout:
            print(f"⚠️ Token timed out (attempt {attempt+1}/3), retrying...")
        except requests.exceptions.RequestException as e:
            print(f"⚠️ Token failed (attempt {attempt+1}/3): {e}")
        time.sleep(5)
    print("❌ Could not get token after 3 attempts")
    return None


def send_notification_email(token, to_email, subject, html_body):
    """Send a notification email via Microsoft Graph."""
    if not token:
        print("⚠️ No token, cannot send notification")
        return
    url = f"https://graph.microsoft.com/v1.0/users/{os.getenv('EMAIL_ADDRESS')}/sendMail"
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    payload = {"message": {"subject": subject,
                           "body": {"contentType": "HTML", "content": html_body},
                           "toRecipients": [{"emailAddress": {"address": to_email}}]}}
    r = requests.post(url, headers=headers, json=payload)
    if r.status_code == 202:
        print(f"📧 Notification sent to {to_email}")
    else:
        print(f"❌ Notification failed: {r.status_code}")


def notify_rejection(ticket_id, reason):
    """Email the assigned sales person that their resolution was rejected."""
    conn = get_db()
    t = conn.execute('''SELECT t.*, u.name as an, u.email as ae FROM tickets t
                        LEFT JOIN users u ON t.assigned_to_id=u.id WHERE t.id=?''', (ticket_id,)).fetchone()
    conn.close()
    if not t or not t["ae"]:
        return
    html = f"""<html><body style="font-family:Segoe UI,sans-serif;">
    <div style="background:#c0392b;color:white;padding:16px;border-radius:8px 8px 0 0;">
      <h2 style="margin:0;">❌ Resolution Rejected</h2></div>
    <div style="border:1px solid #eee;border-top:none;padding:20px;border-radius:0 0 8px 8px;">
      <p>Hi {t['an']},</p>
      <p>Your resolution for ticket <strong>{t['ticket_number']}</strong> was not approved.</p>
      <p><strong>Subject:</strong> {t['subject']}</p>
      <div style="background:#fdecea;padding:12px;border-left:4px solid #c0392b;margin:14px 0;">
        <strong>Reason:</strong><br/>{reason}
      </div>
      <p>The ticket has been moved back to <strong>In Progress</strong>. Please review and take further action.</p>
    </div></body></html>"""
    send_notification_email(get_access_token(), t["ae"], f"[Rejected] {t['subject']}", html)


def notify_assignment(ticket_id):
    """Email the assigned sales person that a ticket was assigned to them."""
    conn = get_db()
    t = conn.execute('''SELECT t.*, u.name as an, u.email as ae FROM tickets t
                        LEFT JOIN users u ON t.assigned_to_id=u.id WHERE t.id=?''', (ticket_id,)).fetchone()
    conn.close()
    if not t or not t["ae"]:
        return
    html = f"""<html><body style="font-family:Segoe UI,sans-serif;">
    <div style="background:#0f3460;color:white;padding:16px;border-radius:8px 8px 0 0;">
      <h2 style="margin:0;">🎫 New Ticket Assigned to You</h2></div>
    <div style="border:1px solid #eee;border-top:none;padding:20px;border-radius:0 0 8px 8px;">
      <p>Hi {t['an']},</p>
      <p>A new complaint ticket has been assigned to you:</p>
      <table style="width:100%;border-collapse:collapse;">
        <tr><td style="padding:6px 0;color:#888;">Ticket:</td><td><strong>{t['ticket_number']}</strong></td></tr>
        <tr><td style="padding:6px 0;color:#888;">Subject:</td><td>{t['subject']}</td></tr>
        <tr><td style="padding:6px 0;color:#888;">Severity:</td><td><strong>{(t['severity'] or '').upper()}</strong></td></tr>
        <tr><td style="padding:6px 0;color:#888;">From:</td><td>{t['sender_name']} ({t['sender_email']})</td></tr>
      </table>
      <p style="margin-top:16px;">Please log in to the ticket system to review and take action.</p>
    </div></body></html>"""
    token = get_access_token()
    send_notification_email(token, t["ae"], f"[New Ticket] {t['subject']}", html)


def get_new_emails(token):
    tf = (datetime.now(timezone.utc) - timedelta(minutes=20)).strftime('%Y-%m-%dT%H:%M:%SZ')
    headers = {"Authorization": f"Bearer {token}"}
    url = f"https://graph.microsoft.com/v1.0/users/{os.getenv('EMAIL_ADDRESS')}/messages"
    params = {"$filter": f"receivedDateTime ge {tf} and isRead eq false",
              "$select": "id,subject,body,from,toRecipients,receivedDateTime,hasAttachments",
              "$top": 50, "$orderby": "receivedDateTime desc"}
    r = requests.get(url, headers=headers, params=params)
    return r.json().get("value", []) if r.status_code == 200 else []


def download_email_attachments(token, email_id, ticket_id):
    headers = {"Authorization": f"Bearer {token}"}
    url = f"https://graph.microsoft.com/v1.0/users/{os.getenv('EMAIL_ADDRESS')}/messages/{email_id}/attachments?$select=id,name,contentType,size,isInline,contentBytes"
    r = requests.get(url, headers=headers, timeout=30)
    if r.status_code != 200:
        return
    conn = get_db()
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    for att in r.json().get("value", []):
        if att.get("@odata.type") != "#microsoft.graph.fileAttachment":
            continue
        # Skip inline images (signature logos, social icons embedded in email body)
        if att.get("isInline"):
            print(f"   ⏭️ Skipping inline signature image: {att.get('name')}")
            continue
        size = att.get("size", 0)
        nlow = (att.get("name") or "").lower()
        is_image = nlow.endswith((".png", ".jpg", ".jpeg", ".gif", ".bmp", ".svg"))
        # Skip tiny images (signature/social icons are usually small)
        if is_image and size < 30000:
            print(f"   ⏭️ Skipping small signature image: {att.get('name')} ({size} bytes)")
            continue
        name = secure_filename(att.get("name", "attachment"))
        stored = f"{ticket_id}_{int(time.time())}_{name}"
        content = att.get("contentBytes")
        if not content:
            continue
        try:
            with open(os.path.join(ATTACHMENTS_DIR, stored), "wb") as f:
                f.write(base64.b64decode(content))
            conn.execute('''INSERT INTO attachments (ticket_id,filename,stored_name,source,uploaded_by,created_at)
                            VALUES (?,?,?,?,?,?)''', (ticket_id, name, stored, "email", "Customer Email", now))
        except Exception as e:
            print(f"❌ Attachment error: {e}")
    conn.commit()
    conn.close()


def split_latest_message(text):
    """Identify where the LATEST message ends and the quoted history begins.
    Returns (latest_message, quoted_history). Used to help the AI focus on the new reply."""
    if not text:
        return text, ""
    # Common markers where a quoted/older message begins in a reply chain
    markers = [
        r'\nFrom:.*?Sent:.*?To:',              # Outlook style header block
        r'\nFrom:\s*.+?<[^>]+>',               # From: Name <email>
        r'\nOn .+? wrote:',                     # Gmail style "On ... wrote:"
        r'\n-{3,}\s*Original Message\s*-{3,}',  # ----Original Message----
        r'\n_{5,}',                             # long underscore separator
        r'\nSent from my ',                     # mobile signature preceding quote
    ]
    earliest = len(text)
    for m in markers:
        match = re.search(m, text, flags=re.IGNORECASE | re.DOTALL)
        if match and match.start() < earliest:
            earliest = match.start()
    if earliest < len(text):
        return text[:earliest].strip(), text[earliest:].strip()
    return text.strip(), ""


def analyze_email(subject, body):
    url = "https://api.groq.com/openai/v1/chat/completions"
    headers = {"Authorization": f"Bearer {os.getenv('GROQ_API_KEY')}", "Content-Type": "application/json"}
    # Prepare a leaner body (strip HTML, trim trailing signature) - keeps all message text incl. replies
    clean_body = prepare_body_for_ai(body)
    # Separate the newest message from the older quoted thread
    latest, history = split_latest_message(clean_body)

    prompt = f"""You are analyzing a sales email that may be part of an ongoing email thread.

CRITICAL RULES:
1. Base your decision ONLY on the LATEST MESSAGE. The QUOTED HISTORY is background context - NEVER flag a complaint because of something written in the history.
2. If the LATEST MESSAGE says an earlier problem is now resolved, approved, confirmed, cleared, or settled -> that is NOT a concern. should_forward = false.
3. Normal business communication is NOT a complaint: price negotiation, asking for a discount, requesting confirmation, procurement terms, trial approvals, tolerance/delivery specs, status questions, routine follow-ups.
4. Only flag should_forward = true if the LATEST MESSAGE ITSELF expresses genuine dissatisfaction, anger, an unresolved problem, service failure, a threat to cancel/escalate, or a billing dispute that still needs action.

EXAMPLES:
- History: "product is on hold" | Latest: "it is approved now" -> should_forward = false (problem resolved in latest)
- History: "we had a delay" | Latest: "thanks, received it" -> should_forward = false
- Latest: "rates are aligned, we will proceed after trial approval" -> should_forward = false (normal negotiation)
- Latest: "we are very unhappy, still no response after 3 weeks" -> should_forward = true (real complaint)

Subject: {subject}

=== LATEST MESSAGE (base your decision ONLY on this) ===
{latest if latest else clean_body}

=== QUOTED HISTORY (context only - do NOT flag anything from here) ===
{history if history else "(none)"}

Reply ONLY with raw JSON (no markdown). For "category" pick ONE: complaint, negative_feedback, issue, concern, neutral
The "reason" must refer to the LATEST MESSAGE only.
{{"category":"one_word","should_forward":true or false,"reason":"one sentence about the latest message","severity":"high or medium or low"}}"""
    payload = {"model": os.getenv("AI_MODEL", "llama-3.3-70b-versatile"), "messages": [{"role": "user", "content": prompt}],
               "temperature": 0.1, "response_format": {"type": "json_object"}}
    r = requests.post(url, headers=headers, json=payload, timeout=30)
    if r.status_code != 200:
        print(f"❌ Groq error: {r.json()}")
        return None
    try:
        return json.loads(r.json()["choices"][0]["message"]["content"])
    except Exception as e:
        print(f"❌ Parse error: {e}")
        return None


def mark_as_read(token, email_id):
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    url = f"https://graph.microsoft.com/v1.0/users/{os.getenv('EMAIL_ADDRESS')}/messages/{email_id}"
    requests.patch(url, headers=headers, json={"isRead": True})


def create_ticket_from_email(email, ai, token):
    conn = get_db()
    email_id = email.get("id")
    if conn.execute("SELECT id FROM tickets WHERE email_id=?", (email_id,)).fetchone():
        conn.close()
        print("⏭️ Duplicate, skipping")
        return
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    tn = generate_ticket_number()
    s = email.get("from", {}).get("emailAddress", {})
    # Extract who received it (our team mailbox). Join multiple recipients with comma.
    to_list = email.get("toRecipients", []) or []
    recipient = ", ".join(
        r.get("emailAddress", {}).get("address", "") for r in to_list if r.get("emailAddress", {}).get("address")
    ) or os.getenv("EMAIL_ADDRESS", "")
    # AUTO-ASSIGN based on which mailbox received the email
    assigned_to_id = None
    assigned_name = None
    # Check each recipient mailbox against the mapping
    recipient_addrs = [r.get("emailAddress", {}).get("address", "").lower()
                       for r in to_list if r.get("emailAddress", {}).get("address")]
    if not recipient_addrs:
        recipient_addrs = [os.getenv("EMAIL_ADDRESS", "").lower()]
    for addr in recipient_addrs:
        m = conn.execute('''SELECT m.user_id, u.name FROM mailbox_map m
                            JOIN users u ON m.user_id = u.id
                            WHERE LOWER(m.mailbox)=?''', (addr,)).fetchone()
        if m:
            assigned_to_id = m["user_id"]
            assigned_name = m["name"]
            break

    cur = conn.execute('''INSERT INTO tickets
        (ticket_number,email_id,subject,sender_email,sender_name,recipient_email,body,category,severity,ai_reason,status,assigned_to_id,created_at,updated_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
        (tn, email_id, email.get("subject", "No Subject"), s.get("address", "Unknown"),
         s.get("name", "Unknown"), recipient, clean_email_body(email.get("body", {}).get("content", "")),
         ai.get("category", "unknown"), ai.get("severity", "low"), ai.get("reason", ""), "Open", assigned_to_id, now, now))
    tid = cur.lastrowid
    conn.commit()
    conn.close()
    if assigned_name:
        print(f"🎫 Ticket created: {tn} → auto-assigned to {assigned_name}")
        # Notify the assigned sales person by email
        threading.Thread(target=notify_assignment, args=(tid,), daemon=True).start()
    else:
        print(f"🎫 Ticket created: {tn} (unassigned - no mailbox mapping)")
    if email.get("hasAttachments"):
        download_email_attachments(token, email_id, tid)


def email_checker():
    print("📧 Email checker running...")
    while True:
        try:
            print(f"\n🔍 [{datetime.now().strftime('%H:%M:%S')}] Checking...")
            token = get_access_token()
            if not token:
                print("❌ No access token! Check .env credentials")
            else:
                emails = get_new_emails(token)
                print(f"📬 {len(emails)} unread email(s)")
                for email in emails:
                    eid = email.get("id")
                    if eid in processed_emails:
                        continue
                    sender = email.get("from", {}).get("emailAddress", {}).get("address", "")
                    subject = email.get("subject", "")
                    # Skip INTERNAL emails - our own team (internal domain), not customers
                    if INTERNAL_DOMAINS and any(sender.lower().endswith("@" + dom) for dom in INTERNAL_DOMAINS):
                        print(f"   ⏭️ Skipping internal email from {sender}")
                        try:
                            c = get_db()
                            c.execute("INSERT INTO skipped_log (sender,subject,reason,created_at) VALUES (?,?,?,?)",
                                      (sender, subject, "Internal team email", datetime.now().strftime('%Y-%m-%d %H:%M:%S')))
                            c.commit(); c.close()
                        except Exception as e:
                            print(f"⚠️ skip-log error: {e}")
                        mark_as_read(token, eid)
                        processed_emails.add(eid)
                        continue
                    # Skip PROVEN automated/system emails (by sender + system subject only, never body)
                    if is_automated_email(sender, subject):
                        print(f"   ⏭️ Skipping automated email from {sender} ({subject})")
                        try:
                            c = get_db()
                            c.execute("INSERT INTO skipped_log (sender,subject,reason,created_at) VALUES (?,?,?,?)",
                                      (sender, subject, "Automated/system email", datetime.now().strftime('%Y-%m-%d %H:%M:%S')))
                            c.commit(); c.close()
                        except Exception as e:
                            print(f"⚠️ skip-log error: {e}")
                        mark_as_read(token, eid)
                        processed_emails.add(eid)
                        continue
                    result = analyze_email(subject, email.get("body", {}).get("content", ""))
                    if result:
                        print(f"   📊 {result.get('category')} / {result.get('severity')} / forward={result.get('should_forward')}")
                        if result.get("should_forward"):
                            create_ticket_from_email(email, result, token)
                    mark_as_read(token, eid)
                    processed_emails.add(eid)
        except Exception as e:
            print(f"❌ Checker error: {e}")
        time.sleep(120)


# ─────────────────────────────────────────
# PAGE ROUTES
# ─────────────────────────────────────────
@app.route("/")
def index():
    return redirect(url_for('dashboard')) if 'user_id' in session else redirect(url_for('login'))

@app.route("/login")
def login():
    return redirect(url_for('dashboard')) if 'user_id' in session else render_template("login.html")

@app.route("/register")
def register():
    return redirect(url_for('dashboard')) if 'user_id' in session else render_template("register.html")

@app.route("/dashboard")
@login_required
def dashboard():
    return render_template("dashboard.html", user_name=session.get('name'),
                           user_role=session.get('role'), user_email=session.get('email'))

@app.route("/ticket/<int:ticket_id>")
@login_required
def ticket_detail(ticket_id):
    return render_template("ticket.html", ticket_id=ticket_id,
                           user_name=session.get('name'), user_role=session.get('role'))

@app.route("/analytics")
@admin_required
def analytics():
    return render_template("analytics.html", user_name=session.get('name'), user_role=session.get('role'))

@app.route("/profile")
@login_required
def profile():
    return render_template("profile.html", user_name=session.get('name'),
                           user_role=session.get('role'), user_email=session.get('email'))

@app.route("/settings")
@admin_required
def settings_page():
    return render_template("settings.html", user_name=session.get('name'), user_role=session.get('role'))

@app.route("/audit")
@admin_required
def audit_page():
    return render_template("audit.html", user_name=session.get('name'), user_role=session.get('role'))

@app.route("/logout")
def logout():
    log_audit("Logged out", "user", session.get('user_id', ''))
    session.clear()
    return redirect(url_for('login'))


# ─────────────────────────────────────────
# AUTH API
# ─────────────────────────────────────────
@app.route("/api/auth/login", methods=["POST"])
def api_login():
    d = request.json
    email = d.get("email", "").lower().strip()
    conn = get_db()
    u = conn.execute("SELECT * FROM users WHERE email=? AND password=?",
                     (email, hash_password(d.get("password", "")))).fetchone()
    conn.close()
    if not u:
        return jsonify({"error": "Invalid email or password"}), 401
    session.update({'user_id': u['id'], 'name': u['name'], 'email': u['email'], 'role': u['role']})
    log_audit("Logged in", "user", u['id'])
    return jsonify({"success": True, "role": u['role']})

@app.route("/api/auth/register", methods=["POST"])
def api_register():
    d = request.json
    name, email, pw = d.get("name", "").strip(), d.get("email", "").lower().strip(), d.get("password", "")
    if not all([name, email, pw]):
        return jsonify({"error": "All fields required"}), 400
    if not email.endswith(f"@{ALLOWED_DOMAIN}"):
        return jsonify({"error": f"Only @{ALLOWED_DOMAIN} emails allowed"}), 400
    if len(pw) < 6:
        return jsonify({"error": "Password min 6 characters"}), 400
    conn = get_db()
    try:
        conn.execute("INSERT INTO users (name,email,password,role,created_at) VALUES (?,?,?,?,?)",
                     (name, email, hash_password(pw), "sales", datetime.now().strftime('%Y-%m-%d %H:%M:%S')))
        conn.commit()
        conn.close()
        return jsonify({"success": True})
    except sqlite3.IntegrityError:
        conn.close()
        return jsonify({"error": "Email already registered"}), 400

@app.route("/api/auth/change_password", methods=["POST"])
@login_required
def change_password():
    d = request.json
    conn = get_db()
    u = conn.execute("SELECT * FROM users WHERE id=?", (session['user_id'],)).fetchone()
    if u['password'] != hash_password(d.get("current_password", "")):
        conn.close()
        return jsonify({"error": "Current password is incorrect"}), 400
    if len(d.get("new_password", "")) < 6:
        conn.close()
        return jsonify({"error": "New password min 6 characters"}), 400
    conn.execute("UPDATE users SET password=? WHERE id=?",
                 (hash_password(d["new_password"]), session['user_id']))
    conn.commit()
    conn.close()
    return jsonify({"success": True})


# ─────────────────────────────────────────
# TICKETS API
# ─────────────────────────────────────────
def compute_sla(ticket, sla):
    """Return dict with sla_status and hours_left/overdue."""
    if ticket["status"] == "Closed":
        return {"sla_status": "met", "label": "Completed"}
    sev = ticket["severity"] or "low"
    hours = sla.get(sev, 72)
    try:
        created = datetime.strptime(ticket["created_at"], '%Y-%m-%d %H:%M:%S')
    except:
        return {"sla_status": "unknown", "label": ""}
    deadline = created + timedelta(hours=hours)
    remaining = (deadline - datetime.now()).total_seconds() / 3600
    if remaining < 0:
        return {"sla_status": "overdue", "label": f"Overdue by {abs(int(remaining))}h"}
    elif remaining < 2:
        return {"sla_status": "urgent", "label": f"{int(remaining)}h left"}
    return {"sla_status": "ok", "label": f"{int(remaining)}h left"}


@app.route("/api/tickets")
@login_required
def get_tickets():
    status = request.args.get("status", "all")
    severity = request.args.get("severity", "all")
    search = request.args.get("search", "").strip()
    conn = get_db()
    if session.get('role') == 'admin':
        q = "SELECT t.*, u.name as assigned_name FROM tickets t LEFT JOIN users u ON t.assigned_to_id=u.id WHERE 1=1"
        p = []
    else:
        q = "SELECT t.*, u.name as assigned_name FROM tickets t LEFT JOIN users u ON t.assigned_to_id=u.id WHERE t.assigned_to_id=?"
        p = [session['user_id']]
    if status != "all":
        q += " AND t.status=?"; p.append(status)
    if severity != "all":
        q += " AND t.severity=?"; p.append(severity)
    if search:
        q += " AND (t.subject LIKE ? OR t.sender_name LIKE ? OR t.ticket_number LIKE ?)"
        p += [f"%{search}%"] * 3
    q += " ORDER BY t.created_at DESC"
    sla = get_sla_hours()
    tickets = []
    for row in conn.execute(q, p).fetchall():
        d = dict(row)
        d.update(compute_sla(row, sla))
        tickets.append(d)
    conn.close()
    return jsonify(tickets)


@app.route("/api/ticket/<int:ticket_id>")
@login_required
def get_ticket(ticket_id):
    conn = get_db()
    t = conn.execute('''SELECT t.*, u.name as assigned_name, u.email as assigned_email
                        FROM tickets t LEFT JOIN users u ON t.assigned_to_id=u.id WHERE t.id=?''', (ticket_id,)).fetchone()
    if not t:
        conn.close()
        return jsonify({"error": "Not found"}), 404
    if session.get('role') != 'admin' and t['assigned_to_id'] != session['user_id']:
        conn.close()
        return jsonify({"error": "Access denied"}), 403
    comments = [dict(c) for c in conn.execute("SELECT * FROM comments WHERE ticket_id=? ORDER BY created_at", (ticket_id,)).fetchall()]
    atts = [dict(a) for a in conn.execute("SELECT * FROM attachments WHERE ticket_id=? ORDER BY created_at", (ticket_id,)).fetchall()]
    conn.close()
    result = dict(t)
    result.update(compute_sla(t, get_sla_hours()))
    result["comments"] = comments
    result["attachments"] = atts
    return jsonify(result)


@app.route("/api/ticket/<int:ticket_id>/update", methods=["POST"])
@login_required
def update_ticket(ticket_id):
    d = request.json
    conn = get_db()
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    t = conn.execute("SELECT * FROM tickets WHERE id=?", (ticket_id,)).fetchone()
    if not t:
        conn.close()
        return jsonify({"error": "Not found"}), 404
    new_status = d.get("status", t["status"])
    if session.get('role') != 'admin':
        if t['assigned_to_id'] != session['user_id']:
            conn.close()
            return jsonify({"error": "Access denied"}), 403
        if new_status == "Closed":
            conn.close()
            return jsonify({"error": "Only Admin can mark as Closed"}), 403

    assigned = t["assigned_to_id"]
    assignment_changed = False
    if session.get('role') == 'admin' and "assigned_to_id" in d:
        new_assigned = d.get("assigned_to_id") or None
        if str(new_assigned) != str(assigned):
            assignment_changed = True
        assigned = new_assigned

    resolved_at = t["resolved_at"]
    if new_status == "Closed" and t["status"] != "Closed":
        resolved_at = now

    due_date = d.get("due_date", t["due_date"]) if "due_date" in d else t["due_date"]

    # Approval workflow: when someone sets "Pending Resolution", it awaits admin approval
    approval_state = t["approval_state"]
    if new_status == "Pending Resolution" and t["status"] != "Pending Resolution":
        approval_state = "pending"
    elif new_status in ("Open", "In Progress"):
        approval_state = None  # back to active work, no pending approval

    conn.execute('''UPDATE tickets SET status=?, assigned_to_id=?, notes=?, due_date=?, resolved_at=?, approval_state=?, updated_at=? WHERE id=?''',
                 (new_status, assigned, d.get("notes", t["notes"]), due_date, resolved_at, approval_state, now, ticket_id))
    conn.commit()

    # Build audit detail describing what changed
    changes = []
    if new_status != t["status"]:
        changes.append(f"status: {t['status']} → {new_status}")
    if assignment_changed:
        au = conn.execute("SELECT name FROM users WHERE id=?", (assigned,)).fetchone() if assigned else None
        changes.append(f"assigned to: {au['name'] if au else 'Unassigned'}")
    if "due_date" in d and due_date != t["due_date"]:
        changes.append(f"due date: {due_date or 'cleared'}")
    conn.close()

    if changes:
        log_audit("Updated ticket", "ticket", t["ticket_number"], "; ".join(changes))

    # Notify ADMIN when a status change happens (so they don't have to check each ticket)
    if new_status != t["status"]:
        actor = session.get('name', 'Someone')
        if approval_state == "pending":
            add_notification(
                f"⚠️ APPROVAL NEEDED: {actor} marked {t['ticket_number']} as Pending Resolution",
                ticket_id, t["ticket_number"], "admin")
        else:
            add_notification(
                f"{actor} changed {t['ticket_number']} status: {t['status']} → {new_status}",
                ticket_id, t["ticket_number"], "admin")

    # Send notification if newly assigned
    if assignment_changed and assigned:
        threading.Thread(target=notify_assignment, args=(ticket_id,), daemon=True).start()

    return jsonify({"success": True})


@app.route("/api/ticket/<int:ticket_id>/approve", methods=["POST"])
@admin_required
def approve_ticket(ticket_id):
    """Admin approves the resolution -> ticket is Closed."""
    conn = get_db()
    t = conn.execute("SELECT * FROM tickets WHERE id=?", (ticket_id,)).fetchone()
    if not t:
        conn.close()
        return jsonify({"error": "Not found"}), 404
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    conn.execute('''UPDATE tickets SET status='Closed', approval_state='approved',
                    resolved_at=?, updated_at=? WHERE id=?''', (now, now, ticket_id))
    note = (request.json or {}).get("note", "").strip()
    msg = f"✅ Resolution APPROVED by {session.get('name')}" + (f": {note}" if note else "")
    conn.execute("INSERT INTO comments (ticket_id,author,message,created_at) VALUES (?,?,?,?)",
                 (ticket_id, session.get('name'), msg, now))
    conn.commit()
    conn.close()
    log_audit("Approved resolution", "ticket", t["ticket_number"], note)
    return jsonify({"success": True})


@app.route("/api/ticket/<int:ticket_id>/reject", methods=["POST"])
@admin_required
def reject_ticket(ticket_id):
    """Admin rejects the resolution -> ticket goes back to In Progress."""
    conn = get_db()
    t = conn.execute("SELECT * FROM tickets WHERE id=?", (ticket_id,)).fetchone()
    if not t:
        conn.close()
        return jsonify({"error": "Not found"}), 404
    reason = (request.json or {}).get("reason", "").strip()
    if not reason:
        conn.close()
        return jsonify({"error": "A reason is required when rejecting"}), 400
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    conn.execute('''UPDATE tickets SET status='In Progress', approval_state='rejected',
                    updated_at=? WHERE id=?''', (now, ticket_id))
    conn.execute("INSERT INTO comments (ticket_id,author,message,created_at) VALUES (?,?,?,?)",
                 (ticket_id, session.get('name'), f"❌ Resolution REJECTED by {session.get('name')}: {reason}", now))
    conn.commit()
    conn.close()
    log_audit("Rejected resolution", "ticket", t["ticket_number"], reason)
    # Email the assigned salesperson about the rejection
    threading.Thread(target=notify_rejection, args=(ticket_id, reason), daemon=True).start()
    return jsonify({"success": True})


@app.route("/api/ticket/<int:ticket_id>/comment", methods=["POST"])
@login_required
def add_comment(ticket_id):
    d = request.json
    msg = d.get("message", "").strip()
    if not msg:
        return jsonify({"error": "Empty comment"}), 400
    conn = get_db()
    t = conn.execute("SELECT * FROM tickets WHERE id=?", (ticket_id,)).fetchone()
    if session.get('role') != 'admin' and t['assigned_to_id'] != session['user_id']:
        conn.close()
        return jsonify({"error": "Access denied"}), 403
    conn.execute("INSERT INTO comments (ticket_id,author,message,created_at) VALUES (?,?,?,?)",
                 (ticket_id, session.get('name'), msg, datetime.now().strftime('%Y-%m-%d %H:%M:%S')))
    conn.commit()
    conn.close()
    log_audit("Added comment", "ticket", t["ticket_number"], msg[:100])
    return jsonify({"success": True})


@app.route("/api/ticket/create_manual", methods=["POST"])
@admin_required
def create_manual():
    d = request.json
    conn = get_db()
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    tn = generate_ticket_number()
    conn.execute('''INSERT INTO tickets (ticket_number,subject,sender_email,sender_name,body,category,severity,ai_reason,status,created_at,updated_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?)''',
                 (tn, d.get("subject"), d.get("sender_email"), d.get("sender_name"), d.get("body"),
                  d.get("category", "complaint"), d.get("severity", "medium"), "Manually created", "Open", now, now))
    conn.commit()
    conn.close()
    log_audit("Created manual ticket", "ticket", tn, d.get("subject", ""))
    return jsonify({"success": True, "ticket_number": tn})


@app.route("/api/ticket/<int:ticket_id>/delete", methods=["POST"])
@admin_required
def delete_ticket(ticket_id):
    conn = get_db()
    t = conn.execute("SELECT ticket_number FROM tickets WHERE id=?", (ticket_id,)).fetchone()
    tnum = t["ticket_number"] if t else str(ticket_id)
    atts = conn.execute("SELECT stored_name FROM attachments WHERE ticket_id=?", (ticket_id,)).fetchall()
    for a in atts:
        try:
            os.remove(os.path.join(ATTACHMENTS_DIR, a["stored_name"]))
        except FileNotFoundError:
            pass
    conn.execute("DELETE FROM attachments WHERE ticket_id=?", (ticket_id,))
    conn.execute("DELETE FROM comments WHERE ticket_id=?", (ticket_id,))
    conn.execute("DELETE FROM tickets WHERE id=?", (ticket_id,))
    conn.commit()
    conn.close()
    log_audit("Deleted ticket", "ticket", tnum)
    return jsonify({"success": True})


# ─────────────────────────────────────────
# ATTACHMENTS
# ─────────────────────────────────────────
@app.route("/api/ticket/<int:ticket_id>/upload", methods=["POST"])
@login_required
def upload_att(ticket_id):
    conn = get_db()
    t = conn.execute("SELECT * FROM tickets WHERE id=?", (ticket_id,)).fetchone()
    if session.get('role') != 'admin' and t['assigned_to_id'] != session['user_id']:
        conn.close()
        return jsonify({"error": "Access denied"}), 403
    if 'file' not in request.files or request.files['file'].filename == '':
        conn.close()
        return jsonify({"error": "No file"}), 400
    f = request.files['file']
    name = secure_filename(f.filename)
    stored = f"{ticket_id}_{int(time.time())}_{name}"
    f.save(os.path.join(ATTACHMENTS_DIR, stored))
    conn.execute('''INSERT INTO attachments (ticket_id,filename,stored_name,source,uploaded_by,created_at)
                    VALUES (?,?,?,?,?,?)''',
                 (ticket_id, name, stored, "upload", session.get('name'), datetime.now().strftime('%Y-%m-%d %H:%M:%S')))
    conn.commit()
    conn.close()
    return jsonify({"success": True})


@app.route("/api/attachment/<int:aid>/download")
@login_required
def download_att(aid):
    conn = get_db()
    a = conn.execute("SELECT * FROM attachments WHERE id=?", (aid,)).fetchone()
    if not a:
        conn.close()
        return jsonify({"error": "Not found"}), 404
    t = conn.execute("SELECT * FROM tickets WHERE id=?", (a['ticket_id'],)).fetchone()
    conn.close()
    if session.get('role') != 'admin' and t['assigned_to_id'] != session['user_id']:
        return jsonify({"error": "Access denied"}), 403
    return send_from_directory(ATTACHMENTS_DIR, a['stored_name'], as_attachment=True, download_name=a['filename'])


@app.route("/api/attachment/<int:aid>/view")
@login_required
def view_att(aid):
    conn = get_db()
    a = conn.execute("SELECT * FROM attachments WHERE id=?", (aid,)).fetchone()
    if not a:
        conn.close()
        return jsonify({"error": "Not found"}), 404
    t = conn.execute("SELECT * FROM tickets WHERE id=?", (a['ticket_id'],)).fetchone()
    conn.close()
    if session.get('role') != 'admin' and t['assigned_to_id'] != session['user_id']:
        return jsonify({"error": "Access denied"}), 403
    # as_attachment=False → browser displays it inline instead of downloading
    return send_from_directory(ATTACHMENTS_DIR, a['stored_name'], as_attachment=False)


@app.route("/api/attachment/<int:aid>/delete", methods=["POST"])
@admin_required
def delete_att(aid):
    conn = get_db()
    a = conn.execute("SELECT * FROM attachments WHERE id=?", (aid,)).fetchone()
    if a:
        try:
            os.remove(os.path.join(ATTACHMENTS_DIR, a['stored_name']))
        except FileNotFoundError:
            pass
        conn.execute("DELETE FROM attachments WHERE id=?", (aid,))
        conn.commit()
    conn.close()
    return jsonify({"success": True})


# ─────────────────────────────────────────
# STATS + ANALYTICS
# ─────────────────────────────────────────
@app.route("/api/stats")
@login_required
def stats():
    conn = get_db()
    if session.get('role') == 'admin':
        w, p = "1=1", []
    else:
        w, p = "assigned_to_id=?", [session['user_id']]
    def cnt(extra="", ep=[]):
        return conn.execute(f"SELECT COUNT(*) FROM tickets WHERE {w}{extra}", p + ep).fetchone()[0]
    s = {"total": cnt(), "open": cnt(" AND status='Open'"),
         "in_progress": cnt(" AND status='In Progress'"),
         "pending": cnt(" AND status='Pending Resolution'"),
         "closed": cnt(" AND status='Closed'")}
    # Overdue count
    sla = get_sla_hours()
    overdue = 0
    for row in conn.execute(f"SELECT * FROM tickets WHERE {w} AND status != 'Closed'", p).fetchall():
        if compute_sla(row, sla)["sla_status"] == "overdue":
            overdue += 1
    s["overdue"] = overdue
    conn.close()
    return jsonify(s)


@app.route("/api/analytics")
@admin_required
def analytics_data():
    # Date range filter (optional)
    from_date = request.args.get("from", "").strip()
    to_date = request.args.get("to", "").strip()

    # Build WHERE clause for date range on created_at
    date_where = ""
    date_params = []
    if from_date:
        date_where += " AND date(t.created_at) >= ?"
        date_params.append(from_date)
    if to_date:
        date_where += " AND date(t.created_at) <= ?"
        date_params.append(to_date)

    conn = get_db()
    # Tickets per person
    per_person = [dict(r) for r in conn.execute(f'''
        SELECT u.name, COUNT(t.id) as count FROM users u
        LEFT JOIN tickets t ON t.assigned_to_id=u.id AND 1=1 {date_where}
        GROUP BY u.id HAVING count > 0 ORDER BY count DESC''', date_params).fetchall()]
    # By category
    by_cat = [dict(r) for r in conn.execute(f'''
        SELECT category, COUNT(*) as count FROM tickets t WHERE 1=1 {date_where}
        GROUP BY category ORDER BY count DESC''', date_params).fetchall()]
    # By severity
    by_sev = [dict(r) for r in conn.execute(f'''
        SELECT severity, COUNT(*) as count FROM tickets t WHERE 1=1 {date_where}
        GROUP BY severity''', date_params).fetchall()]
    # By status
    by_status = [dict(r) for r in conn.execute(f'''
        SELECT status, COUNT(*) as count FROM tickets t WHERE 1=1 {date_where}
        GROUP BY status''', date_params).fetchall()]
    # Avg resolution time (hours)
    resolved = conn.execute(f'''SELECT created_at, resolved_at FROM tickets t
        WHERE resolved_at IS NOT NULL {date_where}''', date_params).fetchall()
    total_h, n = 0, 0
    for r in resolved:
        try:
            c = datetime.strptime(r["created_at"], '%Y-%m-%d %H:%M:%S')
            rr = datetime.strptime(r["resolved_at"], '%Y-%m-%d %H:%M:%S')
            total_h += (rr - c).total_seconds() / 3600
            n += 1
        except:
            pass
    avg_res = round(total_h / n, 1) if n else 0

    # Total tickets in range
    total_in_range = conn.execute(f"SELECT COUNT(*) FROM tickets t WHERE 1=1 {date_where}", date_params).fetchone()[0]
    conn.close()
    return jsonify({"per_person": per_person, "by_category": by_cat,
                    "by_severity": by_sev, "by_status": by_status,
                    "avg_resolution_hours": avg_res, "total_resolved": n,
                    "total_in_range": total_in_range})


# ─────────────────────────────────────────
# USERS
# ─────────────────────────────────────────
@app.route("/api/users")
@login_required
def users():
    conn = get_db()
    if session.get('role') == 'admin':
        u = [dict(r) for r in conn.execute("SELECT id,name,email,role,created_at FROM users").fetchall()]
    else:
        u = [dict(r) for r in conn.execute("SELECT id,name,email,role FROM users WHERE role='sales'").fetchall()]
    conn.close()
    return jsonify(u)


@app.route("/api/user/mystats")
@login_required
def my_stats():
    conn = get_db()
    uid = session['user_id']
    total = conn.execute("SELECT COUNT(*) FROM tickets WHERE assigned_to_id=?", (uid,)).fetchone()[0]
    resolved = conn.execute("SELECT COUNT(*) FROM tickets WHERE assigned_to_id=? AND status='Closed'", (uid,)).fetchone()[0]
    open_c = conn.execute("SELECT COUNT(*) FROM tickets WHERE assigned_to_id=? AND status IN ('Open','In Progress','Pending Resolution')", (uid,)).fetchone()[0]
    conn.close()
    return jsonify({"total": total, "resolved": resolved, "open": open_c})


@app.route("/api/users/<int:uid>/promote", methods=["POST"])
@admin_required
def promote(uid):
    conn = get_db()
    u = conn.execute("SELECT name FROM users WHERE id=?", (uid,)).fetchone()
    conn.execute("UPDATE users SET role='admin' WHERE id=?", (uid,)); conn.commit(); conn.close()
    log_audit("Promoted to admin", "user", uid, u["name"] if u else "")
    return jsonify({"success": True})

@app.route("/api/users/<int:uid>/demote", methods=["POST"])
@admin_required
def demote(uid):
    if uid == session['user_id']:
        return jsonify({"error": "Cannot demote yourself"}), 400
    conn = get_db()
    u = conn.execute("SELECT name FROM users WHERE id=?", (uid,)).fetchone()
    conn.execute("UPDATE users SET role='sales' WHERE id=?", (uid,)); conn.commit(); conn.close()
    log_audit("Removed admin rights", "user", uid, u["name"] if u else "")
    return jsonify({"success": True})

@app.route("/api/users/<int:uid>/delete", methods=["POST"])
@admin_required
def delete_user(uid):
    if uid == session['user_id']:
        return jsonify({"error": "Cannot delete yourself"}), 400
    conn = get_db()
    u = conn.execute("SELECT name FROM users WHERE id=?", (uid,)).fetchone()
    conn.execute("UPDATE tickets SET assigned_to_id=NULL WHERE assigned_to_id=?", (uid,))
    conn.execute("DELETE FROM users WHERE id=?", (uid,))
    conn.commit(); conn.close()
    log_audit("Deleted user", "user", uid, u["name"] if u else "")
    return jsonify({"success": True})


# ─────────────────────────────────────────
# AUDIT LOG API
# ─────────────────────────────────────────
@app.route("/api/audit")
@admin_required
def get_audit():
    limit = int(request.args.get("limit", 200))
    conn = get_db()
    rows = [dict(r) for r in conn.execute(
        "SELECT * FROM audit_log ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()]
    conn.close()
    return jsonify(rows)


@app.route("/api/skipped")
@admin_required
def get_skipped():
    limit = int(request.args.get("limit", 200))
    conn = get_db()
    rows = [dict(r) for r in conn.execute(
        "SELECT * FROM skipped_log ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()]
    conn.close()
    return jsonify(rows)


@app.route("/skipped")
@admin_required
def skipped_page():
    return render_template("skipped.html", user_name=session.get('name'), user_role=session.get('role'))


@app.route("/api/notifications")
@login_required
def get_notifications():
    if session.get('role') != 'admin':
        return jsonify({"count": 0, "items": []})
    conn = get_db()
    items = [dict(r) for r in conn.execute(
        "SELECT * FROM notifications WHERE for_role='admin' ORDER BY created_at DESC LIMIT 30").fetchall()]
    count = conn.execute("SELECT COUNT(*) FROM notifications WHERE for_role='admin' AND is_read=0").fetchone()[0]
    conn.close()
    return jsonify({"count": count, "items": items})


@app.route("/api/notifications/read", methods=["POST"])
@admin_required
def mark_notifications_read():
    conn = get_db()
    conn.execute("UPDATE notifications SET is_read=1 WHERE for_role='admin'")
    conn.commit()
    conn.close()
    return jsonify({"success": True})


# ─────────────────────────────────────────
# MAILBOX → PERSON MAPPING (auto-assign)
# ─────────────────────────────────────────
@app.route("/api/mailbox_map")
@admin_required
def get_mailbox_map():
    conn = get_db()
    rows = [dict(r) for r in conn.execute('''SELECT m.id, m.mailbox, m.user_id, u.name as user_name, u.email as user_email
                                             FROM mailbox_map m LEFT JOIN users u ON m.user_id=u.id
                                             ORDER BY m.mailbox''').fetchall()]
    conn.close()
    return jsonify(rows)


@app.route("/api/mailbox_map", methods=["POST"])
@admin_required
def add_mailbox_map():
    d = request.json
    mailbox = (d.get("mailbox") or "").lower().strip()
    user_id = d.get("user_id")
    if not mailbox or not user_id:
        return jsonify({"error": "Mailbox and user are required"}), 400
    conn = get_db()
    try:
        conn.execute("INSERT OR REPLACE INTO mailbox_map (mailbox, user_id, created_at) VALUES (?,?,?)",
                     (mailbox, user_id, datetime.now().strftime('%Y-%m-%d %H:%M:%S')))
        conn.commit()
        conn.close()
        log_audit("Set mailbox mapping", "mailbox", mailbox)
        return jsonify({"success": True})
    except Exception as e:
        conn.close()
        return jsonify({"error": str(e)}), 400


@app.route("/api/mailbox_map/<int:map_id>/delete", methods=["POST"])
@admin_required
def delete_mailbox_map(map_id):
    conn = get_db()
    conn.execute("DELETE FROM mailbox_map WHERE id=?", (map_id,))
    conn.commit()
    conn.close()
    return jsonify({"success": True})


# ─────────────────────────────────────────
# SETTINGS (SLA)
# ─────────────────────────────────────────
@app.route("/api/settings/sla", methods=["GET"])
@login_required
def get_sla():
    return jsonify(get_sla_hours())

@app.route("/api/settings/sla", methods=["POST"])
@admin_required
def set_sla():
    d = request.json
    conn = get_db()
    for sev in ["high", "medium", "low"]:
        if sev in d:
            conn.execute("INSERT OR REPLACE INTO settings (key,value) VALUES (?,?)", (f"sla_{sev}", str(int(d[sev]))))
    conn.commit()
    conn.close()
    log_audit("Updated SLA settings", "settings", "", str(d))
    return jsonify({"success": True})


if __name__ == "__main__":
    init_db()
    backup_database()  # Backup on startup
    threading.Thread(target=email_checker, daemon=True).start()
    threading.Thread(target=backup_scheduler, daemon=True).start()
    print("🚀 Complaint Ticket System Started!")
    print(f"🔑 Admin: {ADMIN_EMAIL}")
    print("💾 Auto-backup: every 24h to /backups")
    print("🌐 http://localhost:5000")
    app.run(debug=False, port=5000)
