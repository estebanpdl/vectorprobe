"""Dispatch approved drafting work through the native receipt and exposure journal."""

from hashlib import sha256
import json
import os

from ..auth import protection
from ..accounting.pricing import snapshot
from ..auth.commands import required_credentials
from ..configuration.schema import StudyError
from ..execution import attempts
from ..execution.campaign import admit, compare, read_campaign, verify_cell
from ..execution.journal import DRAFT_JOURNAL, connect, encode, encode_receipt, timestamp, writer_lock
from ..execution.runner import Clock, Scheduler, no_fault
from .approval import confirm
from .draft_plan import check_approval, propose
from .draft_review import candidate_records, publish_review
from .prompt_output import checked_candidates
from .recipe import load_recipe


def _record_approval(db, proposal, approval):
    with db:
        db.execute("""CREATE TABLE IF NOT EXISTS draft_approval (
                   singleton INTEGER PRIMARY KEY CHECK(singleton=1), scope TEXT NOT NULL, approval TEXT NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS draft_decisions (
                   attempt_id TEXT PRIMARY KEY REFERENCES attempts, receipt_sha256 TEXT NOT NULL,
                   decision TEXT NOT NULL, rejection_reason TEXT, candidate_count INTEGER NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS draft_receipts (
                   attempt_id TEXT PRIMARY KEY REFERENCES attempts, receipt_sha256 TEXT NOT NULL)""")
        db.execute("""CREATE TRIGGER IF NOT EXISTS seal_draft_receipt AFTER UPDATE OF observation ON attempts
                   WHEN NEW.observation IS NOT NULL BEGIN
                   INSERT INTO draft_receipts VALUES (NEW.attempt_id, sha256_utf8(NEW.observation)); END""")
        scope = encode(proposal.scope)
        row = db.execute("SELECT scope, approval FROM draft_approval WHERE singleton=1").fetchone()
        if row is None:
            db.execute("INSERT INTO draft_approval VALUES (1, ?, ?)", (scope, encode(approval)))
            return approval
        if row["scope"] != scope:
            raise StudyError("saved drafting journal belongs to a different approval scope")
        return json.loads(row["approval"])


def _classify(db, job, prompt, proposal):
    attempt = attempts.latest(db, job.id)
    if attempt is None:
        return {"status": "pending"}, []
    if attempt["state"] != "finished":
        raise StudyError("draft receipt recovery must finish before publication")
    if attempt["wire"] != encode(job.cell.request["wire"]) or attempt["ordinal"] != 1:
        raise StudyError("draft attempt does not identify the approved request")
    observed = json.loads(attempt["observation"])
    outcome = json.loads(attempt["outcome"])
    receipt_sha = sha256(attempt["observation"].encode()).hexdigest()
    seal = db.execute("SELECT receipt_sha256 FROM draft_receipts WHERE attempt_id=?", (attempt["attempt_id"],)).fetchone()
    if seal is None or seal[0] != receipt_sha:
        raise StudyError("draft receipt SHA-256 mismatch")
    derived = attempts.normalize(job, observed)
    if any(derived.get(field) != outcome.get(field) for field in ("status", "answer")):
        raise StudyError("saved draft answer differs from its transport receipt")
    answer = outcome.get("answer")
    exposure = db.execute("SELECT * FROM exposures WHERE attempt_id=?", (attempt["attempt_id"],)).fetchone()
    status, reason, candidates = outcome["status"], outcome.get("error_message") or outcome.get("reason"), []
    if status == "answered":
        try:
            candidates = checked_candidates(answer, prompt)
            status = "accepted" if candidates else "empty"
        except StudyError as exc:
            status, reason = "rejected", str(exc)
    if reason is not None:
        reason = str(reason).encode("utf-8", errors="backslashreplace").decode("utf-8")
    try:
        answer_sha = sha256(answer.encode()).hexdigest() if isinstance(answer, str) else None
    except UnicodeEncodeError:
        answer_sha = None
    values = (attempt["attempt_id"], receipt_sha, status, reason, len(candidates))
    saved = db.execute("SELECT * FROM draft_decisions WHERE attempt_id=?", (attempt["attempt_id"],)).fetchone()
    if saved is None:
        with db:
            db.execute("INSERT INTO draft_decisions VALUES (?, ?, ?, ?, ?)", values)
    elif tuple(saved) != values:
        raise StudyError("draft decision or receipt differs from its saved digest")
    return dict(status=status, reason=reason, draft_job=proposal.identity, attempt_id=attempt["attempt_id"],
                provider=job.provider, model=job.cell.request["model"],
                draft_time=timestamp(attempt["received_at"]), receipt_sha256=receipt_sha,
                response_sha256=sha256(encode_receipt(observed["body"]).encode()).hexdigest(),
                answer_sha256=answer_sha,
                exposure=exposure["state"], cost_usd=exposure["cost_usd"], reserved_usd=exposure["reservation_usd"],
                accounting=json.loads(exposure["accounting"]) if exposure["accounting"] else None,
                candidate_count=len(candidates)), candidates


