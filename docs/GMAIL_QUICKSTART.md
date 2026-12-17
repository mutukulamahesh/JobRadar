# Gmail quick start (about 15 minutes)

Connect a Gmail account so that job alerts and recruiter emails become jobs on the radar. Access is
**read-only** (`gmail.readonly`). The radar cannot send, reply, delete, move or label mail.

It also reads **only the labels you choose**. Until you choose one, nothing is read.

Each step below names the command to run and what you should see. The detailed version, including
Outlook, is in [EMAIL_SETUP.md](EMAIL_SETUP.md).

## 1. Put your job mail under one label (in Gmail, 3 minutes)

1. In Gmail, create the label **Jobs**: *Settings → Labels → Create new label*.
2. Create filters that apply it: *Settings → Filters → Create a new filter*. Useful filters:
   - **From:** `jobalerts-noreply@linkedin.com OR alert@indeed.com OR dice.com OR ziprecruiter.com` → *Apply the label: Jobs*
   - **Has the words:** `C2C OR "corp to corp" OR requirement OR "contract role"` → *Apply the label: Jobs*
   - Google Groups digests you joined for requirements → *Apply the label: Jobs*
3. Tick **Also apply filter to matching conversations** so existing mail is labelled too.

The label keeps personal mail out of the radar entirely. It is the safe default.

## 2. Create your private Google app (5 minutes, once)

Follow **Gmail, steps 1–5** in [EMAIL_SETUP.md](EMAIL_SETUP.md#gmail-about-10-minutes):

1. Create a project.
2. Enable the Gmail API.
3. Set up the consent screen. For a personal account choose *External*, and add yourself as a test user.
4. Add only the `gmail.readonly` scope.
5. Create a *Desktop app* client.

Then put the two values in `.env`. This file is git-ignored, so it is never committed:

```
GMAIL_CLIENT_ID=...apps.googleusercontent.com
GMAIL_CLIENT_SECRET=GOCSPX-...
```

## 3. Authorize, choose the label, preview (5 minutes)

```powershell
.venv\Scripts\python -m radar.cli email-auth gmail            # browser opens: approve read-only access
.venv\Scripts\python -m radar.cli email-labels gmail          # lists your labels
.venv\Scripts\python -m radar.cli email-labels gmail --set "Jobs"
.venv\Scripts\python -m radar.cli email-preview gmail         # DRY RUN: shows what would be imported, saves nothing
```

`email-preview` prints, for each recent message in the label, whether it is a job email and which postings
would be created. If an alert you expected is missing, adjust the Gmail filter, not the radar.

You can also set the labels in **Settings → Credentials → Mailbox selection**.

## 4. Turn it on

Start the worker (`scripts\start.bat`) or click **Run full cycle now** on *Agent
Operations*. To check that it is working, open **Source coverage**. Its Gmail row shows:

- the last successful sync;
- messages listed and read;
- jobs found, relevant open jobs and C2C-confirmed jobs;
- any messages still pending.

## What the first sync does (safe initial mode)

| Setting (`config/radar.yaml → sources.gmail`) | Default | Meaning |
|---|---|---|
| `labels` | `[]` | Required. Nothing is read until you choose labels. |
| `initial_lookback_days` | 7 | The first sync only looks at the last 7 days. |
| `max_messages_per_run` | 200 | At most 200 messages are read per run. The rest stays **pending** and is read on the next runs, which start without waiting for the interval. Older messages are never skipped. |
| `lookback_days` | 14 | Later syncs never look further back than this. |
| `search_all_mail` | false | Opt-in: search the whole mailbox with `query` instead of labels. |

Each message's date is the time Gmail **received** it, not the `Date:` header the sender wrote.

The sync point only moves forward once every listed message has been read. If a run is interrupted, the
next run continues where it stopped, and nothing is read twice.

## Stopping

- `python -m radar.cli email-forget gmail` deletes the local token.
- Also remove the app at <https://myaccount.google.com/permissions>.
- Jobs already imported stay in the database.
