#!/usr/bin/env python3
"""
Google Workspace MCP Server — multi-account access to Gmail, Calendar, Drive, Docs, Sheets.

Usage:
  # First-time auth (opens browser or prints URL):
    python server.py auth --account work --email work@onecell.ai
    python server.py auth --account personal --email personal@gmail.com

  # Run MCP server (stdio transport for Claude Code):
    python server.py serve
"""

import argparse
import base64
import json
import sys
import mimetypes
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email import encoders
from pathlib import Path
from typing import Optional

from fastmcp import FastMCP

# Lazy imports — googleapiclient.discovery takes ~20s on first import (network call)
# and causes MCP stdio timeout. Import on first use instead.
_google_imports_done = False

def _ensure_google_imports():
    global _google_imports_done, Request, Credentials, InstalledAppFlow, build, MediaFileUpload, MediaIoBaseDownload
    if _google_imports_done:
        return
    from google.auth.transport.requests import Request as _Request
    from google.oauth2.credentials import Credentials as _Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow as _Flow
    from googleapiclient.discovery import build as _build
    from googleapiclient.http import MediaFileUpload as _Upload, MediaIoBaseDownload as _Download
    Request = _Request
    Credentials = _Credentials
    InstalledAppFlow = _Flow
    build = _build
    MediaFileUpload = _Upload
    MediaIoBaseDownload = _Download
    _google_imports_done = True

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

DATA_DIR = Path(__file__).parent / "data"
DATA_DIR.mkdir(exist_ok=True)
CLIENT_SECRET = Path(__file__).parent / "client_secret.json"

SCOPES = [
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/gmail.compose",
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/calendar",
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/documents",
    "https://www.googleapis.com/auth/spreadsheets",
]

# ---------------------------------------------------------------------------
# Auth helpers
# ---------------------------------------------------------------------------

def _token_path(account: str) -> Path:
    return DATA_DIR / f"token_{account}.json"


def _get_creds(account: str):
    """Load credentials for an account, refreshing if expired."""
    _ensure_google_imports()
    path = _token_path(account)
    if not path.exists():
        raise FileNotFoundError(
            f"Account '{account}' not authenticated. "
            f"Run: python server.py auth --account {account} --email <email>"
        )
    creds = Credentials.from_authorized_user_file(str(path), SCOPES)
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())
        path.write_text(creds.to_json())
    return creds


def _service(account: str, api: str, version: str):
    """Build a Google API service client."""
    _ensure_google_imports()
    return build(api, version, credentials=_get_creds(account), cache_discovery=False)


def _resolve_account(account: Optional[str]) -> str:
    """If account is None, pick the first available one."""
    if account:
        return account
    tokens = list(DATA_DIR.glob("token_*.json"))
    if not tokens:
        raise FileNotFoundError("No accounts authenticated yet.")
    return tokens[0].stem.replace("token_", "")


# ---------------------------------------------------------------------------
# MCP Server
# ---------------------------------------------------------------------------

mcp = FastMCP(
    name="google-workspace",
    instructions=(
        "Google Workspace tools for Gmail, Calendar, Drive, Docs, and Sheets. "
        "Use the 'account' parameter to select which Google account to use "
        "(e.g. 'work' or 'personal'). If omitted, the first available account is used. "
        "Call list_accounts first to see available accounts."
    ),
)


# -- Accounts ----------------------------------------------------------------

@mcp.tool(annotations={"readOnlyHint": True})
def list_accounts() -> list[dict]:
    """List all authenticated Google accounts."""
    results = []
    for p in DATA_DIR.glob("token_*.json"):
        name = p.stem.replace("token_", "")
        try:
            creds = _get_creds(name)
            results.append({"account": name, "valid": creds.valid, "expired": creds.expired})
        except Exception as e:
            results.append({"account": name, "error": str(e)})
    return results


# -- Gmail -------------------------------------------------------------------

@mcp.tool(annotations={"readOnlyHint": True})
def gmail_search(query: str, max_results: int = 10, account: str | None = None) -> list[dict]:
    """Search Gmail messages. Uses Gmail search syntax (from:, subject:, is:unread, etc.)."""
    account = _resolve_account(account)
    svc = _service(account, "gmail", "v1")
    resp = svc.users().messages().list(userId="me", q=query, maxResults=max_results).execute()
    messages = []
    for msg_ref in resp.get("messages", []):
        msg = svc.users().messages().get(userId="me", id=msg_ref["id"], format="metadata",
                                          metadataHeaders=["From", "To", "Subject", "Date"]).execute()
        headers = {h["name"]: h["value"] for h in msg.get("payload", {}).get("headers", [])}
        messages.append({
            "id": msg["id"],
            "threadId": msg["threadId"],
            "snippet": msg.get("snippet", ""),
            "from": headers.get("From", ""),
            "to": headers.get("To", ""),
            "subject": headers.get("Subject", ""),
            "date": headers.get("Date", ""),
            "labels": msg.get("labelIds", []),
        })
    return messages


@mcp.tool(annotations={"readOnlyHint": True})
def gmail_read(message_id: str, account: str | None = None) -> dict:
    """Read a full Gmail message by its ID. Returns headers and body text."""
    account = _resolve_account(account)
    svc = _service(account, "gmail", "v1")
    msg = svc.users().messages().get(userId="me", id=message_id, format="full").execute()
    headers = {h["name"]: h["value"] for h in msg.get("payload", {}).get("headers", [])}

    # Extract body
    body = ""
    payload = msg.get("payload", {})

    def _extract_text(part):
        if part.get("mimeType") == "text/plain" and part.get("body", {}).get("data"):
            return base64.urlsafe_b64decode(part["body"]["data"]).decode("utf-8", errors="replace")
        for sub in part.get("parts", []):
            t = _extract_text(sub)
            if t:
                return t
        return ""

    body = _extract_text(payload)
    if not body and payload.get("body", {}).get("data"):
        body = base64.urlsafe_b64decode(payload["body"]["data"]).decode("utf-8", errors="replace")

    attachments = []
    def _find_attachments(part):
        if part.get("filename"):
            attachments.append({
                "filename": part["filename"],
                "mimeType": part.get("mimeType", ""),
                "size": part.get("body", {}).get("size", 0),
                "attachmentId": part.get("body", {}).get("attachmentId", ""),
            })
        for sub in part.get("parts", []):
            _find_attachments(sub)

    _find_attachments(payload)

    return {
        "id": msg["id"],
        "threadId": msg["threadId"],
        "from": headers.get("From", ""),
        "to": headers.get("To", ""),
        "cc": headers.get("Cc", ""),
        "subject": headers.get("Subject", ""),
        "date": headers.get("Date", ""),
        "body": body,
        "attachments": attachments,
        "labels": msg.get("labelIds", []),
    }


