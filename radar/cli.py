"""Command line: python -m radar.cli <command>

  run-once [--agents a,b]   run one discovery cycle now (optionally forcing agents)
  status                    knowledge-base counts and last workflow
  import-text FILE          copy a requirement/alert email (.eml/.txt) into the inbox
  graph                     print the workflow as Mermaid
  email-auth gmail|outlook  authorize read-only mailbox access (opens a browser / prints a device code)
  email-status              connector status for Gmail and Outlook (no network)
  email-forget gmail|outlook  delete the stored token for a mailbox
  email-labels gmail|outlook [--set "Jobs"]  list labels/folders, or choose which ones the radar may read
  email-preview gmail|outlook [--limit 50]   dry run: what would be imported (saves nothing)
  mail-meta-backfill        read-only: capture email headers for already imported Gmail jobs
  email-send-auth           Phase 4: authorize sending (gmail.send + your address; separate token)
  email-send-forget         delete the sending token
  send-status               sending mode, authorization, emergency stop, 24-hour usage
  send-stop [--off]         emergency stop for sending (or lift it)
  send-dry-run APP_ID       build and validate an approved draft's email; nothing is sent
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys

from sqlalchemy import func, select


def cmd_run_once(args) -> None:
    from radar.graph import run_cycle

    forced = [a.strip() for a in (args.agents or "").split(",") if a.strip()]
    out = run_cycle(trigger="manual" if forced else "cli", forced_agents=forced)
    print(f"workflow #{out['workflow_run_id']} finished in {out['seconds']}s")
    for agent, status, summary in out["results"]:
        print(f"  {agent:22} {status:8} {summary}")


def cmd_status(args) -> None:
    from radar.db import session_scope
    from radar.models import CareerBoard, Company, Job, WorkflowRun

    with session_scope() as s:
        print("companies:", s.scalar(select(func.count(Company.id))),
              "| boards:", s.scalar(select(func.count(CareerBoard.id))),
              "| open jobs:", s.scalar(select(func.count(Job.id)).where(Job.status == "open")))
        for track in ("contract", "fulltime"):
            n = s.scalar(select(func.count(Job.id)).where(Job.status == "open", Job.track == track))
            print(f"  {track}: {n} open")
        wr = s.scalars(select(WorkflowRun).order_by(WorkflowRun.id.desc())).first()
        if wr:
            print(f"last workflow #{wr.id} {wr.status} {wr.started_at:%Y-%m-%d %H:%M} UTC: {wr.summary}")


def cmd_import(args) -> None:
    from radar.tools.sources import inbox_dir

    dst = inbox_dir() / args.file.split("\\")[-1].split("/")[-1]
    shutil.copy(args.file, dst)
    print(f"copied to {dst}; the contract discovery agent picks it up on its next run")


def cmd_email_auth(args) -> None:
    from radar.tools import mail

    out = mail.authorize_gmail() if args.provider == "gmail" else mail.authorize_outlook()
    print(f"{out['provider']}: authorized, scope = {out['scope']} (read-only). Token stored in {mail.token_path(args.provider)}")


def cmd_email_status(args) -> None:
    from radar.tools import mail

    for p in mail.PROVIDERS:
        st = mail.mail_status(None, p)
        print(f"  {p:8} {st['state']:24} {st['detail']}")


def cmd_email_forget(args) -> None:
    from radar.tools import mail

    print("deleted" if mail.revoke_local(args.provider) else "no stored token",
          "- also remove the app's access in your Google / Microsoft account security settings")


def _mail_ctx():
    import radar.tools  # noqa: F401
    from radar.runtime import AgentContext

    return AgentContext(agent="cli", allowed_tools=["mail.*"])


def cmd_email_labels(args) -> None:
    """List labels/folders, or save the selection (--set "Jobs, Recruiters")."""
    from radar.config import save_override

    if args.set is not None:
        names = [x.strip() for x in args.set.split(",") if x.strip()]
        key = "labels" if args.provider == "gmail" else "folders"
        save_override({"sources": {args.provider: {key: names}}})
        print(f"{args.provider}: will read only {key} {names}. Next: python -m radar.cli email-preview {args.provider}")
        return
    names = _mail_ctx().call("mail.list_labels", args.provider)
    print(f"{args.provider} {'labels' if args.provider == 'gmail' else 'folders'}:")
    for n in names:
        print("  ", n)
    print(f'\nselect with: python -m radar.cli email-labels {args.provider} --set "Name1, Name2"')


def cmd_email_preview(args) -> None:
    """Dry run of the initial sync: reads up to --limit messages of the selected labels/folders and shows what
    would be imported. Writes nothing (no jobs, no sync state). Subjects of non-job mail are not printed."""
    from datetime import timedelta

    from radar.models import utcnow
    from radar.tools.email_parse import parse_message, relevance
    from radar.tools.text import parse_requirement

    ctx = _mail_ctx()
    st = ctx.call("mail.status", args.provider)
    if st["state"] != "ready":
        print(f"{args.provider}: {st['detail']}")
        return
    sc = ctx.cfg["sources"][args.provider]
    since = utcnow() - timedelta(days=int(sc.get("initial_lookback_days", 7)))
    listing = ctx.call("mail.list_ids", args.provider, since.isoformat(), 5000)
    ids = [i["id"] for i in listing["items"]][:args.limit]
    print(f"{len(listing['items'])} messages in the selected scope since {since:%Y-%m-%d}; previewing the newest {len(ids)}")
    skipped: dict[str, int] = {}
    n_jobs = 0
    for mid in ids:
        m = ctx.call("mail.get_message", args.provider, mid)
        ok, why = relevance(m["subject"], m.get("sender"), m.get("text") or "", m.get("html") or "")
        if not ok:
            skipped[why] = skipped.get(why, 0) + 1
            continue
        for p in parse_message(subject=m["subject"], sender=m.get("sender"), date=m.get("date"), text=m.get("text") or "",
                               html=m.get("html") or "", ref=m["ref"]):
            n_jobs += 1
            req = parse_requirement(p["description"])
            print(f"  + {p['title'][:70]:70} | {(p.get('company') or '?')[:25]:25} | {req.arrangement:20} "
                  f"C2C {req.c2c_status or '-'}")
    print(f"\nwould import {n_jobs} postings; skipped as not job-related: {skipped or 'none'}")
    print("Nothing was saved. When it looks right, the email agent imports on its next cycle.")


def cmd_mail_meta_backfill(args) -> None:
    """Read-only: fetch only the headers (From, Reply-To, List-Id, Message-ID, Subject, thread id) of messages that
    jobs were imported from before mail_meta existed, and remember the connected mailbox's own address."""
    from sqlalchemy import select

    from radar.db import session_scope
    from radar.models import Job, SourceState, utcnow
    from radar.tools import exclusions

    ctx = _mail_ctx()
    st = ctx.call("mail.status", "gmail")
    if st["state"] != "ready":
        print(f"gmail not ready: {st['detail']}")
        return
    own = ctx.call("mail.profile_email", "gmail")
    with session_scope() as s:
        row = s.get(SourceState, "gmail_profile") or SourceState(key="gmail_profile", cursor={})
        row.cursor, row.last_run_at = {"email": own}, utcnow()
        s.add(row)
        refs = sorted({j.message_ref for j in s.scalars(select(Job).where(Job.message_ref.like("gmail:%")))
                       if args.all or not j.mail_meta})
    done = failed = 0
    metas = {}
    for ref in refs[: args.limit]:
        try:
            metas[ref] = ctx.call("mail.get_meta", "gmail", ref.split(":", 1)[1])
            done += 1
        except Exception as e:  # noqa: BLE001
            failed += 1
            print(f"  {ref}: {str(e)[:120]}")
    with session_scope() as s:
        n = 0
        for j in s.scalars(select(Job).where(Job.message_ref.in_(list(metas)))):
            j.mail_meta, j.needs_scoring = metas[j.message_ref], True
            n += 1
    res = exclusions.apply_all(ctx.cfg)
    print(f"headers read for {done} messages ({failed} failed), {n} jobs updated; mailbox address recorded: {'yes' if own else 'no'}; "
          f"exclusions: {res['excluded']} excluded, {res['review']} review")


