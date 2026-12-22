"""Simulated Gmail and Microsoft Graph mailboxes for tests (respx side effects; no network).

They implement what the connectors rely on: Gmail labels, messages.list (labelIds, `after:` on internalDate,
newest first, maxResults + pageToken), messages.get; Graph mailFolders lookup, folder message listing
(receivedDateTime ge filter, orderby desc, $top + @odata.nextLink), messages/{id}. Every request is recorded.
"""

from __future__ import annotations

import base64
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, unquote_plus as unquote, urlsplit

import httpx

from radar.tools import mail

# Default receive time: yesterday, so default messages always fall inside the connectors' first-sync window
# (a fixed date made these tests fail once it was more than initial_lookback_days in the past).
RECENT = (datetime.now(timezone.utc) - timedelta(days=1)).replace(hour=10, minute=0, second=0, microsecond=0)


def _b64(s: str) -> str:
    return base64.urlsafe_b64encode(s.encode()).decode().rstrip("=")


class FakeGmail:
    def __init__(self, labels: dict[str, str] | None = None):
        self.labels = labels or {"Jobs": "Label_1", "INBOX": "INBOX"}
        self.msgs: dict[str, dict] = {}
        self.gets: list[str] = []
        self.fail_on_get: int | None = None  # raise on the n-th message read (simulated crash)

    def add(self, n: int, subject: str, sender: str, text: str = "", html: str = "", received: datetime | None = None,
            labels=("Label_1",), date_header: str = "Mon, 01 Jan 2035 00:00:00 +0000") -> str:
        """date_header deliberately wrong by default: the connector must use internalDate."""
        received = received or RECENT + timedelta(minutes=n)
        ms = int(received.replace(tzinfo=received.tzinfo or timezone.utc).timestamp() * 1000)
        mid = f"{ms:011x}{n:05x}"  # Gmail-like: grows with time
        parts = ([{"mimeType": "text/plain", "body": {"data": _b64(text)}}] if text else []) + \
                ([{"mimeType": "text/html", "body": {"data": _b64(html)}}] if html else [])
        self.msgs[mid] = {"labels": set(labels), "ms": ms, "raw": {
            "id": mid, "internalDate": str(ms),
            "payload": {"mimeType": "multipart/alternative", "parts": parts,
                        "headers": [{"name": "Subject", "value": subject}, {"name": "From", "value": sender},
                                    {"name": "Date", "value": date_header}]}}}
        return mid

    def _list(self, request):
        q = parse_qs(urlsplit(str(request.url)).query)
        label = q.get("labelIds", [None])[0]
        after = re.search(r"after:(\d+)", q.get("q", [""])[0])
        after = int(after.group(1)) * 1000 if after else 0
        size, start = int(q.get("maxResults", ["100"])[0]), int(q.get("pageToken", ["0"])[0])
        ids = sorted((m for m, v in self.msgs.items() if v["ms"] >= after and (label is None or label in v["labels"])),
                     key=lambda m: self.msgs[m]["ms"], reverse=True)
        page = ids[start:start + size]
        body = {"messages": [{"id": m, "threadId": m} for m in page]} if page else {}
        if start + size < len(ids):
            body["nextPageToken"] = str(start + size)
        return httpx.Response(200, json=body)

    def _get(self, request):
        assert request.headers["Authorization"].startswith("Bearer ")
        mid = re.search(r"/messages/([^?]+)", str(request.url)).group(1)
        self.gets.append(mid)
        if self.fail_on_get is not None and len(self.gets) == self.fail_on_get:
            raise RuntimeError("simulated crash while reading a message")
        return httpx.Response(200, json=self.msgs[mid]["raw"])

    def mount(self, router) -> None:
        router.post(mail.GOOGLE_TOKEN).mock(return_value=httpx.Response(200, json={"access_token": "ACCESS-TOKEN-VALUE", "expires_in": 3600}))
        router.get(url__regex=r"https://gmail\.googleapis\.com/gmail/v1/users/me/labels$").mock(
            return_value=httpx.Response(200, json={"labels": [{"id": i, "name": n} for n, i in self.labels.items()]}))
        router.get(url__regex=r"https://gmail\.googleapis\.com/gmail/v1/users/me/messages\?.*").mock(side_effect=self._list)
        router.get(url__regex=r"https://gmail\.googleapis\.com/gmail/v1/users/me/messages/[^?]+\?format=full").mock(side_effect=self._get)


class FakeGraph:
    def __init__(self, folders: dict[str, str] | None = None):
        self.folders = folders or {"Recruiters": "FOLDER-R"}  # display name -> id (well-known names map to themselves)
        self.msgs: dict[str, dict] = {}
        self.gets: list[str] = []

    def add(self, mid: str, subject: str, sender: str, body: str, folder: str = "inbox", html: bool = False,
            received: datetime | None = None) -> None:
        received = received or RECENT.replace(tzinfo=None)
        self.msgs[mid] = {"folder": folder, "raw": {
            "id": mid, "internetMessageId": f"<{mid}@mail.example.com>", "subject": subject,
            "from": {"emailAddress": {"name": sender.split("@")[0], "address": sender}},
            "receivedDateTime": received.strftime("%Y-%m-%dT%H:%M:%SZ"), "webLink": f"https://outlook.office.com/mail/{mid}",
            "body": {"contentType": "html" if html else "text", "content": body}}}

    def _folders(self, request):
        q = unquote(str(request.url))
        m = re.search(r"displayName eq '([^']+)'", q)
        if m:
            fid = self.folders.get(m.group(1))
            return httpx.Response(200, json={"value": [{"id": fid, "displayName": m.group(1)}] if fid else []})
        return httpx.Response(200, json={"value": [{"id": i, "displayName": n} for n, i in self.folders.items()]})

    def _list(self, request):
        url = unquote(str(request.url))
        fid = re.search(r"/mailFolders/([^/]+)/messages", url).group(1)
        ge = re.search(r"receivedDateTime ge (\S+?)(?:&|$)", url).group(1)
        top = int(re.search(r"\$top=(\d+)", url).group(1))
        skip = int((re.search(r"\$skiptoken=(\d+)", url) or [None, "0"])[1])
        name = next((n for n, i in self.folders.items() if i == fid), fid)
        rows = sorted((v["raw"] for v in self.msgs.values() if v["folder"] in (fid, name) and v["raw"]["receivedDateTime"] >= ge),
                      key=lambda r: r["receivedDateTime"], reverse=True)
        page = rows[skip:skip + top]
        body = {"value": [{"id": r["id"], "receivedDateTime": r["receivedDateTime"]} for r in page]}
        if skip + top < len(rows):
            base = str(request.url).split("&$skiptoken")[0].split("&%24skiptoken")[0]
            body["@odata.nextLink"] = f"{base}&$skiptoken={skip + top}"
        return httpx.Response(200, json=body)

    def _get(self, request):
        mid = unquote(re.search(r"/me/messages/([^?]+)", str(request.url)).group(1))
        self.gets.append(mid)
        return httpx.Response(200, json=self.msgs[mid]["raw"])

    def mount(self, router) -> None:
        router.get(url__regex=r"https://graph\.microsoft\.com/v1\.0/me/mailFolders\?.*").mock(side_effect=self._folders)
        router.get(url__regex=r"https://graph\.microsoft\.com/v1\.0/me/mailFolders/[^/]+/messages\?.*").mock(side_effect=self._list)
        router.get(url__regex=r"https://graph\.microsoft\.com/v1\.0/me/messages/.*").mock(side_effect=self._get)