@mcp.tool(annotations={"destructiveHint": True})
def gmail_send(
    to: str,
    subject: str,
    body: str,
    cc: str = "",
    reply_to_message_id: str = "",
    account: str | None = None,
) -> dict:
    """Send an email or reply to an existing thread."""
    account = _resolve_account(account)
    svc = _service(account, "gmail", "v1")

    message = MIMEText(body)
    message["to"] = to
    message["subject"] = subject
    if cc:
        message["cc"] = cc

    raw = base64.urlsafe_b64encode(message.as_bytes()).decode()
    send_body = {"raw": raw}

    if reply_to_message_id:
        orig = svc.users().messages().get(userId="me", id=reply_to_message_id, format="metadata",
                                           metadataHeaders=["Message-ID"]).execute()
        orig_headers = {h["name"]: h["value"] for h in orig.get("payload", {}).get("headers", [])}
        message["In-Reply-To"] = orig_headers.get("Message-ID", "")
        message["References"] = orig_headers.get("Message-ID", "")
        raw = base64.urlsafe_b64encode(message.as_bytes()).decode()
        send_body = {"raw": raw, "threadId": orig.get("threadId")}

    result = svc.users().messages().send(userId="me", body=send_body).execute()
    return {"id": result["id"], "threadId": result.get("threadId", ""), "status": "sent"}


@mcp.tool(annotations={"destructiveHint": True})
def gmail_draft(
    to: str,
    subject: str,
    body: str,
    cc: str = "",
    reply_to_message_id: str = "",
    account: str | None = None,
) -> dict:
    """Create a Gmail draft (does not send)."""
    account = _resolve_account(account)
    svc = _service(account, "gmail", "v1")

    message = MIMEText(body)
    message["to"] = to
    message["subject"] = subject
    if cc:
        message["cc"] = cc

    raw = base64.urlsafe_b64encode(message.as_bytes()).decode()
    msg_body = {"raw": raw}

    if reply_to_message_id:
        orig = svc.users().messages().get(userId="me", id=reply_to_message_id, format="metadata",
                                           metadataHeaders=["Message-ID"]).execute()
        orig_headers = {h["name"]: h["value"] for h in orig.get("payload", {}).get("headers", [])}
        message["In-Reply-To"] = orig_headers.get("Message-ID", "")
        message["References"] = orig_headers.get("Message-ID", "")
        raw = base64.urlsafe_b64encode(message.as_bytes()).decode()
        msg_body = {"raw": raw, "threadId": orig.get("threadId")}

    result = svc.users().drafts().create(userId="me", body={"message": msg_body}).execute()
    return {"draftId": result["id"], "status": "draft_created"}


# -- Calendar ----------------------------------------------------------------

@mcp.tool(annotations={"readOnlyHint": True})
def calendar_list_events(
    time_min: str = "",
    time_max: str = "",
    max_results: int = 20,
    calendar_id: str = "primary",
    account: str | None = None,
) -> list[dict]:
    """List calendar events. time_min/time_max in RFC3339 (e.g. '2026-03-30T00:00:00Z')."""
    account = _resolve_account(account)
    svc = _service(account, "calendar", "v3")
    kwargs = {
        "calendarId": calendar_id,
        "maxResults": max_results,
        "singleEvents": True,
        "orderBy": "startTime",
    }
    if time_min:
        kwargs["timeMin"] = time_min
    if time_max:
        kwargs["timeMax"] = time_max
    resp = svc.events().list(**kwargs).execute()
    events = []
    for ev in resp.get("items", []):
        events.append({
            "id": ev["id"],
            "summary": ev.get("summary", "(no title)"),
            "start": ev.get("start", {}).get("dateTime", ev.get("start", {}).get("date", "")),
            "end": ev.get("end", {}).get("dateTime", ev.get("end", {}).get("date", "")),
            "location": ev.get("location", ""),
            "description": ev.get("description", ""),
            "attendees": [a.get("email", "") for a in ev.get("attendees", [])],
            "status": ev.get("status", ""),
            "htmlLink": ev.get("htmlLink", ""),
        })
    return events


@mcp.tool(annotations={"readOnlyHint": True})
def calendar_list_calendars(account: str | None = None) -> list[dict]:
    """List all calendars accessible by the account."""
    account = _resolve_account(account)
    svc = _service(account, "calendar", "v3")
    resp = svc.calendarList().list().execute()
    return [
        {"id": c["id"], "summary": c.get("summary", ""), "primary": c.get("primary", False)}
        for c in resp.get("items", [])
    ]


@mcp.tool(annotations={"destructiveHint": True})
def calendar_create_event(
    summary: str,
    start: str,
    end: str,
    description: str = "",
    location: str = "",
    attendees: list[str] | None = None,
    calendar_id: str = "primary",
    account: str | None = None,
) -> dict:
    """Create a calendar event. start/end in RFC3339 (e.g. '2026-03-31T10:00:00+03:00')."""
    account = _resolve_account(account)
    svc = _service(account, "calendar", "v3")
    event = {
        "summary": summary,
        "start": {"dateTime": start},
        "end": {"dateTime": end},
    }
    if description:
        event["description"] = description
    if location:
        event["location"] = location
    if attendees:
        event["attendees"] = [{"email": e} for e in attendees]
    result = svc.events().insert(calendarId=calendar_id, body=event).execute()
    return {"id": result["id"], "htmlLink": result.get("htmlLink", ""), "status": "created"}


