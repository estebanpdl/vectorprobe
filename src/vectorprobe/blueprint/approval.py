"""Preview and authorize one exact drafting job in a terminal."""

import getpass
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from ..auth import protection
from ..configuration.schema import StudyError, text
from ..execution.journal import writer_lock
from ..terminal import is_terminal
from .draft_plan import check_approval
from .jobs import _write


def _save(proposal, signer):
    directory = proposal.directory
    path = directory / "approval.toml"
    with writer_lock(directory):
        if protection.inspect_path(path) is not None:
            protection.check_private(path)
            if check_approval(path, proposal)["approved_by"] != signer:
                raise StudyError(f"Another reviewer approved this job. To recover it use --approval {path}")
            return path
        # JSON string escapes are also valid TOML basic-string escapes.
        name = json.dumps(signer, ensure_ascii=False).replace("\x7f", "\\u007f")
        body = f'version = 1\napproved_by = {name}\napproved_job_sha256 = "{proposal.identity}"\n'
        with TemporaryDirectory(dir=directory, prefix=".approve-") as staging:
            staged = Path(staging) / path.name
            _write(staged, body.encode("utf-8"))
            check_approval(staged, proposal)
            staged.rename(path)
        protection.sync_directory(directory)
    return path


def confirm(proposal, approved_by):
    if not is_terminal(sys.stdin) or not is_terminal(sys.stdout):
        raise StudyError("--approve requires an interactive terminal. Use --approval FILE for scripted runs")
    print(json.dumps(proposal.preview(), ensure_ascii=False, indent=2), flush=True)
    if proposal.issues:
        raise StudyError("draft preflight: " + ", ".join(proposal.issues))
    signer = text(getpass.getuser() if approved_by is None else approved_by, "--approved-by")
    scope = proposal.scope
    print("\nSources to send")
    by_snapshot = {entry["snapshot_id"]: entry["named_url"] for entry in scope["entries"]}
    for item in scope["inputs"]:
        url = json.dumps(by_snapshot[item["snapshot_id"]], ensure_ascii=False)
        print(f"  {url} | {item['source_characters']} characters | {', '.join(item['languages'])}")
    model = json.dumps(f"{scope['provider']}/{scope['model']}", ensure_ascii=False)
    print(f"Model {model} | {scope['planned_calls']} calls | limit {scope['max_calls']}")
    print(f"USD estimate {scope['expected_usd'] or 'unknown'} | worst case {scope['upper_usd'] or 'unknown'}"
          f" | {'uncapped' if scope['max_usd'] is None else 'cap ' + scope['max_usd']}")
    print(f"Job SHA-256 {proposal.identity}")
    try:
        answer = input(f"Type yes to approve as {json.dumps(signer, ensure_ascii=False)} and send this job: ")
    except EOFError:
        answer = ""
    if answer != "yes":
        raise StudyError("Drafting cancelled. No approval was written")
    path = _save(proposal, signer)
    print(f"Approval file {path}", flush=True)
    return path
