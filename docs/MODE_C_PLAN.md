# Mode C (controlled automatic sending): plan, not implemented

Status: **proposal for approval**. Mode C stays disabled until you approve it and the Mode B period (5–10
manually approved sends) has gone well. No paid LLM, no new infrastructure.

## 1. What Mode C would send automatically

Only jobs that pass every gate below; everything else stays in Mode B (draft waits for you).

| Gate | Rule (all must hold) |
|---|---|
| Fresh | recruiter email received ≤ 48 h ago (configurable) |
| QA fit | `qa_class` = qa or ai_quality; US-eligible; no eligibility blocker |
| Resume | resume outcome **auto** (high confidence); file present, SHA-256 matches upload |
| Recipient | taken from the email headers with no conflict (no relay, no other-domain Reply-To, not a mailing list); never a recipient you only confirmed for another job |
| Title | no title problem |
| Employer | exclusion check `none` (every employer, sender and domain you configured); `review` never auto-sends |
| Duplicates | no earlier attempt for the application; no other vendor for the requirement; application not applied |
| Content | all draft checks pass; deterministic template, unedited |

Two kinds, each switchable on its own:

- **Applications** (resume attached): contract with C2C **confirmed**, or full-time (H-1B transfer sentence,
  plus the employer/payroll question for staffing firms).
- **Clarifications** (no resume): contract with C2C not stated. Off by default; you decide after seeing
  how recruiters answer the manual ones.

Always manual: weak / ambiguous / manual resume outcomes, confirmed-by-you recipients, conditional C2C,
the resume follow-up after a recruiter answers a clarification, portal applications.

## 2. Limits (new settings under `sending:`)

```yaml
sending:
  daily_limit: 5              # overall: every live send in 24 h (exists)
  auto:
    enabled: false
    applications_per_day: 3   # automatic applications
    clarifications_per_day: 0 # automatic clarifications (off until you choose)
    per_run: 2                # at most per discovery cycle
    per_recipient_domain_per_day: 1
    max_age_hours: 48
    min_score: 70
    hours: "08:00-18:00"      # local time; outside it, qualified jobs wait for the next window
```

Manual sends count against `daily_limit` too. Uncertain and in-progress attempts count (as today).

## 3. Flow

1. Email discovery (every cycle) → parse → exclusions → resume selection → readiness (unchanged).
2. New step in the worker: for each new job that passes §1 and the limits, compose → checks → the existing
   `gmail_send.send_application` with an `auto` policy instead of your click. One POST, never retried.
3. Everything else gets a Mode B draft as today.

## 4. Safety that already exists and is reused

Separate `gmail.send` token, identity and alias check, Gmail threading check, attachment validation,
unique attempt keys, one vendor per requirement, daily limit counting uncertain attempts, emergency stop
(button, `send-stop`, `data/STOP_SENDING`), uncertain-result reconciliation.

**Auto-pause** (new): Mode C pauses itself and notifies you on any uncertain result, any 401/403 from Gmail,
two failures in a day, or a bounce in a thread it sent to. Resuming is your click.

## 5. Recruiter response tracking (new, read-only)

Each cycle, read the Gmail threads of sent attempts (metadata, existing read-only token):

- a reply from the recruiter → application `recruiter_responded`, desktop alert, shown in Applications;
- a bounce (mailer-daemon) → mark failed, auto-pause;
- no automatic follow-ups. Replies are yours to answer.

## 6. Daily summary (extends the existing digest)

Applications sent (auto / manual), clarifications sent, recruiter replies, uncertain attempts, and blocked
opportunities grouped by reason (excluded employer, resume missing, C2C not accepted, duplicate
requirement, relay recipient, over limit), each with a link to the Application Center.

## 7. Rollout

1. **Shadow (3–5 days):** Mode C decides and records `dry_run` attempts only. You compare its choices with
   yours; any disagreement becomes a rule or a test.
2. **Applications only:** C2C-confirmed contracts and full-time, 2 per day.
3. **Raise limits / enable clarifications** only if replies and quality justify it.

## 8. Tests before enabling

Each gate refuses with mocked Gmail; limits per kind and overall; per-run cap; auto-pause triggers;
response tracking marks replies and bounces; excluded-employer aliases and domains never auto-send; shadow mode never posts;
a full cycle with respx sends exactly the qualified jobs and nothing else.

Estimated size: one policy step in the worker, one response tracker, settings, summary lines, tests.