@mcp.tool(annotations={"destructiveHint": True})
def calendar_update_event(
    event_id: str,
    summary: str = "",
    start: str = "",
    end: str = "",
    description: str = "",
    location: str = "",
    calendar_id: str = "primary",
    account: str | None = None,
) -> dict:
    """Update an existing calendar event. Only provided fields are changed."""
    account = _resolve_account(account)
    svc = _service(account, "calendar", "v3")
    existing = svc.events().get(calendarId=calendar_id, eventId=event_id).execute()
    if summary:
        existing["summary"] = summary
    if start:
        existing["start"] = {"dateTime": start}
    if end:
        existing["end"] = {"dateTime": end}
    if description:
        existing["description"] = description
    if location:
        existing["location"] = location
    result = svc.events().update(calendarId=calendar_id, eventId=event_id, body=existing).execute()
    return {"id": result["id"], "htmlLink": result.get("htmlLink", ""), "status": "updated"}


@mcp.tool(annotations={"destructiveHint": True})
def calendar_delete_event(
    event_id: str,
    calendar_id: str = "primary",
    account: str | None = None,
) -> dict:
    """Delete a calendar event."""
    account = _resolve_account(account)
    svc = _service(account, "calendar", "v3")
    svc.events().delete(calendarId=calendar_id, eventId=event_id).execute()
    return {"status": "deleted", "event_id": event_id}


# -- Drive -------------------------------------------------------------------

@mcp.tool(annotations={"readOnlyHint": True})
def drive_search(
    query: str,
    max_results: int = 20,
    account: str | None = None,
) -> list[dict]:
    """Search Google Drive. Uses Drive search syntax (name contains 'X', mimeType='...', etc.).
    Simple text searches for file names: use query like "name contains 'report'"."""
    account = _resolve_account(account)
    svc = _service(account, "drive", "v3")
    resp = svc.files().list(
        q=query,
        pageSize=max_results,
        fields="files(id,name,mimeType,modifiedTime,size,webViewLink,parents)",
    ).execute()
    return resp.get("files", [])


@mcp.tool(annotations={"readOnlyHint": True})
def drive_download(
    file_id: str,
    save_path: str,
    account: str | None = None,
) -> dict:
    """Download a file from Google Drive to local path."""
    import io
    account = _resolve_account(account)
    svc = _service(account, "drive", "v3")
    request = svc.files().get_media(fileId=file_id)
    fh = io.BytesIO()
    downloader = MediaIoBaseDownload(fh, request)
    done = False
    while not done:
        _, done = downloader.next_chunk()
    Path(save_path).parent.mkdir(parents=True, exist_ok=True)
    Path(save_path).write_bytes(fh.getvalue())
    return {"status": "downloaded", "path": save_path, "size": len(fh.getvalue())}


@mcp.tool(annotations={"readOnlyHint": True})
def drive_export(
    file_id: str,
    mime_type: str,
    save_path: str,
    account: str | None = None,
) -> dict:
    """Export a Google Workspace file (Docs/Sheets/Slides) to a given format.
    Common mime_types: 'text/plain', 'application/pdf', 'text/csv',
    'application/vnd.openxmlformats-officedocument.wordprocessingml.document'."""
    import io
    account = _resolve_account(account)
    svc = _service(account, "drive", "v3")
    request = svc.files().export_media(fileId=file_id, mimeType=mime_type)
    fh = io.BytesIO()
    downloader = MediaIoBaseDownload(fh, request)
    done = False
    while not done:
        _, done = downloader.next_chunk()
    Path(save_path).parent.mkdir(parents=True, exist_ok=True)
    Path(save_path).write_bytes(fh.getvalue())
    return {"status": "exported", "path": save_path, "size": len(fh.getvalue())}


@mcp.tool(annotations={"destructiveHint": True})
def drive_upload(
    file_path: str,
    folder_id: str = "",
    mime_type: str = "",
    account: str | None = None,
) -> dict:
    """Upload a local file to Google Drive. Optionally specify a folder_id."""
    account = _resolve_account(account)
    svc = _service(account, "drive", "v3")
    file_meta = {"name": Path(file_path).name}
    if folder_id:
        file_meta["parents"] = [folder_id]
    media = MediaFileUpload(file_path, mimetype=mime_type or None, resumable=True)
    result = svc.files().create(body=file_meta, media_body=media, fields="id,name,webViewLink").execute()
    return {"id": result["id"], "name": result["name"], "webViewLink": result.get("webViewLink", "")}


@mcp.tool(annotations={"destructiveHint": True})
def drive_create_folder(
    name: str,
    parent_id: str = "",
    account: str | None = None,
) -> dict:
    """Create a folder on Google Drive. Optionally place inside parent_id."""
    account = _resolve_account(account)
    svc = _service(account, "drive", "v3")
    meta = {"name": name, "mimeType": "application/vnd.google-apps.folder"}
    if parent_id:
        meta["parents"] = [parent_id]
    result = svc.files().create(body=meta, fields="id,name,webViewLink").execute()
    return {"id": result["id"], "name": result["name"], "webViewLink": result.get("webViewLink", "")}


@mcp.tool(annotations={"readOnlyHint": True})
def drive_list_folder(
    folder_id: str = "root",
    max_results: int = 50,
    account: str | None = None,
) -> list[dict]:
    """List files inside a Drive folder. Use 'root' for top-level."""
    account = _resolve_account(account)
    svc = _service(account, "drive", "v3")
    q = f"'{folder_id}' in parents and trashed = false"
    resp = svc.files().list(
        q=q, pageSize=max_results,
        fields="files(id,name,mimeType,modifiedTime,size,webViewLink)",
    ).execute()
    return resp.get("files", [])