def _collect(db, proposal, campaign, approval, stops, completed):
    sources = {e["snapshot_id"]: e for e in proposal.scope["entries"] if e["outcome"] == "captured"}
    outcomes, records = [], []
    for term in proposal.scope["inputs"]:
        prompt = proposal.prompts[term["occurrence_id"]]
        job = campaign.jobs[term["job_id"]]
        receipt, candidates = completed[job.id] if job.id in completed else _classify(db, job, prompt, proposal)
        if receipt["status"] == "pending":
            receipt["reason"] = stops.get(job.id, "call has not been sent")
        outcomes.append(dict(snapshot_id=prompt.snapshot_id, occurrence_id=prompt.occurrence_id, **receipt))
        source = sources[prompt.snapshot_id]
        records.extend(candidate_records(term, source["named_url"], receipt, candidates,
                                         narrative=source["narrative"]))
    return publish_review(proposal, approval, outcomes, records)


def execute(proposal, approval_path, *, dispatch=None, clock=None, fault=no_fault):
    approval = check_approval(approval_path, proposal)
    directory = proposal.directory
    clock = clock or Clock()
    with writer_lock(directory):
        path = directory / DRAFT_JOURNAL
        if path.exists():
            protection.check_private(path)
        else:
            os.close(protection.open_private(path, create=True, writable=True))
        with connect(directory, create=True, filename=DRAFT_JOURNAL) as db:
            approval = _record_approval(db, proposal, approval)
            campaign = read_campaign(db, proposal.plan.run_id)
            view = compare(proposal.plan, campaign, db, budget=proposal.budget)
            admit(db, proposal.plan, campaign, view, clock.now(), fault, drafting=True)
            campaign = read_campaign(db, proposal.plan.run_id)
            attempts.recover(db, campaign, clock.now(), clock.jitter)
            work, completed = [], {}
            for job in campaign.jobs.values():
                if job.normal_limit != 1:
                    raise StudyError("draft jobs require one attempt per source")
                previous = attempts.latest(db, job.id)
                if previous is not None and previous["state"] == "finished":
                    prompt = proposal.prompts[job.cell.admission.coordinate.query_id]
                    completed[job.id] = _classify(db, job, prompt, proposal)
                    continue
                item = attempts.eligible(db, job)
                if item is not None:
                    verify_cell(job.cell, active=True)
                    work.append(item)
            placed = db.execute("SELECT count(*) FROM attempts WHERE dispatched_at IS NOT NULL").fetchone()[0]
            if placed + len(work) > proposal.scope["max_calls"]:
                raise StudyError("physical drafting call limit exceeded")
            stops = {}
            if work:
                terms = {entry["job_id"]: entry for entry in proposal.scope["inputs"]}
                for item in work:
                    current = snapshot(proposal.budget["catalog"], campaign.jobs[item.job_id].cell.request)
                    if current != terms[item.job_id]["price_snapshot"]:
                        raise StudyError("draft price changed after approval. Preview the current proposal")
                credentials = required_credentials({campaign.jobs[w.job_id].provider for w in work})
                Scheduler(db, directory, campaign, None, clock, fault, dispatch, stops.__setitem__, credentials,
                          journal_filename=DRAFT_JOURNAL).run(work)
            return _collect(db, proposal, campaign, approval, stops, completed)


def run(path, settings_path, template_path, approval_path, *, approve=False, approved_by=None, dispatch=None):
    proposal = propose(load_recipe(path), settings_path, template_path)
    if approve:
        approval_path = confirm(proposal, approved_by)
    elif approval_path is None:
        print(json.dumps(proposal.preview(), ensure_ascii=False, indent=2))
        return int(bool(proposal.issues))
    result = execute(proposal, approval_path, dispatch=dispatch)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    partial = any(entry["outcome"] != "captured" for entry in proposal.scope["entries"])
    return int(partial or any(o["status"] not in {"accepted", "empty"} for o in result["outcomes"]))
