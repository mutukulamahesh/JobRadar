# Connecting your mailbox (Email Discovery Agent)

The Email Discovery Agent reads job alerts (LinkedIn, Dice, Indeed, ZipRecruiter …), Google Groups digests
and recruiter requirement emails from your own mailbox. It turns them into jobs on the Contract / C2C and
Full-Time pages.

What it can and cannot do:

| | |
|---|---|
| Permission requested | **Gmail:** `gmail.readonly` only. **Outlook:** `Mail.Read` (+ `offline_access`) only. |
| Can | Read messages in the Gmail labels / Outlook folders **you select** (nothing is read until you do), every 20 minutes (configurable 15–30). |
| Cannot | Send, reply, forward, label, move, mark read, or delete anything. There is no code for it and the permission does not allow it. |
| Stores | Jobs from relevant emails, each with a reference to the original message (`gmail:<id>` / `outlook:<id>`), plus the IDs of processed messages. Subjects and bodies of non-job emails are not stored. |
| Tokens | `data/secrets/<provider>_token.json` on this computer. `data/` is git-ignored. Client IDs go in `.env`, which is also git-ignored. |

Until you finish this setup, the agent is not scheduled, and Settings / `email-status` shows
**awaiting OAuth client credentials**. The manual fallback keeps working: drop `.eml` / `.txt` files into
`data/inbox/email/`, or run `python -m radar.cli import-text <file>`.

> **Work mailbox?** Check your employer's policy before connecting a work account. Many organizations
> block third-party mail apps or require admin consent. A personal mailbox that receives your job alerts
> is the simplest option.

---

## Gmail (about 10 minutes)

1. Open <https://console.cloud.google.com/> and create a project, e.g. *Opportunity Radar (personal)*.
2. **APIs & Services → Library →** search **Gmail API** **→ Enable**.
3. **Google Auth Platform → Branding / Audience** (older consoles call this the *OAuth consent screen*):
   - App name: anything, e.g. *Opportunity Radar*. Support and developer email: your address.
   - Audience / user type:
     - **Google Workspace account:** choose **Internal**. No further steps.
     - **Personal @gmail.com:** choose **External**, then add your own address under **Test users**.
4. **Data access → Add or remove scopes →** add **only** `https://www.googleapis.com/auth/gmail.readonly`.
5. **Clients → Create client → Application type: Desktop app →** create. Copy the **Client ID** and
   **Client secret** into `.env`:
   ```
   GMAIL_CLIENT_ID=1234567890-abc.apps.googleusercontent.com
   GMAIL_CLIENT_SECRET=GOCSPX-...
   ```
6. Authorize (opens your browser; sign in and approve **read-only** access):
   ```powershell
   .venv\Scripts\python -m radar.cli email-auth gmail
   .venv\Scripts\python -m radar.cli email-status      # gmail  ready
   ```
   Google shows *"Google hasn't verified this app"* because this is your own private app.
   Choose **Advanced → Go to Opportunity Radar**.

**Token lifetime (External, personal Gmail).**
- While the app's publishing status is **Testing**, Google expires the refresh token after 7 days. The agent
  then reports `reauthorization_required` and you re-run step 6.
- To avoid weekly re-authorization, set **Audience → Publish app → In production**. This is a private app
  used only by you; you will keep seeing the unverified-app notice at sign-in.

**Choosing which mail is read (required).**
- Nothing is read until you select labels. The status shows `awaiting_selection` until then.
- Create a Gmail label (e.g. *Jobs*) with filters that apply it to alerts and recruiter mail
  ([GMAIL_QUICKSTART.md](GMAIL_QUICKSTART.md), step 1). Then select it:
  ```powershell
  .venv\Scripts\python -m radar.cli email-labels gmail              # list labels
  .venv\Scripts\python -m radar.cli email-labels gmail --set "Jobs"
  .venv\Scripts\python -m radar.cli email-preview gmail             # dry run, saves nothing
  ```
  Or use **Settings → Credentials → Mailbox selection**.
- Opt-in alternative: `search_all_mail: true` searches the whole mailbox with `query`. When `query` is
  empty, a built-in query matches alert senders and requirement keywords. Use it only if labels do not
  work for you.

### Optional: sending approved drafts (Phase 4)

Skip this until you want the Application Center to send for you. Reading stays read-only either way.

1. **Data access → Add or remove scopes →** also add `https://www.googleapis.com/auth/gmail.send`,
   `openid` and `.../auth/userinfo.email`. Nothing broader (no `gmail.modify`, no `mail.google.com`).