@mcp.tool(annotations={"destructiveHint": True})
def drive_copy(
    file_id: str,
    new_name: str = "",
    folder_id: str = "",
    account: str | None = None,
) -> dict:
    """Copy a file on Google Drive. Optionally rename and/or move to folder."""
    account = _resolve_account(account)
    svc = _service(account, "drive", "v3")
    body = {}
    if new_name:
        body["name"] = new_name
    if folder_id:
        body["parents"] = [folder_id]
    result = svc.files().copy(fileId=file_id, body=body, fields="id,name,webViewLink").execute()
    return {"id": result["id"], "name": result["name"], "webViewLink": result.get("webViewLink", "")}


@mcp.tool(annotations={"destructiveHint": True})
def drive_move(
    file_id: str,
    new_parent_id: str,
    account: str | None = None,
) -> dict:
    """Move a file to a different folder on Google Drive."""
    account = _resolve_account(account)
    svc = _service(account, "drive", "v3")
    existing = svc.files().get(fileId=file_id, fields="parents").execute()
    old_parents = ",".join(existing.get("parents", []))
    result = svc.files().update(
        fileId=file_id, addParents=new_parent_id, removeParents=old_parents,
        fields="id,name,parents,webViewLink",
    ).execute()
    return {"id": result["id"], "name": result["name"], "webViewLink": result.get("webViewLink", "")}


@mcp.tool(annotations={"destructiveHint": True})
def drive_rename(
    file_id: str,
    new_name: str,
    account: str | None = None,
) -> dict:
    """Rename a file or folder on Google Drive."""
    account = _resolve_account(account)
    svc = _service(account, "drive", "v3")
    result = svc.files().update(
        fileId=file_id, body={"name": new_name}, fields="id,name,webViewLink",
    ).execute()
    return {"id": result["id"], "name": result["name"], "webViewLink": result.get("webViewLink", "")}


@mcp.tool(annotations={"destructiveHint": True})
def drive_delete(
    file_id: str,
    account: str | None = None,
) -> dict:
    """Move a file to trash on Google Drive."""
    account = _resolve_account(account)
    svc = _service(account, "drive", "v3")
    svc.files().update(fileId=file_id, body={"trashed": True}).execute()
    return {"status": "trashed", "file_id": file_id}


@mcp.tool(annotations={"readOnlyHint": True})
def drive_list_permissions(
    file_id: str,
    account: str | None = None,
) -> list[dict]:
    """List sharing permissions on a Drive file or folder."""
    account = _resolve_account(account)
    svc = _service(account, "drive", "v3")
    resp = svc.permissions().list(
        fileId=file_id, fields="permissions(id,type,role,emailAddress,displayName)",
    ).execute()
    return resp.get("permissions", [])


@mcp.tool(annotations={"destructiveHint": True})
def drive_share(
    file_id: str,
    email: str,
    role: str = "reader",
    notify: bool = True,
    account: str | None = None,
) -> dict:
    """Share a Drive file with a user. role: 'reader', 'commenter', 'writer', 'organizer'."""
    account = _resolve_account(account)
    svc = _service(account, "drive", "v3")
    perm = {"type": "user", "role": role, "emailAddress": email}
    result = svc.permissions().create(
        fileId=file_id, body=perm, sendNotificationEmail=notify,
        fields="id,type,role,emailAddress",
    ).execute()
    return result


@mcp.tool(annotations={"destructiveHint": True})
def drive_remove_permission(
    file_id: str,
    permission_id: str,
    account: str | None = None,
) -> dict:
    """Remove a sharing permission from a Drive file."""
    account = _resolve_account(account)
    svc = _service(account, "drive", "v3")
    svc.permissions().delete(fileId=file_id, permissionId=permission_id).execute()
    return {"status": "removed", "permission_id": permission_id}


@mcp.tool(annotations={"readOnlyHint": True})
def drive_get_revisions(
    file_id: str,
    account: str | None = None,
) -> list[dict]:
    """List revision history of a Drive file."""
    account = _resolve_account(account)
    svc = _service(account, "drive", "v3")
    resp = svc.revisions().list(
        fileId=file_id, fields="revisions(id,modifiedTime,lastModifyingUser,size)",
    ).execute()
    return resp.get("revisions", [])


# -- Docs -------------------------------------------------------------------

@mcp.tool(annotations={"readOnlyHint": True})
def docs_read(document_id: str, account: str | None = None) -> dict:
    """Read a Google Doc. Returns title and full text content."""
    account = _resolve_account(account)
    svc = _service(account, "docs", "v1")
    doc = svc.documents().get(documentId=document_id).execute()

    # Extract text from document body
    text_parts = []
    for elem in doc.get("body", {}).get("content", []):
        para = elem.get("paragraph", {})
        for el in para.get("elements", []):
            run = el.get("textRun", {})
            if run.get("content"):
                text_parts.append(run["content"])

    return {
        "documentId": doc["documentId"],
        "title": doc.get("title", ""),
        "text": "".join(text_parts),
    }


@mcp.tool(annotations={"destructiveHint": True})
def docs_append(document_id: str, text: str, account: str | None = None) -> dict:
    """Append text to the end of a Google Doc."""
    account = _resolve_account(account)
    svc = _service(account, "docs", "v1")
    doc = svc.documents().get(documentId=document_id).execute()
    end_index = doc["body"]["content"][-1]["endIndex"] - 1

    requests = [{"insertText": {"location": {"index": end_index}, "text": text}}]
    svc.documents().batchUpdate(documentId=document_id, body={"requests": requests}).execute()
    return {"status": "appended", "documentId": document_id}


@mcp.tool(annotations={"destructiveHint": True})
def docs_replace(document_id: str, find_text: str, replace_text: str, account: str | None = None) -> dict:
    """Find and replace text in a Google Doc."""
    account = _resolve_account(account)
    svc = _service(account, "docs", "v1")
    requests = [{
        "replaceAllText": {
            "containsText": {"text": find_text, "matchCase": True},
            "replaceText": replace_text,
        }
    }]
    result = svc.documents().batchUpdate(documentId=document_id, body={"requests": requests}).execute()
    count = result.get("replies", [{}])[0].get("replaceAllText", {}).get("occurrencesChanged", 0)
    return {"status": "replaced", "occurrences": count}


