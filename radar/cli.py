"""Command line: python -m radar.cli <command>

  run-once [--agents a,b]   run one discovery cycle now (optionally forcing agents)
  status                    knowledge-base counts and last workflow
  import-text FILE          copy a requirement/alert email (.eml/.txt) into the inbox
  graph                     print the workflow as Mermaid
  email-auth gmail|outlook  authorize read-only mailbox access (opens a browser / prints a device code)
  email-status              connector status for Gmail and Outlook (no network)
  email-forget gmail|outlook  delete the stored token for a mailbox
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


def cmd_graph(args) -> None:
    from radar.graph import build_cycle_graph

    print(build_cycle_graph().compile().get_graph().draw_mermaid())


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
    args = p.parse_args(argv)
    {"run-once": cmd_run_once, "status": cmd_status, "import-text": cmd_import, "graph": cmd_graph,
     "email-auth": cmd_email_auth, "email-status": cmd_email_status, "email-forget": cmd_email_forget}[args.cmd](args)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
