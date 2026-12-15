"""Human and machine output for local records, credentials and model metadata."""

from .auth.commands import manage
from .auth.schema import AuthError
from .cli_output import balance_rows, display_path, json_text, progress, save_summary, summary
from .configuration.schema import StudyError
from .configuration.study import load_study
from .preflight import balance_record


def _show(args, report, title, rows, attention=(), files=()):
    if args.json:
        print(json_text(report))
    else:
        summary(title, rows, attention, files)


def _credential(args, report):
    status = manage(args.action, args.provider)
    report.update(action=args.action, provider=args.provider, status=status)
    labels = {"store": "saved locally", "missing": "missing", "absent": "already absent",
              "removed": "removed", "saved": "saved locally"}
    attention = [("Next", f"vectorprobe auth set {args.provider}")] if status == "missing" else []
    _show(args, report, f"Credential {args.action} | {args.provider}", [("Key", labels[status])], attention)


def _refresh(args, report):
    from .providers.openrouter.catalog import public_json, refresh

    path, data = refresh(args.study, fetch=public_json, progress=None if args.json else progress)
    refreshed = [model for model in data["models"].values() if model["retrieved_at"] == data["retrieved_at"]]
    endpoints = sum(len(model["endpoints"]) for model in refreshed)
    skipped = data["skipped_models"]
    report.update(models=len(refreshed), endpoints=endpoints, retrieved_at=data["retrieved_at"],
                  file=str(path) if path else None, skipped=len(skipped), skipped_models=skipped)
    if not args.json:
        print()
    rows = [("Models", report["models"]), ("Endpoints", endpoints)]
    if path:
        rows.append(("Retrieved", data["retrieved_at"]))
    sample = ", ".join(skipped[:10])
    if len(skipped) > 10:
        sample += f", … {len(skipped) - 10} more, use --json for all IDs"
    attention = [("Skipped", f"{len(skipped)} ({sample})")] if skipped else []
    files = [("Snapshot", display_path(path) if path else "No update. All selected models failed.")]
    _show(args, report, "OpenRouter catalog", rows, attention, files)
    return 0 if path else 1


def _export(args, report):
    from .reporting.exports import export_tables, sources_path

    rows, sources = export_tables(args.campaign, args.output, latest_schema=args.latest_schema)
    companion = sources_path(args.output)
    report.update(rows=rows, sources=sources, files=dict(cells=str(args.output), sources=str(companion)))
    _show(args, report, f"Export | {args.output.suffix[1:].upper()}",
          [("Rows", rows), ("Source rows", sources)],
          files=[("Cells", display_path(args.output)), ("Sources", display_path(companion))])


def _campaign(args, report):
    if args.command == "reconcile":
        from .accounting.reconcile import reconcile

        directory, changed, current = reconcile(args.campaign, billing_evidence=args.billing_evidence)
        report.update(changed_attempts=changed, balance=balance_record(current))
        title = "Receipt reconciliation"
        rows = [("Changed attempts", changed), *balance_rows(report["balance"])]
    else:
        from .reporting.exports import reproject_with_directory

        directory, counts = reproject_with_directory(args.campaign)
        report.update(cells=sum(counts.values()), counts=dict(sorted(counts.items())))
        title = "Campaign projections"
        rows = [("Cells", report["cells"])]
    records = ("results.jsonl", "attempts.jsonl", "study.snapshot.json")
    report.update(run_id=directory.name, directory=str(directory),
                  files={name: str(directory / name) for name in records})
    _show(args, report, title, rows, files=[("Directory", display_path(directory)), ("Records", ", ".join(records))])


def _template(args, report):
    from .manual.tabular import write_template

    study = load_study(args.study)
    count = write_template(study, args.file)
    folder = study.source_path.parent / "ev"
    report.update(study_id=study.id, rows=count, file=str(args.file), evidence_directory=str(folder))
    _show(args, report, f"Manual template | {study.id}", [("Created", _quantity(count, "starter row"))],
          files=[("Template", display_path(args.file)), ("Evidence", display_path(folder))])


def _quantity(count, noun):
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def _observations(args, report):
    from .manual.publication import import_observations

    result = import_observations(args.study, args.file)
    revisions = [dict(source_row=r.source_row, observation_id=r.observation_id, revision_id=r.revision_id)
                 for r in result.revisions]
    attachments = sum(len(r.record["evidence_files"]) for r in result.revisions)
    directory = result.directory
    report.update(file=str(args.file), observations=len(revisions), attachments=attachments,
                  replay=result.replay, unavailable=result.unavailable, warnings=list(result.plan_warnings),
                  revisions=revisions, run_id=directory.name if directory else None,
                  journal=str(directory / "journal.sqlite") if directory else None)
    if directory is None:
        _show(args, report, "Manual import", [("Ready", "0 observations")],
              [("Next", "Fill in the observation rows before importing.")], [("Input", display_path(args.file))])
        return
    if args.json:
        print(json_text(report))
        return

    action = "Already imported" if result.replay else "Published"
    rows = [(action, _quantity(len(revisions), "observation")), ("Verified", _quantity(attachments, "attachment"))]
    attention = []
    if result.unavailable:
        attention.append(("Unavailable", _quantity(result.unavailable, "retained attachment")))
    attention.extend(("Warning", warning) for warning in result.plan_warnings[:5])
    if len(result.plan_warnings) > 5:
        attention.append(("Warnings", f"{len(result.plan_warnings) - 5} more plan deviations."))
    files = [("Directory", display_path(directory)), ("Journal", "journal.sqlite")]
    try:
        save_summary(directory / "import.summary.json", report)
    except (AuthError, StudyError, OSError) as exc:
        attention.append(("Warning", f"Journal saved. Could not write import.summary.json ({exc})."))
    else:
        files.append(("Revision IDs", "import.summary.json"))
    summary("Manual import", rows, attention, files)


def run(args):
    report = dict(version=1, command=args.command)
    if args.command == "manual":
        report["action"] = args.action
        if args.action == "template":
            _template(args, report)
        else:
            _observations(args, report)
    elif args.command == "auth":
        _credential(args, report)
    elif args.command == "refresh-models":
        return _refresh(args, report)
    elif args.command == "export":
        _export(args, report)
    else:
        _campaign(args, report)
    return 0