@mcp.tool(annotations={"destructiveHint": True})
def docs_create(
    title: str,
    body_text: str = "",
    folder_id: str = "",
    account: str | None = None,
) -> dict:
    """Create a new Google Doc. Optionally place in a Drive folder and insert initial text."""
    account = _resolve_account(account)
    docs_svc = _service(account, "docs", "v1")
    doc = docs_svc.documents().create(body={"title": title}).execute()
    doc_id = doc["documentId"]

    if body_text:
        docs_svc.documents().batchUpdate(
            documentId=doc_id,
            body={"requests": [{"insertText": {"location": {"index": 1}, "text": body_text}}]},
        ).execute()

    if folder_id:
        drive_svc = _service(account, "drive", "v3")
        existing = drive_svc.files().get(fileId=doc_id, fields="parents").execute()
        old_parents = ",".join(existing.get("parents", []))
        drive_svc.files().update(
            fileId=doc_id, addParents=folder_id, removeParents=old_parents,
        ).execute()

    return {"documentId": doc_id, "title": title, "status": "created"}


@mcp.tool(annotations={"destructiveHint": True})
def docs_insert_text(
    document_id: str,
    text: str,
    index: int,
    account: str | None = None,
) -> dict:
    """Insert text at a specific index in a Google Doc. Index 1 = beginning of doc."""
    account = _resolve_account(account)
    svc = _service(account, "docs", "v1")
    svc.documents().batchUpdate(
        documentId=document_id,
        body={"requests": [{"insertText": {"location": {"index": index}, "text": text}}]},
    ).execute()
    return {"status": "inserted", "index": index, "length": len(text)}


@mcp.tool(annotations={"destructiveHint": True})
def docs_delete_range(
    document_id: str,
    start_index: int,
    end_index: int,
    account: str | None = None,
) -> dict:
    """Delete text in a Google Doc between start_index and end_index."""
    account = _resolve_account(account)
    svc = _service(account, "docs", "v1")
    svc.documents().batchUpdate(
        documentId=document_id,
        body={"requests": [{"deleteContentRange": {"range": {
            "startIndex": start_index, "endIndex": end_index, "segmentId": "",
        }}}]},
    ).execute()
    return {"status": "deleted", "start": start_index, "end": end_index}


@mcp.tool(annotations={"destructiveHint": True})
def docs_format_text(
    document_id: str,
    start_index: int,
    end_index: int,
    bold: bool | None = None,
    italic: bool | None = None,
    underline: bool | None = None,
    font_size: float | None = None,
    font_family: str = "",
    fg_color_hex: str = "",
    account: str | None = None,
) -> dict:
    """Apply text formatting to a range in a Google Doc. Only provided fields are changed."""
    account = _resolve_account(account)
    svc = _service(account, "docs", "v1")

    style: dict = {}
    fields = []

    if bold is not None:
        style["bold"] = bold
        fields.append("bold")
    if italic is not None:
        style["italic"] = italic
        fields.append("italic")
    if underline is not None:
        style["underline"] = underline
        fields.append("underline")
    if font_size is not None:
        style["fontSize"] = {"magnitude": font_size, "unit": "PT"}
        fields.append("fontSize")
    if font_family:
        style["weightedFontFamily"] = {"fontFamily": font_family}
        fields.append("weightedFontFamily")
    if fg_color_hex:
        r, g, b = int(fg_color_hex[1:3], 16)/255, int(fg_color_hex[3:5], 16)/255, int(fg_color_hex[5:7], 16)/255
        style["foregroundColor"] = {"color": {"rgbColor": {"red": r, "green": g, "blue": b}}}
        fields.append("foregroundColor")

    svc.documents().batchUpdate(
        documentId=document_id,
        body={"requests": [{
            "updateTextStyle": {
                "range": {"startIndex": start_index, "endIndex": end_index},
                "textStyle": style,
                "fields": ",".join(fields),
            }
        }]},
    ).execute()
    return {"status": "formatted", "fields": fields}


@mcp.tool(annotations={"destructiveHint": True})
def docs_format_paragraph(
    document_id: str,
    start_index: int,
    end_index: int,
    alignment: str = "",
    named_style: str = "",
    account: str | None = None,
) -> dict:
    """Apply paragraph style. alignment: 'START','CENTER','END','JUSTIFIED'.
    named_style: 'HEADING_1'..'HEADING_6','TITLE','SUBTITLE','NORMAL_TEXT'."""
    account = _resolve_account(account)
    svc = _service(account, "docs", "v1")

    requests = []
    if named_style:
        requests.append({
            "updateParagraphStyle": {
                "range": {"startIndex": start_index, "endIndex": end_index},
                "paragraphStyle": {"namedStyleType": named_style},
                "fields": "namedStyleType",
            }
        })
    if alignment:
        requests.append({
            "updateParagraphStyle": {
                "range": {"startIndex": start_index, "endIndex": end_index},
                "paragraphStyle": {"alignment": alignment},
                "fields": "alignment",
            }
        })

    svc.documents().batchUpdate(documentId=document_id, body={"requests": requests}).execute()
    return {"status": "formatted", "alignment": alignment, "named_style": named_style}


@mcp.tool(annotations={"destructiveHint": True})
def docs_insert_table(
    document_id: str,
    rows: int,
    columns: int,
    index: int,
    account: str | None = None,
) -> dict:
    """Insert a table at a specific index in a Google Doc."""
    account = _resolve_account(account)
    svc = _service(account, "docs", "v1")
    svc.documents().batchUpdate(
        documentId=document_id,
        body={"requests": [{"insertTable": {"rows": rows, "columns": columns, "location": {"index": index}}}]},
    ).execute()
    return {"status": "table_inserted", "rows": rows, "columns": columns}


