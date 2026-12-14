"""Preview and authorize one exact drafting job in a terminal."""

import getpass
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from ..auth import protection
from ..cli_output import display_path, one_line
from ..configuration.schema import StudyError, text
from ..execution.journal import writer_lock
from ..terminal import is_terminal
from .draft_plan import check_approval
from .jobs import _write
from .output import show_proposal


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


def confirm(proposal, approved_by, *, as_json=False):
    if not is_terminal(sys.stdin) or not is_terminal(sys.stdout) or (as_json and not is_terminal(sys.stderr)):
        raise StudyError("--approve requires an interactive terminal. Use --approval FILE for scripted runs")
    stream = sys.stderr if as_json else sys.stdout
    show_proposal(proposal, interactive=True, file=stream)
    if proposal.issues:
        raise StudyError("draft preflight: " + ", ".join(proposal.issues))
    signer = text(getpass.getuser() if approved_by is None else approved_by, "--approved-by")
    prompt = f"\nType yes to approve as {json.dumps(signer, ensure_ascii=False)} and send this job: "
    try:
        if as_json:
            print(prompt, file=stream, end="", flush=True)
            answer = input()
        else:
            answer = input(prompt)
    except EOFError:
        answer = ""
    if answer != "yes":
        raise StudyError("Drafting cancelled. No approval was written")
    path = _save(proposal, signer)
    print(f"\nApproval file {one_line(display_path(path))}\n", file=stream, flush=True)
    return path