def cmd_graph(args) -> None:
    from radar.graph import build_cycle_graph

    print(build_cycle_graph().compile().get_graph().draw_mermaid())


def cmd_email_send_auth(args) -> None:
    from radar.tools import gmail_send

    out = gmail_send.authorize()
    print(f"sending authorized for {out.get('email')} (scopes: {out.get('scope')}). Sending stays off until you turn it "
          "on in Settings → Sending; each send still needs your click.")


def cmd_email_send_forget(args) -> None:
    from radar.tools import gmail_send

    print("sending token deleted" if gmail_send.forget() else "no sending token stored")


def cmd_send_status(args) -> None:
    from radar.config import load_config
    from radar.tools import gmail_send

    for k, v in gmail_send.status(load_config()).items():
        print(f"{k:16} {v}")


def cmd_send_stop(args) -> None:
    from radar.tools import gmail_send

    gmail_send.set_emergency_stop(not args.off)
    print("emergency stop lifted" if args.off else "emergency stop ON: nothing can be sent")


def cmd_send_dry_run(args) -> None:
    from radar.config import load_config
    from radar.tools import gmail_send

    try:
        out = gmail_send.send_application(args.application_id, load_config(), dry_run=True)
    except gmail_send.SendRefused as e:
        print("refused:", "; ".join(e.problems))
        return
    print(json.dumps({k: out[k] for k in ("status", "attempt_id", "would_send", "problems", "preview")}, indent=2, default=str))