@mcp.tool(annotations={"destructiveHint": True})
def docs_insert_image(
    document_id: str,
    image_url: str,
    index: int,
    width_pt: float = 300,
    height_pt: float = 200,
    account: str | None = None,
) -> dict:
    """Insert an image from a URL into a Google Doc at a specific index."""
    account = _resolve_account(account)
    svc = _service(account, "docs", "v1")
    svc.documents().batchUpdate(
        documentId=document_id,
        body={"requests": [{
            "insertInlineImage": {
                "uri": image_url,
                "location": {"index": index},
                "objectSize": {
                    "width": {"magnitude": width_pt, "unit": "PT"},
                    "height": {"magnitude": height_pt, "unit": "PT"},
                },
            }
        }]},
    ).execute()
    return {"status": "image_inserted", "index": index}


@mcp.tool(annotations={"readOnlyHint": True})
def docs_list_comments(
    file_id: str,
    account: str | None = None,
) -> list[dict]:
    """List comments on a Google Doc (uses Drive API)."""
    account = _resolve_account(account)
    svc = _service(account, "drive", "v3")
    resp = svc.comments().list(fileId=file_id, fields="comments(id,content,author,createdTime,resolved,replies)").execute()
    return [{
        "id": c["id"],
        "content": c.get("content", ""),
        "author": c.get("author", {}).get("displayName", ""),
        "createdTime": c.get("createdTime", ""),
        "resolved": c.get("resolved", False),
        "replies": [{"content": r.get("content", ""), "author": r.get("author", {}).get("displayName", "")} for r in c.get("replies", [])],
    } for c in resp.get("comments", [])]


@mcp.tool(annotations={"destructiveHint": True})
def docs_add_comment(
    file_id: str,
    content: str,
    account: str | None = None,
) -> dict:
    """Add a comment to a Google Doc (uses Drive API)."""
    account = _resolve_account(account)
    svc = _service(account, "drive", "v3")
    result = svc.comments().create(fileId=file_id, body={"content": content}, fields="id,content,createdTime").execute()
    return {"id": result["id"], "content": result["content"], "createdTime": result.get("createdTime", "")}


@mcp.tool(annotations={"destructiveHint": True})
def docs_delete_comment(
    file_id: str,
    comment_id: str,
    account: str | None = None,
) -> dict:
    """Delete a comment from a Google Doc (uses Drive API)."""
    account = _resolve_account(account)
    svc = _service(account, "drive", "v3")
    svc.comments().delete(fileId=file_id, commentId=comment_id).execute()
    return {"status": "deleted", "comment_id": comment_id}


# -- Sheets ------------------------------------------------------------------

@mcp.tool(annotations={"readOnlyHint": True})
def sheets_read(
    spreadsheet_id: str,
    range: str = "Sheet1",
    account: str | None = None,
) -> dict:
    """Read data from a Google Sheet. Range in A1 notation (e.g. 'Sheet1!A1:D10')."""
    account = _resolve_account(account)
    svc = _service(account, "sheets", "v4")
    result = svc.spreadsheets().values().get(spreadsheetId=spreadsheet_id, range=range).execute()
    return {
        "spreadsheetId": spreadsheet_id,
        "range": result.get("range", ""),
        "values": result.get("values", []),
    }


@mcp.tool(annotations={"readOnlyHint": True})
def sheets_metadata(spreadsheet_id: str, account: str | None = None) -> dict:
    """Get spreadsheet metadata: title, sheets list, etc."""
    account = _resolve_account(account)
    svc = _service(account, "sheets", "v4")
    result = svc.spreadsheets().get(spreadsheetId=spreadsheet_id).execute()
    return {
        "spreadsheetId": result["spreadsheetId"],
        "title": result.get("properties", {}).get("title", ""),
        "sheets": [
            {"sheetId": s["properties"]["sheetId"], "title": s["properties"]["title"],
             "rowCount": s["properties"].get("gridProperties", {}).get("rowCount", 0),
             "columnCount": s["properties"].get("gridProperties", {}).get("columnCount", 0)}
            for s in result.get("sheets", [])
        ],
    }


@mcp.tool(annotations={"destructiveHint": True})
def sheets_update(
    spreadsheet_id: str,
    range: str,
    values: list[list],
    account: str | None = None,
) -> dict:
    """Update cells in a Google Sheet. Range in A1 notation, values as 2D array."""
    account = _resolve_account(account)
    svc = _service(account, "sheets", "v4")
    result = svc.spreadsheets().values().update(
        spreadsheetId=spreadsheet_id,
        range=range,
        valueInputOption="USER_ENTERED",
        body={"values": values},
    ).execute()
    return {
        "updatedRange": result.get("updatedRange", ""),
        "updatedRows": result.get("updatedRows", 0),
        "updatedColumns": result.get("updatedColumns", 0),
        "updatedCells": result.get("updatedCells", 0),
    }


@mcp.tool(annotations={"destructiveHint": True})
def sheets_append(
    spreadsheet_id: str,
    range: str,
    values: list[list],
    account: str | None = None,
) -> dict:
    """Append rows to a Google Sheet after the last row with data."""
    account = _resolve_account(account)
    svc = _service(account, "sheets", "v4")
    result = svc.spreadsheets().values().append(
        spreadsheetId=spreadsheet_id,
        range=range,
        valueInputOption="USER_ENTERED",
        insertDataOption="INSERT_ROWS",
        body={"values": values},
    ).execute()
    return {
        "updatedRange": result.get("updates", {}).get("updatedRange", ""),
        "updatedRows": result.get("updates", {}).get("updatedRows", 0),
    }


@mcp.tool(annotations={"destructiveHint": True})
def sheets_create(
    title: str,
    sheet_names: list[str] | None = None,
    folder_id: str = "",
    account: str | None = None,
) -> dict:
    """Create a new Google Spreadsheet. Optionally specify sheet tab names and Drive folder."""
    account = _resolve_account(account)
    svc = _service(account, "sheets", "v4")

    body: dict = {"properties": {"title": title}}
    if sheet_names:
        body["sheets"] = [{"properties": {"title": n}} for n in sheet_names]

    result = svc.spreadsheets().create(body=body).execute()
    ss_id = result["spreadsheetId"]

    if folder_id:
        drive_svc = _service(account, "drive", "v3")
        existing = drive_svc.files().get(fileId=ss_id, fields="parents").execute()
        old_parents = ",".join(existing.get("parents", []))
        drive_svc.files().update(fileId=ss_id, addParents=folder_id, removeParents=old_parents).execute()

    return {
        "spreadsheetId": ss_id,
        "title": title,
        "url": result.get("spreadsheetUrl", ""),
        "sheets": [s["properties"]["title"] for s in result.get("sheets", [])],
    }


