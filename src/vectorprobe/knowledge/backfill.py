"""Reconcile a caller-selected set of saved campaigns in one offline batch."""

from collections import Counter
from dataclasses import dataclass, field

from ..configuration.schema import StudyError
from ..execution.campaign import locate
from . import ledger
from .journals import read_journal


NOTICE = ("Older deletions without exclusion records cannot be distinguished from missing history. "
          "Supply --exclude-attempt ID for each known deletion before applying.")


@dataclass
class _Campaign:
    cells: dict = field(default_factory=dict)
    attempts: dict = field(default_factory=dict)
    conflicts: set = field(default_factory=set)

    def include(self, cells, attempts):
        self.cells.update(cells)
        for identity, evidence in attempts.items():
            prior = self.attempts.setdefault(identity, evidence)
            if prior != evidence:
                self.conflicts.add(identity)
                if isinstance(prior, str):
                    self.attempts[identity] = evidence


def _collect(paths):
    inputs, directories, campaigns = [], {}, {}
    for path in paths:
        directory, expected = locate(path)
        directory = directory.resolve(strict=True)
        if directory not in directories:
            run_id, version, cells, attempts = read_journal(directory, expected)
            campaigns.setdefault(run_id, _Campaign()).include(cells, attempts)
            directories[directory] = run_id, version
        run_id, version = directories[directory]
        if expected is not None and expected != run_id:
            raise StudyError("Campaign identity does not match its locator")
        inputs.append(dict(path=str(path), campaign=run_id, format=version))
    return inputs, campaigns


def _counts(campaigns, decisions, applied):
    providers, dispositions, charges, answers, status = (Counter() for _ in range(5))
    for campaign in campaigns:
        for identity, evidence in campaign.attempts.items():
            if isinstance(evidence, str):
                status[decisions.get(identity, evidence)] += 1
                continue
            row, _ = evidence
            attempt = row["attempt"]
            providers[row["provider"]] += 1
            dispositions[attempt["outcome"]] += 1
            charges[attempt["charge_kind"]] += 1
            if attempt["outcome"] == "answered":
                answers[attempt["charge_kind"]] += 1
            status[decisions[identity]] += 1
    return dict(dispatches=providers.total(), providers=dict(providers), dispositions=dict(dispositions),
                charge_kinds=dict(charges), answer_charge_kinds=dict(answers),
                skipped={key: status[key] for key in ("prepared", "fixture")},
                exclusions={key: status[key] for key in ("forgotten", "explicit")},
                conflicts=status["conflict"], accepted=status["add"] + status["upgrade"] + status["existing"],
                existing=status["existing"], would_add=status["add"], would_upgrade=status["upgrade"],
                added=status["add"] if applied else 0, upgraded=status["upgrade"] if applied else 0)


def backfill(paths, *, dry_run=False, excluded=()):
    inputs, campaigns = _collect(paths)
    records = [value for campaign in campaigns.values() for value in campaign.attempts.values()
               if not isinstance(value, str)]
    conflicts = set().union(*(campaign.conflicts for campaign in campaigns.values()))
    decisions, new_rules = ledger.backfill(records, conflicts, excluded, dry_run=dry_run)
    applied = not dry_run and "conflict" not in decisions.values()
    details = [dict(campaign=run_id, cells=len(campaign.cells), query_ids=len(set(campaign.cells.values())),
                    **_counts([campaign], decisions, applied)) for run_id, campaign in campaigns.items()]
    return dict(inputs=inputs, campaigns=details, dry_run=dry_run, applied=applied,
                notice=NOTICE if dry_run else None, new_exclusions=new_rules if applied else 0,
                would_exclude_ids=new_rules, **_counts(campaigns.values(), decisions, applied))


def lines(report):
    def counts(values):
        return ", ".join(f"{key} {value}" for key, value in sorted(values.items())) or "none"

    result = [("Input", f"{item['path']} (format {item['format']}, {item['campaign']})")
              for item in report["inputs"]]
    for item in report["campaigns"]:
        result.append(("Campaign", f"{item['campaign']}  {item['cells']} cells, "
                                   f"{item['dispatches']} dispatches, {item['accepted']} accepted, "
                                   f"{item['conflicts']} conflicts"))
    result.extend([("Direct dispatches", report["dispatches"]), ("Providers", counts(report["providers"])),
                   ("Dispositions", counts(report["dispositions"])), ("Charge kinds", counts(report["charge_kinds"])),
                   ("Answer charges", counts(report["answer_charge_kinds"])), ("Skipped", counts(report["skipped"])),
                   ("Excluded", counts(report["exclusions"])), ("Accepted", report["accepted"]),
                   ("Existing", report["existing"]), ("Conflicts", report["conflicts"])])
    if report["applied"]:
        result.extend([("Added", report["added"]), ("Upgraded", report["upgraded"]),
                       ("New exclusions", report["new_exclusions"])])
    else:
        result.extend([("Would add", report["would_add"]), ("Would upgrade", report["would_upgrade"]),
                       ("New exclusions planned", report["would_exclude_ids"]), ("Store", "Unchanged")])
    if report["notice"]:
        result.append(("Note", report["notice"]))
    return result
