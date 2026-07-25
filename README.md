# AI-Powered Complaint Detection & Ticketing System

An end-to-end system that automatically reads incoming sales emails, uses an LLM to detect genuine customer complaints, converts them into trackable tickets, and routes them to the right salesperson — with a full management approval workflow, SLA tracking, and analytics.

Built with Python, Flask, SQLite, the Microsoft Graph API, and the Groq LLM API.

---

## Why I built it

Customer complaints arrive mixed in with routine business email. Simple keyword filters miss complaints that don't contain obvious trigger words, and there's no structured way to confirm an issue was actually resolved. This system reads the **full content** of each email with an LLM, so subtle complaints are still caught, and enforces an approval step so nothing is closed without sign-off.

---

## Key features

- **Full-content AI classification** — the LLM reads the entire email rather than matching keywords, catching complaints that keyword filters miss.
- **Thread-aware analysis** — when a customer replies to a long email chain, the system splits the message and classifies only the *latest* reply, so previously resolved issues aren't re-flagged.
- **Automatic ticket routing** — tickets are auto-assigned based on which mailbox received the email (configurable mailbox → user mapping).
- **Approval workflow** — salespeople submit resolutions; an admin approves (closing the ticket) or rejects with a reason (returning it and notifying the salesperson by email).
- **SLA tracking** — per-severity deadlines (configurable), with overdue tickets flagged.
- **Role-based access** — enforced server-side: salespeople see only their own tickets; analytics is admin-only.
- **Analytics dashboard** — tickets per person, complaints by category, average resolution time, filterable by date range (Chart.js).
- **Audit trail** — every action (logins, status changes, assignments, approvals) is logged with actor and timestamp.
- **Attachments** — files from customer emails are captured and previewable in-browser; signature/social icons are filtered out.
- **Automatic backups** — the database is backed up on startup and every 24 hours.
- **Cost-efficient** — token-saving pre-processing, cached auth tokens, and duplicate detection. Runs on free-tier services.

---

## Architecture

```
        Customer email
              │
     ┌────────▼─────────┐
     │  Microsoft 365   │
     │    Mailbox       │
     └────────┬─────────┘
              │  Graph API (OAuth 2.0)
     ┌────────▼──────────────────────┐
     │   Python / Flask backend      │
     │   • Email poller (bg thread)  │
     │   • AI classifier             │
     │   • Ticket engine             │
     └────────┬──────────────────────┘
              │
       ┌──────▼──────┐        ┌─────────────────────┐
       │  Groq LLM   │        │  Web dashboard      │
       │ (Llama 3.3) │        │  (HTML/CSS/JS)      │
       └─────────────┘        └─────────────────────┘
              │                        │
       ┌──────▼────────────────────────▼──────┐
       │           SQLite database             │
       └───────────────────────────────────────┘
```

The email poller runs on a background thread, so mailbox polling never blocks the web UI.

---

## Tech stack

| Layer     | Technology |
|-----------|------------|
| Backend   | Python 3, Flask |
| Database  | SQLite (auto-migrating schema) |
| Email     | Microsoft Graph API (OAuth 2.0 client-credentials flow) |
| AI        | Groq API — Llama 3.3 70B |
| Frontend  | HTML, CSS, vanilla JavaScript, Chart.js |
| Auth      | Server-side sessions, SHA-256 password hashing |

---

## How the AI classification works

1. **Pre-processing** — HTML is stripped and trailing signature blocks removed, cutting token usage ~30% without losing message content.
2. **Thread splitting** — the body is split at the first quoted-reply marker (`From:/Sent:/To:` blocks, `On … wrote:`, `-----Original Message-----`). The latest message and the quoted history are both sent to the model, but the prompt constrains the decision to the latest message.
3. **Structured output** — the model returns strict JSON: `{ category, should_forward, severity, reason }`.
4. **Ticket creation** — if `should_forward` is true, a ticket is created, auto-assigned, and the assignee is notified.

---

## Ticket lifecycle

```
Open → In Progress → Pending Resolution → [admin approval] → Closed
                            ▲                   │
                            └──── rejected ──────┘
```

---

## Getting started

### Prerequisites
- Python 3.9+
- An Azure AD app registration with `Mail.Read` and `Mail.Send` application permissions
- A Groq API key (free — [console.groq.com](https://console.groq.com))

### Setup

```bash
# 1. Clone
git clone https://github.com/yourusername/complaint-detection-system.git
cd complaint-detection-system

# 2. Install dependencies
pip install -r requirements.txt

# 3. Configure
cp .env.example .env
# then edit .env with your Azure + Groq credentials

# 4. Run
python app.py
```

Open `http://localhost:5000`. An admin account is created on first run from the `ADMIN_EMAIL` / `ADMIN_PASSWORD` values in your `.env`.

---

## Configuration

All configuration is via `.env` (see `.env.example`):

| Variable | Purpose |
|----------|---------|
| `CLIENT_ID`, `TENANT_ID`, `CLIENT_SECRET` | Azure AD app credentials |
| `EMAIL_ADDRESS` | Mailbox to monitor |
| `GROQ_API_KEY`, `AI_MODEL` | LLM access and model choice |
| `ADMIN_EMAIL`, `ADMIN_PASSWORD` | Initial admin account |
| `ALLOWED_DOMAIN` | Domain permitted to register |
| `INTERNAL_DOMAINS` | Domains skipped as internal team |

---

## Project structure

```
complaint-detection-system/
├── app.py               # Flask backend: routes, email poller, AI, ticket engine
├── templates/           # Dashboard, ticket, analytics, settings, audit, login/register
├── static/              # Logo / assets
├── attachments/         # Runtime attachment storage (gitignored)
├── requirements.txt
└── .env.example
```

---

## Notes

- This project was built to solve a real workflow problem. Company-specific values have been replaced with generic placeholders.
- SQLite is used for simplicity; the data layer can be swapped for PostgreSQL/MySQL for higher-volume deployments.
- Secrets are never committed — see `.gitignore`.

---

## License

MIT — see [LICENSE](LICENSE).