@mcp.tool(annotations={"destructiveHint": True})
def sheets_add_sheet(
    spreadsheet_id: str,
    title: str,
    account: str | None = None,
) -> dict:
    """Add a new sheet tab to an existing spreadsheet."""
    account = _resolve_account(account)
    svc = _service(account, "sheets", "v4")
    result = svc.spreadsheets().batchUpdate(
        spreadsheetId=spreadsheet_id,
        body={"requests": [{"addSheet": {"properties": {"title": title}}}]},
    ).execute()
    props = result["replies"][0]["addSheet"]["properties"]
    return {"sheetId": props["sheetId"], "title": props["title"]}


@mcp.tool(annotations={"destructiveHint": True})
def sheets_delete_sheet(
    spreadsheet_id: str,
    sheet_id: int,
    account: str | None = None,
) -> dict:
    """Delete a sheet tab by its sheetId (numeric). Use sheets_metadata to find IDs."""
    account = _resolve_account(account)
    svc = _service(account, "sheets", "v4")
    svc.spreadsheets().batchUpdate(
        spreadsheetId=spreadsheet_id,
        body={"requests": [{"deleteSheet": {"sheetId": sheet_id}}]},
    ).execute()
    return {"status": "deleted", "sheetId": sheet_id}


@mcp.tool(annotations={"destructiveHint": True})
def sheets_format_cells(
    spreadsheet_id: str,
    sheet_id: int,
    start_row: int,
    end_row: int,
    start_col: int,
    end_col: int,
    bold: bool | None = None,
    italic: bool | None = None,
    font_size: int | None = None,
    font_family: str = "",
    fg_color_hex: str = "",
    bg_color_hex: str = "",
    h_alignment: str = "",
    number_format: str = "",
    number_type: str = "NUMBER",
    account: str | None = None,
) -> dict:
    """Format cells in a sheet. Rows/cols are 0-indexed. h_alignment: 'LEFT','CENTER','RIGHT'.
    number_format: pattern like '#,##0.00', number_type: 'NUMBER','CURRENCY','PERCENT','DATE','TEXT'."""
    account = _resolve_account(account)
    svc = _service(account, "sheets", "v4")

    cell_format: dict = {}
    fields = []

    tf: dict = {}
    if bold is not None:
        tf["bold"] = bold
    if italic is not None:
        tf["italic"] = italic
    if font_size is not None:
        tf["fontSize"] = font_size
    if font_family:
        tf["fontFamily"] = font_family
    if fg_color_hex:
        r, g, b = int(fg_color_hex[1:3], 16)/255, int(fg_color_hex[3:5], 16)/255, int(fg_color_hex[5:7], 16)/255
        tf["foregroundColorStyle"] = {"rgbColor": {"red": r, "green": g, "blue": b}}
    if tf:
        cell_format["textFormat"] = tf
        fields.append("userEnteredFormat.textFormat")

    if bg_color_hex:
        r, g, b = int(bg_color_hex[1:3], 16)/255, int(bg_color_hex[3:5], 16)/255, int(bg_color_hex[5:7], 16)/255
        cell_format["backgroundColor"] = {"red": r, "green": g, "blue": b}
        fields.append("userEnteredFormat.backgroundColor")

    if h_alignment:
        cell_format["horizontalAlignment"] = h_alignment
        fields.append("userEnteredFormat.horizontalAlignment")

    if number_format:
        cell_format["numberFormat"] = {"type": number_type, "pattern": number_format}
        fields.append("userEnteredFormat.numberFormat")

    request = {
        "repeatCell": {
            "range": {
                "sheetId": sheet_id,
                "startRowIndex": start_row, "endRowIndex": end_row,
                "startColumnIndex": start_col, "endColumnIndex": end_col,
            },
            "cell": {"userEnteredFormat": cell_format},
            "fields": ",".join(fields),
        }
    }

    svc.spreadsheets().batchUpdate(spreadsheetId=spreadsheet_id, body={"requests": [request]}).execute()
    return {"status": "formatted", "fields": fields}


@mcp.tool(annotations={"destructiveHint": True})
def sheets_set_borders(
    spreadsheet_id: str,
    sheet_id: int,
    start_row: int,
    end_row: int,
    start_col: int,
    end_col: int,
    style: str = "SOLID",
    color_hex: str = "#000000",
    account: str | None = None,
) -> dict:
    """Set borders on a range of cells. style: 'SOLID','DASHED','DOTTED','DOUBLE','SOLID_MEDIUM','SOLID_THICK'."""
    account = _resolve_account(account)
    svc = _service(account, "sheets", "v4")

    r, g, b = int(color_hex[1:3], 16)/255, int(color_hex[3:5], 16)/255, int(color_hex[5:7], 16)/255
    border = {"style": style, "colorStyle": {"rgbColor": {"red": r, "green": g, "blue": b}}}

    request = {
        "updateBorders": {
            "range": {
                "sheetId": sheet_id,
                "startRowIndex": start_row, "endRowIndex": end_row,
                "startColumnIndex": start_col, "endColumnIndex": end_col,
            },
            "top": border, "bottom": border, "left": border, "right": border,
            "innerHorizontal": border, "innerVertical": border,
        }
    }

    svc.spreadsheets().batchUpdate(spreadsheetId=spreadsheet_id, body={"requests": [request]}).execute()
    return {"status": "borders_set"}


