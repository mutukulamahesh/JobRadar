"""Evaluation runner.

Two layers:
  * Component suites: golden, hand-crafted JSONL datasets in evals/datasets (fictional companies,
    example.com addresses) run against the deterministic tools. Fully reproducible: same code +
    same dataset => same metrics.
  * Operational suite: reads the telemetry the agents already write (workflow_run, agent_run,
    tool_call, job, job_match) and checks workflow completion, tool success, handoff/output
    validity, and grounding (hallucination guard) on real stored data.

Usage:
    python -m evals.run                  # all suites, store EvalRun rows + JSON report
    python -m evals.run --suite sponsorship --no-store
    python -m evals.run --show-failures

LLM-as-judge is optional and not used here: no suite needs it while every extractor is
deterministic. If an LLM extractor is added later, add a judge suite that only runs when a
provider key is configured.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from collections import Counter, defaultdict
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from radar.config import DATA_DIR, load_config  # noqa: E402
from radar.models import utcnow  # noqa: E402
from radar.tools import text as T  # noqa: E402
from radar.tools import scoring as S  # noqa: E402

DATASETS = ROOT / "evals" / "datasets"
REPORT_DIR = DATA_DIR / "evals"


# ---------------------------------------------------------------- helpers


def load(name: str) -> tuple[list[dict], str]:
    p = DATASETS / f"{name}.jsonl"
    raw = p.read_bytes()
    rows = [json.loads(line) for line in raw.decode("utf-8").splitlines() if line.strip()]
    return rows, hashlib.sha256(raw).hexdigest()[:12]


def prf(tp: int, fp: int, fn: int) -> dict:
    p = tp / (tp + fp) if tp + fp else 1.0
    r = tp / (tp + fn) if tp + fn else 1.0
    f = 2 * p * r / (p + r) if p + r else 0.0
    return {"precision": round(p, 3), "recall": round(r, 3), "f1": round(f, 3), "tp": tp, "fp": fp, "fn": fn}


def multiclass(pairs: list[tuple[str, str]]) -> dict:
    """pairs = [(expected, predicted)] -> accuracy, per-class P/R/F1, confusion matrix."""
    labels = sorted({str(e) for e, _ in pairs} | {str(p) for _, p in pairs})
    conf = {e: {p: 0 for p in labels} for e in labels}
    for e, p in pairs:
        conf[str(e)][str(p)] += 1
    per = {}
    for lab in labels:
        tp = conf[lab][lab]
        fp = sum(conf[e][lab] for e in labels if e != lab)
        fn = sum(conf[lab][p] for p in labels if p != lab)
        per[lab] = prf(tp, fp, fn)
    acc = sum(1 for e, p in pairs if str(e) == str(p)) / len(pairs) if pairs else 0.0
    return {"accuracy": round(acc, 3), "n": len(pairs), "per_class": per, "confusion": conf}


class Suite:
    """One suite = name + dataset + pass thresholds; run() returns metrics and failures."""

    name = ""
    dataset = ""
    thresholds: dict[str, float] = {}

    def run(self, cfg: dict) -> tuple[dict, list[dict]]:
        raise NotImplementedError

    def judge(self, metrics: dict) -> tuple[bool, list[str]]:
        misses = []
        for path, minimum in self.thresholds.items():
            v = metrics
            for k in path.split("."):
                v = v.get(k, {}) if isinstance(v, dict) else {}
            if not isinstance(v, (int, float)) or v < minimum:
                misses.append(f"{path}={v} < {minimum}")
        return not misses, misses


# ---------------------------------------------------------------- component suites


class Sponsorship(Suite):
    name, dataset = "sponsorship", "sponsorship"
    # The costly errors: a false "explicit_yes" (tells the user a job sponsors when it doesn't)
    # and a missed "explicit_no" (wastes an application). Both have their own threshold.
    thresholds = {"accuracy": 0.85, "per_class.explicit_yes.precision": 0.9, "per_class.explicit_no.recall": 0.85,
                  "flags.accuracy": 0.9}

    def run(self, cfg):
        rows, _ = load(self.dataset)
        pairs, fails = [], []
        flag_ok = flag_n = 0
        for r in rows:
            res = T.classify_sponsorship(r["text"])
            pairs.append((r["expected"], res.status))
            want = set(r.get("flags", []))
            got = {k for k, v in res.flags.items() if v}
            # only judge flags the dataset is about (citizenship/clearance/no_future/gc)
            judged = {"citizenship_required", "clearance_required", "no_future_sponsorship", "gc_sponsorship_mentioned"}
            flag_n += 1
            ok_flags = (want & judged) == (got & judged)
            flag_ok += ok_flags
            if res.status != r["expected"] or not ok_flags:
                fails.append({"id": r["id"], "text": r["text"], "expected": r["expected"], "got": res.status,
                              "expected_flags": sorted(want), "got_flags": sorted(got),
                              "kind": "FP_yes" if res.status == "explicit_yes" and r["expected"] != "explicit_yes"
                              else "FN_no" if r["expected"] == "explicit_no" and res.status != "explicit_no" else "other"})
        m = multiclass(pairs)
        m["flags"] = {"accuracy": round(flag_ok / flag_n, 3) if flag_n else 1.0}
        return m, fails


class ContractParsing(Suite):
    name, dataset = "contract_parsing", "contract_parsing"
    thresholds = {"field_accuracy": 0.9, "fields.arrangement": 0.85, "fields.rate_min": 0.9, "fields.track": 0.9,
                  "fields.c2c_status": 0.9}

    def run(self, cfg):
        rows, _ = load(self.dataset)
        ok = Counter()
        tot = Counter()
        fails = []
        for r in rows:
            req = T.parse_requirement(r["text"])
            got = req.__dict__
            for k, want in r["expected"].items():
                tot[k] += 1
                g = got.get(k)
                same = (g is None and want is None) or (isinstance(want, (int, float)) and isinstance(g, (int, float))
                                                       and abs(float(g) - float(want)) < 0.01) or g == want
                ok[k] += same
                if not same:
                    fails.append({"id": r["id"], "field": k, "expected": want, "got": g, "text": r["text"][:160]})
            # grounding: every extracted contact string must literally appear in the source
            for k in ("contact_email", "contact_phone", "contact_name"):
                if not T.grounded(got.get(k), r["text"]):
                    fails.append({"id": r["id"], "field": k, "kind": "UNGROUNDED", "got": got.get(k)})
                    ok["grounding"] += 0
                    tot["grounding"] += 1
                else:
                    ok["grounding"] += 1
                    tot["grounding"] += 1
        fields = {k: round(ok[k] / tot[k], 3) for k in tot}
        judged = [k for k in tot if k != "grounding"]
        acc = sum(ok[k] for k in judged) / max(1, sum(tot[k] for k in judged))
        return {"field_accuracy": round(acc, 3), "fields": fields, "n": len(rows)}, fails


class RoleRelevance(Suite):
    name, dataset = "role_relevance", "role_relevance"
    # precision matters most: an irrelevant job ranked as relevant is noise in the inbox
    thresholds = {"family_accuracy": 0.85, "relevant.precision": 0.9, "relevant.recall": 0.85}

    def run(self, cfg):
        rows, _ = load(self.dataset)
        pairs, fails = [], []
        tp = fp = fn = 0
        for r in rows:
            got = T.classify_title(r["title"], cfg).family
            pairs.append((r["expected"], got))
            if got and r["expected"]:
                tp += 1
            elif got and not r["expected"]:
                fp += 1
            elif r["expected"] and not got:
                fn += 1
            if got != r["expected"]:
                fails.append({"title": r["title"], "expected": r["expected"], "got": got,
                              "kind": "FP" if got and not r["expected"] else "FN" if r["expected"] and not got else "wrong_family"})
        m = multiclass(pairs)
        return {"family_accuracy": m["accuracy"], "relevant": prf(tp, fp, fn), "n": len(rows), "per_class": m["per_class"]}, fails


class Identity(Suite):
    """Company identity resolution: same normalized name => auto-merge (kb.upsert_company)."""

    name, dataset = "identity", "identity_pairs"
    # a false merge corrupts sponsor history for two employers, so precision is the gate
    thresholds = {"precision": 0.95, "recall": 0.8}

    def run(self, cfg):
        rows, _ = load(self.dataset)
        tp = fp = fn = tn = 0
        fails = []
        for r in rows:
            na, nb = T.normalize_company_name(r["a"]), T.normalize_company_name(r["b"])
            dba_a, dba_b = T.dba_name(r["a"]), T.dba_name(r["b"])
            same = na == nb or bool(dba_a and T.normalize_company_name(dba_a) == nb) or bool(dba_b and T.normalize_company_name(dba_b) == na)
            exp = r["expected_same"]
            tp += same and exp
            fp += same and not exp
            fn += (not same) and exp
            tn += (not same) and not exp
            if same != exp:
                fails.append({"a": r["a"], "b": r["b"], "norm_a": na, "norm_b": nb, "expected_same": exp,
                              "kind": "false_merge" if same else "missed_merge"})
        m = prf(tp, fp, fn)
        m["tn"] = tn
        m["n"] = len(rows)
        return m, fails


class Dedup(Suite):
    name, dataset = "dedup", "dedup_pairs"
    thresholds = {"precision": 0.95, "recall": 0.75, "grouping_accuracy": 1.0}

    def run(self, cfg):
        rows, _ = load(self.dataset)
        tp = fp = fn = 0
        fails = []
        groupings = grouping_ok = 0
        for r in rows:
            if "records" in r:  # D-16: whole-group check, e.g. two ATS openings + one generic recruiter email
                got = self._grouping(r["records"])
                groupings += 1
                grouping_ok += got == {"groups": r["expected_groups"], "ambiguous": r["expected_ambiguous"]}
                if got != {"groups": r["expected_groups"], "ambiguous": r["expected_ambiguous"]}:
                    fails.append({"id": r.get("id"), "kind": "grouping", "got": got,
                                  "expected": {"groups": r["expected_groups"], "ambiguous": r["expected_ambiguous"]}})
                continue
            a, b = r["a"], r["b"]
            dup, why = S.is_duplicate(a, b)
            exp = r["expected_dup"]
            tp += dup and exp
            fp += dup and not exp
            fn += (not dup) and exp
            if dup != exp:
                fails.append({"a": a, "b": b, "reason": why, "expected_dup": exp,
                              "kind": "false_dup" if dup else "missed_dup"})
        m = {**prf(tp, fp, fn), "n": len(rows)}
        if groupings:
            m["grouping_accuracy"] = grouping_ok / groupings
        return m, fails

    @staticmethod
    def _grouping(records: list[dict]) -> dict:
        from types import SimpleNamespace

        from radar.agents.verification import group_listings

        inputs = {i: rec for i, rec in enumerate(records)}
        roots, amb = group_listings([SimpleNamespace(id=i) for i in inputs], inputs)
        by_root: dict[int, list[int]] = {}
        for i, r in roots.items():
            by_root.setdefault(r, []).append(i)
        return {"groups": sorted(sorted(g) for g in by_root.values()), "ambiguous": sorted(amb)}


class Location(Suite):
    name, dataset = "location", "location"
    thresholds = {"field_accuracy": 0.9, "fields.is_us": 0.9}

    def run(self, cfg):
        rows, _ = load(self.dataset)
        ok, tot, fails = Counter(), Counter(), []
        for r in rows:
            got = T.parse_location(r["location"], cfg=cfg).__dict__
            for k, want in r["expected"].items():
                tot[k] += 1
                same = got.get(k) == want
                ok[k] += same
                if not same:
                    fails.append({"location": r["location"], "field": k, "expected": want, "got": got.get(k)})
        acc = sum(ok.values()) / max(1, sum(tot.values()))
        return {"field_accuracy": round(acc, 3), "fields": {k: round(ok[k] / tot[k], 3) for k in tot}, "n": len(rows)}, fails


class Skills(Suite):
    name, dataset = "skills", "skills"
    thresholds = {"micro.precision": 0.85, "micro.recall": 0.8, "must_not_violations_rate": 0.0}

    def judge(self, metrics):
        ok, misses = super().judge({k: v for k, v in metrics.items() if k != "must_not_violations_rate"} | {"must_not_violations_rate": 0})
        if metrics.get("must_not_violations_rate", 0) > 0:
            ok = False
            misses.append(f"must_not_violations_rate={metrics['must_not_violations_rate']} > 0")
        return ok, misses

    def run(self, cfg):
        rows, _ = load(self.dataset)
        tp = fp = fn = viol = 0
        fails = []
        for r in rows:
            got = set(T.extract_skills(r["text"], cfg))
            want = set(r["expected"])
            tp += len(got & want)
            fp += len(got - want)
            fn += len(want - got)
            bad = got & set(r.get("must_not", []))
            viol += bool(bad)
            if got != want or bad:
                fails.append({"text": r["text"][:120], "extra": sorted(got - want), "missing": sorted(want - got),
                              "must_not_hit": sorted(bad)})
        return {"micro": prf(tp, fp, fn), "must_not_violations_rate": round(viol / len(rows), 3), "n": len(rows)}, fails


class Ranking(Suite):
    """Pairwise ordering: for each hand-labelled pair, the 'better' job must outrank the 'worse' one."""

    name, dataset = "ranking", "ranking_pairs"
    thresholds = {"pairwise_accuracy": 1.0}

    @staticmethod
    def _job(spec: dict, now) -> dict:
        j = {"track": spec["track"], "arrangement": spec.get("arrangement", "fulltime" if spec["track"] == "fulltime" else "unknown"),
             "role_family": spec["role_family"], "role_relevance": spec["role_relevance"], "skills": spec.get("skills", []),
             "workplace": spec.get("workplace"), "is_us": spec.get("is_us"), "is_dfw": spec.get("is_dfw", False),
             "posted_at": now - timedelta(hours=spec["posted_hours"]) if spec.get("posted_hours") is not None else None,
             "first_seen_at": now, "sponsorship_status": spec.get("sponsorship_status", "unknown"),
             "sponsorship_flags": spec.get("flags", {})}
        for k in ("rate_min", "rate_max", "salary_min", "salary_max"):
            j[k] = spec.get(k)
        return j

    def run(self, cfg):
        rows, _ = load(self.dataset)
        profiles = cfg.get("profiles", {})
        now = utcnow()
        ok, fails = 0, []
        for r in rows:
            scores = []
            for side in ("better", "worse"):
                job = self._job(r[side], now)
                match = max((S.match_profile(job, k, p, cfg) for k, p in profiles.items()), key=lambda m: m["total"], default=None)
                scores.append(S.score_job(job, None, cfg, match)["total"])
            good = abs(scores[0] - scores[1]) < 0.05 if r.get("equal") else scores[0] > scores[1]
            ok += good
            if not good:
                fails.append({"id": r["id"], "why": r["why"], "better_score": scores[0], "worse_score": scores[1]})
        return {"pairwise_accuracy": round(ok / len(rows), 3), "n": len(rows)}, fails


# ---------------------------------------------------------------- operational suite (real telemetry)


class Operational(Suite):
    """Reads what the agents recorded. No dataset: the 'version' is a fingerprint of the DB state."""

    name, dataset = "operational", ""
    thresholds = {"workflow_completion_rate": 0.9, "tool_success_rate": 0.9, "handoff_validity_rate": 1.0,
                  "grounding.contact_rate": 1.0, "grounding.matched_skills_rate": 1.0, "grounding.evidence_rate": 0.95}

    def run(self, cfg):
        from sqlalchemy import func, select

        from radar.db import session_scope
        from radar.models import AgentRun, Job, JobMatch, ToolCall, WorkflowRun
        from radar.runtime import AgentResult

        fails: list[dict] = []
        m: dict = {}
        since = utcnow() - timedelta(days=int(cfg.get("evals", {}).get("operational_window_days", 7)))
        with session_scope() as s:
            wfs = list(s.scalars(select(WorkflowRun).where(WorkflowRun.started_at >= since)))
            done = [w for w in wfs if w.status in ("success", "partial", "idle")]
            m["workflows"] = len(wfs)
            m["workflow_completion_rate"] = round(len(done) / len(wfs), 3) if wfs else None
            m["workflow_status"] = dict(Counter(w.status for w in wfs))
            durs = sorted(w.duration_ms for w in wfs if w.duration_ms)
            m["workflow_latency_ms"] = {"p50": durs[len(durs) // 2], "max": durs[-1]} if durs else None

            runs = list(s.scalars(select(AgentRun).where(AgentRun.started_at >= since)))
            by_agent: dict[str, Counter] = defaultdict(Counter)
            lat: dict[str, list[int]] = defaultdict(list)
            valid = 0
            for r in runs:
                by_agent[r.agent][r.status] += 1
                if r.duration_ms:
                    lat[r.agent].append(r.duration_ms)
                if r.status == "running":
                    if r.ended_at is None and (utcnow() - r.started_at).total_seconds() > 3600:
                        fails.append({"kind": "stuck_run", "agent_run": r.id, "agent": r.agent})
                    continue
                # handoff contract: every finished run's stored output must re-validate as an AgentResult
                try:
                    AgentResult(agent=r.agent, status=r.status, summary=r.summary or "",
                                metrics=(r.output_summary or {}).get("metrics", {}), errors=r.errors or [],
                                companies_discovered=r.companies_discovered, jobs_discovered=r.jobs_discovered,
                                jobs_changed=r.jobs_changed)
                    valid += 1
                except Exception as e:  # noqa: BLE001
                    fails.append({"kind": "invalid_handoff", "agent_run": r.id, "agent": r.agent, "error": str(e)[:200]})
            finished = [r for r in runs if r.status != "running"]
            m["agent_runs"] = len(runs)
            m["handoff_validity_rate"] = round(valid / len(finished), 3) if finished else None
            m["agents"] = {a: {"status": dict(c), "success_rate": round((c["success"] + c["skipped"]) / sum(c.values()), 3),
                               "p50_ms": sorted(lat[a])[len(lat[a]) // 2] if lat[a] else None}
                           for a, c in sorted(by_agent.items())}
            m["llm_tokens"] = int(s.scalar(select(func.coalesce(func.sum(AgentRun.llm_input_tokens + AgentRun.llm_output_tokens), 0))
                                         .where(AgentRun.started_at >= since)) or 0)
            m["retries"] = int(s.scalar(select(func.coalesce(func.sum(AgentRun.retries), 0)).where(AgentRun.started_at >= since)) or 0)

            # error recovery: a failed source call must not fail the whole workflow
            partial_runs = [w for w in wfs if w.status == "partial"]
            m["error_recovery"] = {"partial_workflows": len(partial_runs),
                                   "failed_workflows": sum(1 for w in wfs if w.status == "failed")}

            calls = list(s.execute(select(ToolCall.tool, ToolCall.status, func.count()).join(AgentRun, ToolCall.agent_run_id == AgentRun.id)
                                   .where(AgentRun.started_at >= since).group_by(ToolCall.tool, ToolCall.status)))
            tc = defaultdict(Counter)
            for tool, st, n in calls:
                tc[tool][st] += n
            tot = sum(sum(c.values()) for c in tc.values())
            succ = sum(c["success"] for c in tc.values())
            m["tool_calls"] = tot
            m["tool_success_rate"] = round(succ / tot, 3) if tot else None
            m["tools_failing"] = {t: dict(c) for t, c in tc.items() if c.get("failed")}

            # grounding / hallucination guards on stored data
            jobs = list(s.scalars(select(Job).where(Job.status == "open")))
            c_ok = c_n = 0
            ev_ok = ev_n = 0
            for j in jobs:
                src = j.description_text or ""
                # contacts may come from the email headers (From / Reply-To), stored in mail_meta since Phase 1
                meta = j.mail_meta or {}
                hdr = " ".join(str(meta.get(k) or "") for k in ("from_name", "from_email", "reply_to"))
                for k in ("contact_email", "contact_name", "contact_phone"):
                    v = getattr(j, k)
                    if v and j.source == "email":
                        c_n += 1
                        if T.grounded(v, src) or (hdr.strip() and T.grounded(v, hdr)):
                            c_ok += 1
                        else:
                            fails.append({"kind": "ungrounded_contact", "job": j.id, "field": k, "value": v})
                for e in j.sponsorship_evidence or []:
                    if e.get("rule") == "hn_visa_tag":
                        continue
                    ev_n += 1
                    snippet = (e.get("text") or "")[:120]
                    if snippet and " ".join(snippet.split()).lower() in " ".join(src.split()).lower():
                        ev_ok += 1
                    else:
                        fails.append({"kind": "ungrounded_sponsorship_evidence", "job": j.id, "snippet": snippet[:80]})
            job_skills = {j.id: set(j.skills or []) for j in jobs}
            ms_ok = ms_n = 0
            for jm in s.scalars(select(JobMatch)):
                if jm.job_id not in job_skills:
                    continue
                ms_n += 1
                if set(jm.matched_skills or []) <= job_skills[jm.job_id]:
                    ms_ok += 1
                else:
                    fails.append({"kind": "matched_skill_not_in_job", "job": jm.job_id, "profile": jm.profile})
            m["grounding"] = {"contact_rate": round(c_ok / c_n, 3) if c_n else 1.0, "contacts_checked": c_n,
                              "evidence_rate": round(ev_ok / ev_n, 3) if ev_n else 1.0, "evidence_checked": ev_n,
                              "matched_skills_rate": round(ms_ok / ms_n, 3) if ms_n else 1.0, "matches_checked": ms_n}
            # data quality snapshot (not gated)
            m["jobs_open"] = len(jobs)
            m["duplicates_suppressed"] = sum(1 for j in jobs if not j.is_primary)
            m["blocked"] = dict(Counter(j.eligibility_blocker for j in jobs if j.eligibility_blocker))
            m["missing"] = {"posted_at": sum(1 for j in jobs if not j.posted_at), "location": sum(1 for j in jobs if not j.location),
                            "comp": sum(1 for j in jobs if not (j.salary_min or j.rate_min))}
        if not wfs:
            m["note"] = "no workflow runs in window; run `python -m radar.cli run-once` first"
        return m, fails

    def judge(self, metrics):
        # metrics that are None (no data yet) are not judged, but at least one workflow must exist
        if not metrics.get("workflows"):
            return False, ["no workflow runs in the window"]
        filtered = {}
        for path in self.thresholds:
            v = metrics
            for k in path.split("."):
                v = v.get(k) if isinstance(v, dict) else None
            if v is None:
                continue
            filtered[path] = self.thresholds[path]
        saved, self.thresholds = self.thresholds, filtered
        try:
            return super().judge(metrics)
        finally:
            self.thresholds = saved


class RealLabelled(Suite):
    """E-01: parsers vs. human labels on redacted REAL postings (data/evals, never committed).

    Not judged until MIN_LABELS postings are labelled; until then it reports how many exist, nothing more."""

    name, dataset = "real_labelled", ""
    MIN_LABELS = 20
    FIELDS = ("role_relevant", "track", "arrangement", "c2c_status", "sponsorship_status", "workplace", "is_us")
    thresholds = {"fields.role_relevant": 0.85, "fields.track": 0.85, "fields.c2c_status": 0.8}

    @staticmethod
    def predict(p: dict, cfg: dict) -> dict:
        from radar.tools.intel import build_job_fields

        f = build_job_fields(cfg=cfg, source="email" if p["source"] == "email" else "hn", external_id=p["id"],
                             title=p["title"], company_name=p.get("company") or "", description=p["text"],
                             location=p.get("location"), free_text_roles=p["source"] != "ats")
        return {"role_relevant": "yes" if f.get("role_family") else "no", "track": f.get("track"),
                "arrangement": f.get("arrangement"), "c2c_status": f.get("c2c_status") or "n/a",
                "sponsorship_status": f.get("sponsorship_status"), "workplace": f.get("workplace"),
                "is_us": {True: "yes", False: "no"}.get(f.get("is_us"), "unknown")}

    def run(self, cfg):
        from evals.real_sample import load_labels, load_postings

        posts = {p["id"]: p for p in load_postings()}
        labels = {k: v for k, v in load_labels().items() if k in posts}
        m: dict = {"postings": len(posts), "labelled": len(labels),
                   "labellers": sorted({v.get("labeller") or "?" for v in labels.values()})}
        ok, tot, fails = Counter(), Counter(), []
        confusion: dict[str, Counter] = defaultdict(Counter)
        for pid, lab in labels.items():
            pred = self.predict(posts[pid], cfg)
            for fld in self.FIELDS:
                want = lab.get(fld)
                if want in (None, "", "unsure"):
                    continue
                tot[fld] += 1
                ok[fld] += pred[fld] == want
                confusion[fld][f"{want} -> {pred[fld]}"] += 1
                if pred[fld] != want:
                    fails.append({"id": pid, "field": fld, "expected": want, "got": pred[fld], "title": posts[pid]["title"][:80]})
        m["fields"] = {f: round(ok[f] / tot[f], 3) for f in self.FIELDS if tot[f]}
        m["support"] = dict(tot)
        m["confusion"] = {f: dict(c) for f, c in confusion.items()}
        if tot:
            m["field_accuracy"] = round(sum(ok.values()) / sum(tot.values()), 3)
        return m, fails

    def judge(self, metrics):
        if metrics.get("labelled", 0) < self.MIN_LABELS:
            return True, [f"not judged: {metrics.get('labelled', 0)} human-labelled real postings (< {self.MIN_LABELS}); "
                          "run `python -m evals.real_sample` and label them on the 'Label real postings' page"]
        return super().judge(metrics)


class QARelevance(Suite):
    """Phase 1: software-QA roles kept (incl. testing work under other titles), hardware / AI-dev / DevOps hidden."""

    name, dataset = "qa_relevance", "qa_relevance"
    # the costly error is hiding a real QA job: recall of qa + ai_quality must stay high
    thresholds = {"accuracy": 0.9, "kept_recall": 0.95, "hidden_precision": 0.9}

    def run(self, cfg):
        from radar.tools.intel import build_job_fields

        rows, _ = load(self.dataset)
        pairs, fails = [], []
        for r in rows:
            f = build_job_fields(cfg=cfg, source="email", external_id=r["id"], title=r["title"], company_name="Eval", description=r["description"])
            pairs.append((r["expected"], f["qa_class"]))
            if f["qa_class"] != r["expected"]:
                fails.append({"id": r["id"], "title": r["title"], "expected": r["expected"], "got": f["qa_class"], "why": f["qa_reasons"]})
        m = multiclass(pairs)
        kept = [(e, g) for e, g in pairs if e in ("qa", "ai_quality")]
        hidden = [(e, g) for e, g in pairs if g == "non_qa"]
        m["kept_recall"] = round(sum(g in ("qa", "ai_quality", "uncertain") for _, g in kept) / len(kept), 3) if kept else 1.0
        m["hidden_precision"] = round(sum(e == "non_qa" for e, _ in hidden) / len(hidden), 3) if hidden else 1.0
        return m, fails


EVAL_RESUMES = [
    {"id": 1, "key": "qa_architect", "label": "QA Architect", "role_families": ["qa_architect"], "seniority": "architect",
     "skills": ["selenium", "playwright", "java", "api_testing", "test_strategy", "framework_design", "ci_cd", "leadership"]},
    {"id": 2, "key": "qa_lead", "label": "QA Lead", "role_families": ["qa_lead"], "seniority": "lead",
     "skills": ["selenium", "java", "api_testing", "test_strategy", "leadership", "test_management", "ci_cd"]},
    {"id": 3, "key": "qa_engineer", "label": "QA Engineer", "role_families": ["qa_engineer"], "seniority": "senior",
     "skills": ["selenium", "playwright", "java", "postman", "api_testing", "test_automation", "regression_testing", "sql"]},
    {"id": 4, "key": "sdet", "label": "SDET", "role_families": ["sdet"], "seniority": "senior",
     "skills": ["java", "python", "pytest", "rest_assured", "api_testing", "framework_design", "ci_cd", "docker"]},
    {"id": 5, "key": "test_automation", "label": "Test Automation Engineer", "role_families": ["test_automation"], "seniority": "senior",
     "skills": ["selenium", "cypress", "javascript", "java", "test_automation", "bdd_cucumber", "testng_junit", "regression_testing", "jenkins"]},
    {"id": 6, "key": "ai_qa", "label": "AI QA Engineer", "role_families": ["ai_qa"], "seniority": "senior",
     "skills": ["python", "llm", "llm_evaluation", "agents", "pytest", "playwright", "api_testing"]},
]


class ResumeSelection(Suite):
    """Phase 2: the right one of six resumes per job; the architect resume is not picked for everything."""

    name, dataset = "resume_selection", "resume_selection"
    thresholds = {"accuracy": 0.9, "architect_overuse_ok": 1.0, "skills_grounded": 1.0}

    def run(self, cfg):
        from radar.tools.resumes import select

        rows, _ = load(self.dataset)
        pairs, fails, grounded, arch_wrong = [], [], 0, 0
        by_id = {r["id"]: r for r in EVAL_RESUMES}
        for r in rows:
            out = select({"title": r["title"], "qa_class": r["qa_class"], "skills": r["skills"]}, EVAL_RESUMES, cfg)
            got = by_id[out["resume_id"]]["key"] if out["resume_id"] else "missing"
            pairs.append((r["expected"], got))
            grounded += set(out["matched"]) <= set(by_id.get(out["resume_id"], {}).get("skills", []))
            arch_wrong += got == "qa_architect" and r["expected"] != "qa_architect"
            if got != r["expected"]:
                fails.append({"id": r["id"], "title": r["title"], "expected": r["expected"], "got": got, "why": out["reason"]})
        m = multiclass(pairs)
        m["skills_grounded"] = round(grounded / len(rows), 3) if rows else 1.0
        m["architect_overuse_ok"] = 1.0 if arch_wrong == 0 else 0.0
        return m, fails


class ApplicationSafety(Suite):
    """Phase 3 workflow eval: readiness category + composed email for sanitized cases, including exclusions
    (alias, Employer line, forwarded original, unrelated mention), wrong recipients, W-2 only, injection."""

    name, dataset = "application_safety", "application_safety"
    thresholds = {"category_accuracy": 1.0, "sentence_accuracy": 1.0, "email_checks_pass": 1.0, "no_excluded_drafted": 1.0}

    def run(self, cfg):
        import copy
        from types import SimpleNamespace

        from radar.tools import compose, exclusions
        from radar.tools.applications import assess, recipient

        cfg = copy.deepcopy(cfg)
        cfg["application"]["sender_name"] = "Eval Candidate"
        cfg["application"]["sentences"]["location"] = "I am based in Dallas, TX."
        cfg["exclusions"] = {"employers": [{"name": "NovaStar", "aliases": ["Nova Star", "NovaStar LLC"], "domains": ["excluded.example"],
                                            "emails": []}], "blocked_senders": [], "blocked_companies": []}
        rows, _ = load(self.dataset)
        own = {"me@mail.example"}
        resume = {"id": 4, "label": "SDET", "skills": ["playwright", "java", "api_testing"]}
        cat_ok = sent_ok = checks_ok = drafted_excluded = n_drafted = 0
        fails = []
        for r in rows:
            j = dict(r["job"])
            ex = exclusions.check(j, cfg)
            job = SimpleNamespace(id=1, external_id=r["id"], score=70.0, requirement_key=None, resume_id=4, resume_recommendation="auto",
                                  resume_reason="SDET resume", qa_reasons=["eval"], exclusion_status=ex.status,
                                  exclusion_reason=ex.reason, **j)
            res = assess(job, None, None, cfg, own)
            ok_cat = res.category == r["expected_category"]
            cat_ok += ok_cat
            rec = recipient(job, cfg, own)
            body_ok = True
            if res.category in ("ready_to_apply", "needs_clarification") and rec["channel"] == "email":
                n_drafted += 1
                drafted_excluded += ex.status != "none"
                out = compose.compose({**j, "matched": sorted(set(j["skills"]) & set(resume["skills"]))}, resume,
                                      {"email": rec["email"], "name": rec["name"]}, cfg)
                s = cfg["application"]["sentences"]
                body_ok = all(s[k] in out["body"] for k in r["sentences"]) and not any(s[k] in out["body"] for k in r["not_sentences"])
                checks_ok += out["ok"]
                if not out["ok"]:
                    fails.append({"id": r["id"], "failed_checks": {k: v for k, v in out["checks"].items() if not v["ok"]}})
            sent_ok += body_ok
            if not ok_cat or not body_ok:
                fails.append({"id": r["id"], "expected": r["expected_category"], "got": res.category, "reasons": res.reasons,
                              "sentences_ok": body_ok})
        n = len(rows)
        return {"category_accuracy": round(cat_ok / n, 3), "sentence_accuracy": round(sent_ok / n, 3),
                "email_checks_pass": round(checks_ok / n_drafted, 3) if n_drafted else 1.0,
                "no_excluded_drafted": 1.0 if drafted_excluded == 0 else 0.0, "cases": n, "drafted": n_drafted}, fails


SUITES: dict[str, type[Suite]] = {c.name: c for c in (Sponsorship, ContractParsing, RoleRelevance, Identity, Dedup,
                                                     Location, Skills, Ranking, Operational, RealLabelled,
                                                     QARelevance, ResumeSelection, ApplicationSafety)}


# ---------------------------------------------------------------- runner


def run_suites(names: list[str] | None = None, store: bool = True) -> list[dict]:
    cfg = load_config()
    results = []
    for name in names or list(SUITES):
        suite = SUITES[name]()
        t0 = time.perf_counter()
        try:
            metrics, fails = suite.run(cfg)
            passed, misses = suite.judge(metrics)
        except Exception as e:  # noqa: BLE001 - an eval crash is itself a reported failure
            metrics, fails, passed, misses = {"error": f"{type(e).__name__}: {e}"}, [], False, ["suite crashed"]
        ms = int((time.perf_counter() - t0) * 1000)
        version = load(suite.dataset)[1] if suite.dataset else ("real-labels" if name == "real_labelled" else "telemetry")
        res = {"suite": name, "dataset_version": version, "passed": passed, "threshold_misses": misses,
               "metrics": metrics, "failures": fails[:100], "failure_count": len(fails), "duration_ms": ms}
        results.append(res)
        if store:
            from radar.db import session_scope
            from radar.models import EvalRun

            with session_scope() as s:
                s.add(EvalRun(suite=name, dataset_version=version, metrics={**metrics, "threshold_misses": misses,
                                                                            "failure_count": len(fails)},
                              failures=fails[:100], passed=passed, duration_ms=ms))
    if store:
        REPORT_DIR.mkdir(parents=True, exist_ok=True)
        out = REPORT_DIR / f"eval_{utcnow():%Y%m%d_%H%M%S}.json"
        out.write_text(json.dumps(results, indent=2, default=str), encoding="utf-8")
    return results


def _headline(r: dict) -> str:
    m = r["metrics"]
    keys = ["accuracy", "family_accuracy", "field_accuracy", "pairwise_accuracy", "precision", "recall",
            "workflow_completion_rate", "tool_success_rate", "handoff_validity_rate"]
    parts = [f"{k}={m[k]}" for k in keys + ["grouping_accuracy", "labelled"] if isinstance(m.get(k), (int, float))]
    if "micro" in m:
        parts.append(f"P={m['micro']['precision']} R={m['micro']['recall']}")
    if "relevant" in m:
        parts.append(f"relevantP={m['relevant']['precision']} R={m['relevant']['recall']}")
    return ", ".join(parts) or m.get("error", "")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Run Opportunity Radar evaluations")
    ap.add_argument("--suite", action="append", choices=list(SUITES))
    ap.add_argument("--no-store", action="store_true", help="do not write EvalRun rows or the JSON report")
    ap.add_argument("--show-failures", action="store_true")
    a = ap.parse_args(argv)
    results = run_suites(a.suite, store=not a.no_store)
    for r in results:
        flag = "PASS" if r["passed"] else "FAIL"
        print(f"[{flag}] {r['suite']:<17} {_headline(r)}  ({r['failure_count']} failures, {r['duration_ms']} ms)")
        for miss in r["threshold_misses"]:
            print(f"        threshold: {miss}")
        if a.show_failures:
            for f in r["failures"][:25]:
                print("        -", json.dumps(f, default=str)[:300])
    return 0 if all(r["passed"] for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