def main(argv=None) -> None:
    p = argparse.ArgumentParser(prog="radar")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run-once")
    r.add_argument("--agents", default="")
    sub.add_parser("status")
    i = sub.add_parser("import-text")
    i.add_argument("file")
    sub.add_parser("graph")
    for name in ("email-auth", "email-forget"):
        e = sub.add_parser(name)
        e.add_argument("provider", choices=["gmail", "outlook"])
    sub.add_parser("email-status")
    lb = sub.add_parser("email-labels")
    lb.add_argument("provider", choices=["gmail", "outlook"])
    lb.add_argument("--set", default=None, help='comma-separated names to read, e.g. "Jobs, Recruiters"')
    pv = sub.add_parser("email-preview")
    pv.add_argument("provider", choices=["gmail", "outlook"])
    pv.add_argument("--limit", type=int, default=50)
    mb = sub.add_parser("mail-meta-backfill", help="read-only: capture email headers for already imported Gmail jobs")
    mb.add_argument("--limit", type=int, default=500)
    mb.add_argument("--all", action="store_true", help="also refresh jobs that already have headers")
    sub.add_parser("email-send-auth")
    sub.add_parser("email-send-forget")
    sub.add_parser("send-status")
    ss = sub.add_parser("send-stop")
    ss.add_argument("--off", action="store_true", help="lift the emergency stop")
    dr = sub.add_parser("send-dry-run")
    dr.add_argument("application_id", type=int)
    args = p.parse_args(argv)
    {"run-once": cmd_run_once, "status": cmd_status, "import-text": cmd_import, "graph": cmd_graph,
     "email-auth": cmd_email_auth, "email-status": cmd_email_status, "email-forget": cmd_email_forget,
     "email-labels": cmd_email_labels, "email-preview": cmd_email_preview, "mail-meta-backfill": cmd_mail_meta_backfill,
     "email-send-auth": cmd_email_send_auth, "email-send-forget": cmd_email_send_forget, "send-status": cmd_send_status,
     "send-stop": cmd_send_stop, "send-dry-run": cmd_send_dry_run}[args.cmd](args)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