@mcp.tool(annotations={"destructiveHint": True})
def sheets_merge_cells(
    spreadsheet_id: str,
    sheet_id: int,
    start_row: int,
    end_row: int,
    start_col: int,
    end_col: int,
    merge_type: str = "MERGE_ALL",
    account: str | None = None,
) -> dict:
    """Merge cells. merge_type: 'MERGE_ALL','MERGE_COLUMNS','MERGE_ROWS'."""
    account = _resolve_account(account)
    svc = _service(account, "sheets", "v4")
    request = {
        "mergeCells": {
            "range": {
                "sheetId": sheet_id,
                "startRowIndex": start_row, "endRowIndex": end_row,
                "startColumnIndex": start_col, "endColumnIndex": end_col,
            },
            "mergeType": merge_type,
        }
    }
    svc.spreadsheets().batchUpdate(spreadsheetId=spreadsheet_id, body={"requests": [request]}).execute()
    return {"status": "merged"}


@mcp.tool(annotations={"destructiveHint": True})
def sheets_add_data_validation(
    spreadsheet_id: str,
    sheet_id: int,
    start_row: int,
    end_row: int,
    start_col: int,
    end_col: int,
    values: list[str],
    strict: bool = True,
    account: str | None = None,
) -> dict:
    """Add dropdown data validation to a range. values = list of allowed values."""
    account = _resolve_account(account)
    svc = _service(account, "sheets", "v4")
    request = {
        "setDataValidation": {
            "range": {
                "sheetId": sheet_id,
                "startRowIndex": start_row, "endRowIndex": end_row,
                "startColumnIndex": start_col, "endColumnIndex": end_col,
            },
            "rule": {
                "condition": {
                    "type": "ONE_OF_LIST",
                    "values": [{"userEnteredValue": v} for v in values],
                },
                "showCustomUi": True,
                "strict": strict,
            },
        }
    }
    svc.spreadsheets().batchUpdate(spreadsheetId=spreadsheet_id, body={"requests": [request]}).execute()
    return {"status": "validation_added", "values": values}


@mcp.tool(annotations={"destructiveHint": True})
def sheets_protect_range(
    spreadsheet_id: str,
    sheet_id: int,
    start_row: int,
    end_row: int,
    start_col: int,
    end_col: int,
    description: str = "Protected range",
    warning_only: bool = False,
    account: str | None = None,
) -> dict:
    """Protect a range of cells. warning_only=True shows warning but allows edits."""
    account = _resolve_account(account)
    svc = _service(account, "sheets", "v4")
    request = {
        "addProtectedRange": {
            "protectedRange": {
                "range": {
                    "sheetId": sheet_id,
                    "startRowIndex": start_row, "endRowIndex": end_row,
                    "startColumnIndex": start_col, "endColumnIndex": end_col,
                },
                "description": description,
                "warningOnly": warning_only,
            }
        }
    }
    result = svc.spreadsheets().batchUpdate(spreadsheetId=spreadsheet_id, body={"requests": [request]}).execute()
    pr_id = result["replies"][0]["addProtectedRange"]["protectedRange"]["protectedRangeId"]
    return {"status": "protected", "protectedRangeId": pr_id}


@mcp.tool(annotations={"destructiveHint": True})
def sheets_conditional_format(
    spreadsheet_id: str,
    sheet_id: int,
    start_row: int,
    end_row: int,
    start_col: int,
    end_col: int,
    rule_type: str = "NUMBER_GREATER",
    values: list[str] | None = None,
    bg_color_hex: str = "#FF0000",
    account: str | None = None,
) -> dict:
    """Add conditional formatting. rule_type examples: 'NUMBER_GREATER','NUMBER_LESS',
    'TEXT_CONTAINS','TEXT_EQ','BLANK','NOT_BLANK','CUSTOM_FORMULA'.
    values: condition values (e.g. ['100'] for NUMBER_GREATER, ['=A1>B1'] for CUSTOM_FORMULA)."""
    account = _resolve_account(account)
    svc = _service(account, "sheets", "v4")

    r, g, b = int(bg_color_hex[1:3], 16)/255, int(bg_color_hex[3:5], 16)/255, int(bg_color_hex[5:7], 16)/255

    condition = {"type": rule_type}
    if values:
        condition["values"] = [{"userEnteredValue": v} for v in values]

    request = {
        "addConditionalFormatRule": {
            "rule": {
                "ranges": [{
                    "sheetId": sheet_id,
                    "startRowIndex": start_row, "endRowIndex": end_row,
                    "startColumnIndex": start_col, "endColumnIndex": end_col,
                }],
                "booleanRule": {
                    "condition": condition,
                    "format": {"backgroundColor": {"red": r, "green": g, "blue": b}},
                },
            },
            "index": 0,
        }
    }

    svc.spreadsheets().batchUpdate(spreadsheetId=spreadsheet_id, body={"requests": [request]}).execute()
    return {"status": "conditional_format_added"}


# ---------------------------------------------------------------------------
# CLI: auth + serve
# ---------------------------------------------------------------------------

def do_auth(account: str, email: str):
    """Run interactive OAuth flow for an account."""
    import socket
    _ensure_google_imports()
    flow = InstalledAppFlow.from_client_secrets_file(str(CLIENT_SECRET), SCOPES)

    # Pick a free port dynamically to avoid conflicts
    with socket.socket() as s:
        s.bind(("localhost", 0))
        port = s.getsockname()[1]

    creds = flow.run_local_server(
        port=port, prompt="consent", login_hint=email,
        open_browser=False,  # prints URL to stdout instead of launching browser
    )

    path = _token_path(account)
    path.write_text(creds.to_json())
    print(f"OK: Authenticated '{account}' ({email}) -> {path}")


def main():
    parser = argparse.ArgumentParser(description="Google Workspace MCP Server")
    sub = parser.add_subparsers(dest="command")

    auth_p = sub.add_parser("auth", help="Authenticate a Google account")
    auth_p.add_argument("--account", required=True, help="Account alias (e.g. 'work', 'personal')")
    auth_p.add_argument("--email", required=True, help="Google email address")

    sub.add_parser("serve", help="Run MCP server (stdio)")

    args = parser.parse_args()

    if args.command == "auth":
        do_auth(args.account, args.email)
    elif args.command == "serve":
        mcp.run(transport="stdio")
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
