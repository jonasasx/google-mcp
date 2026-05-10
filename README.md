# google-mcp

A [FastMCP](https://github.com/jlowin/fastmcp) server providing Claude Code with multi-account access to Google Workspace: Gmail, Calendar, Drive, Docs, and Sheets.

## Features

- **Multi-account** — authenticate multiple Google accounts (e.g. `work`, `personal`) and switch via the `account` parameter
- **Gmail** — search, read, send, draft
- **Calendar** — list/create/update/delete events, list calendars
- **Drive** — search, download, export, upload, copy, move, rename, delete, share, permissions, revisions
- **Docs** — read, create, append, replace, insert/delete text, format text & paragraphs, tables, images, comments
- **Sheets** — read, update, append, create, add/delete sheets, format cells, borders, merge, data validation, conditional formatting, protect ranges

## Setup

### 1. Install dependencies

```bash
python -m venv .venv
.venv/Scripts/pip install -r requirements.txt   # Windows
# or
.venv/bin/pip install -r requirements.txt       # Linux/macOS
```

### 2. Create Google OAuth credentials

1. Go to [Google Cloud Console](https://console.cloud.google.com/) → APIs & Services → Credentials
2. Create an **OAuth 2.0 Client ID** (Desktop app)
3. Download the JSON and save as `client_secret.json` in the project root
4. Enable these APIs: Gmail API, Google Calendar API, Google Drive API, Google Docs API, Google Sheets API

### 3. Authenticate accounts

```bash
# Authenticate a "work" account
python server.py auth --account work --email your@work.com

# Authenticate a "personal" account
python server.py auth --account personal --email your@personal.com
```

This opens a browser (or prints a URL). After granting access, tokens are saved to `data/token_<account>.json`.

### 4. Register with Claude Code

```bash
claude mcp add --scope user google-mcp -- \
  /path/to/.venv/bin/python /path/to/server.py serve
```

On Windows:
```
claude mcp add --scope user google-mcp -- C:\path\to\.venv\Scripts\python.exe C:\path\to\server.py serve
```

## Usage

All tools accept an optional `account` parameter. If omitted, the first available account is used.

```
list_accounts()                          # see authenticated accounts
gmail_search(query="is:unread", account="work")
calendar_list_events(time_min="2026-01-01T00:00:00Z", account="personal")
drive_search(query="name contains 'report'")
sheets_read(spreadsheet_id="...", range="Sheet1!A1:Z100")
```

## Security

- `client_secret.json` and `data/token_*.json` are excluded from git (see `.gitignore`)
- Never commit OAuth credentials or tokens

## Requirements

- Python 3.10+
- See `requirements.txt`
