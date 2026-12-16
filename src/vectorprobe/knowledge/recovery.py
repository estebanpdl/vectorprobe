"""Recheck saved control failures without dispatch, campaign edits or answer reads."""

import json

from . import ledger
from .observations import received
from ..configuration.schema import StudyError
from ..evidence.evidence import received_error
from ..execution.campaign import locate, read_campaign
from ..execution.journal import check_directory, connect, encode
from ..execution.rejections import same_control
from ..planning.planner import digest


def _verified_errors(db, campaign):
    attempts = db.execute("""
        SELECT a.attempt_id, a.job_id, a.ordinal, a.active_revision, a.adapter, a.wire,
               a.observed_at, a.observation, e.accounting, e.cost_usd
        FROM attempts a JOIN exposures e ON e.attempt_id=a.attempt_id AND e.job_id=a.job_id
        WHERE a.state='finished' AND json_extract(a.outcome,'$.status')='received_error'
          AND json_extract(a.observation,'$.delivery')='received'
          AND json_extract(a.observation,'$.sdk_receipt.transport_mode')='direct'
        ORDER BY a.rowid""")
    for attempt in attempts:
        job = campaign.jobs[attempt["job_id"]]
        identity = digest("attempt", {"job_id": job.id, "ordinal": attempt["ordinal"]})
        if (attempt["attempt_id"] != identity or attempt["active_revision"] != job.active_revision
                or attempt["wire"] != encode(job.cell.request["wire"])):
            raise StudyError("Recorded attempt differs from the saved request")
        control = campaign.rejections.controls.get(identity)
        if not control:
            continue
        receipt = json.loads(attempt["observation"])
        status, grpc = receipt.get("http_status"), receipt.get("grpc_status")
        # A legacy error body on its own cannot distinguish a bad request from an overload.
        if status is None and not (job.provider == "xai" and grpc == "INVALID_ARGUMENT"):
            continue
        outcome = received_error(job.provider, status, receipt["body"], grpc_status=grpc,
                                 search_requested=job.cell.request["web_search"])
        row = received(campaign.manifest["study_id"], job, attempt, receipt, outcome,
                       json.loads(attempt["accounting"] or "{}"), attempt["cost_usd"])
        # Require agreement between the saved outcome and a fresh reading of the receipt.
        if row and (row["control"] == control or same_control(job.cell.request, row["control"], control)):
            yield row, job.cell.request


def recover_controls(locator):
    directory, expected = locate(locator)
    check_directory(directory, required=True)
    try:
        with connect(directory, readonly=True) as db:
            campaign = read_campaign(db, expected)
            if campaign.manifest.get("transport_mode") != "direct":
                raise StudyError("Control recovery requires an admitted direct campaign")
            records = list(_verified_errors(db, campaign))
    except StudyError:
        raise
    except (KeyError, TypeError, ValueError, OverflowError, AttributeError) as exc:
        raise StudyError("Invalid campaign receipt for control recovery") from exc
    return dict(campaign=campaign.manifest["run_id"], verified=len(records), recovered=ledger.merge_recovered(records))