2. Authorize with the **same** account the radar reads:
   ```powershell
   .venv\Scripts\python -m radar.cli email-send-auth
   .venv\Scripts\python -m radar.cli send-status
   ```
   This stores a separate token (`data/secrets/gmail_send_token.json`, git-ignored).
3. Start with a dry run on an approved draft (Application Center → **Dry run**, or
   `python -m radar.cli send-dry-run <application id>`). Turn on live sending in **Settings → Sending**
   only when you are ready; each email still needs your confirmation.
4. To stop: **🛑 Emergency stop**, or `python -m radar.cli send-stop`. To remove the permission:
   `email-send-forget`, and revoke it at <https://myaccount.google.com/permissions>.

## Outlook / Microsoft 365 (about 10 minutes)

1. Open <https://entra.microsoft.com/> (or *portal.azure.com → Microsoft Entra ID*) **→ App registrations →
   New registration**.
   - Name: *Opportunity Radar*.
   - Supported account types:
     - outlook.com / hotmail.com: **Personal Microsoft accounts only**.
     - Work or school account: **Accounts in this organizational directory only** (or multitenant).
   - Redirect URI: leave empty (sign-in uses a device code).
2. **Authentication → Advanced settings → Allow public client flows: Yes →** Save.
3. **API permissions → Add a permission → Microsoft Graph → Delegated permissions →** add **Mail.Read**.
   Do **not** add Mail.ReadWrite or Mail.Send. Work accounts may need an administrator to grant consent.
4. Copy **Application (client) ID** into `.env`:
   ```
   OUTLOOK_CLIENT_ID=00000000-0000-0000-0000-000000000000
   OUTLOOK_TENANT=consumers    # personal accounts; 'organizations' or your tenant ID for work accounts; 'common' for both
   ```
5. Authorize. The command prints a code. Open <https://microsoft.com/devicelogin>, enter the code and approve:
   ```powershell
   .venv\Scripts\python -m radar.cli email-auth outlook
   .venv\Scripts\python -m radar.cli email-status
   ```
6. Folders (required, nothing is read until set): well-known names (`inbox`, `junkemail`) or your own folder
   names (e.g. `Jobs`). Run `python -m radar.cli email-labels outlook --set "Jobs"`, then `email-preview outlook`.

## Day to day

- **Schedule.** The worker syncs each authorized mailbox every `interval_minutes` (default 20).
- **Safe initial mode.** The first sync looks back only `initial_lookback_days` (default 7). Later syncs
  continue from the last complete sync point, minus one day of overlap, and never look back further than
  `lookback_days` (14).
- **Backlog, not skipping.** At most `max_messages_per_run` (200) messages are read per run, newest first.
  The rest are **pending**, and the next runs read them without waiting for the interval. The sync point
  moves forward only when nothing is pending. Progress is saved every 25 messages, so an interrupted run
  resumes without re-reading or losing mail. Every selected label or folder is listed, so a busy folder
  cannot hide a quiet one.
- **Dates** come from the provider: Gmail `internalDate`, Outlook `receivedDateTime`. The sender's
  `Date:` header is not used.
- **Links in emails are untrusted.** Only links that look like job applications (ATS or job-board posting
  URLs) are ever checked. Unsubscribe, tracking, login and calendar links are never opened. Links to local,
  private or unusual destinations are refused, including after redirects.
- **Source coverage page.** Shows per mailbox:
  - the last successful sync;
  - messages listed and read;
  - jobs found and relevant open jobs;
  - C2C-confirmed jobs;
  - pending messages and errors.
- **Agent Operations page.** Shows each run: messages read, job emails, postings created, and non-job
  emails skipped by reason.
- **Each job** links back to its original message ("Open email") through its message reference.
- **Revoking access:**
  - Delete the local token: `python -m radar.cli email-forget gmail` (or `outlook`).
  - Remove the app's access in your account as well:
    - Google: <https://myaccount.google.com/permissions>
    - Microsoft: <https://account.live.com/consent/Manage>, or *My Apps* for work accounts.

## Troubleshooting

| Status | Meaning / fix |
|---|---|
| `awaiting_credentials` | `GMAIL_CLIENT_ID` / `OUTLOOK_CLIENT_ID` missing from `.env`. |
| `awaiting_authorization` | Client configured; run `email-auth <provider>`. |
| `awaiting_selection` | Authorized; choose labels/folders with `email-labels <provider> --set "Jobs"`. |
| `reauthorization_required` | Refresh token expired or revoked (Gmail "Testing" apps: every 7 days). Run `email-auth` again. |
| `access denied (HTTP 403)` | Gmail API not enabled in the project, or Mail.Read not consented (work accounts: ask your admin). |
