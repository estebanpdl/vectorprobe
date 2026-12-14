"""Connect blueprint operations to the terminal and JSON interfaces."""

import sys

from ..cli_output import json_text, progress
from ..configuration.schema import StudyError
from . import output
from .approval import confirm
from .draft_plan import propose
from .draft_run import execute
from .jobs import capture_job, draft_inputs, replay_job
from .prompt_template import load_template
from .recipe import load_recipe


def _draft(args, recipe, dispatch):
    proposal = propose(recipe, args.draft, args.template)
    approval = args.approval
    if args.approve:
        approval = confirm(proposal, args.approved_by, as_json=args.json)
    elif approval is None:
        if args.json:
            print(json_text(proposal.preview()))
        else:
            output.show_proposal(proposal)
        return int(bool(proposal.issues))

    report = None if args.json else output.call_progress(proposal)
    result = execute(proposal, approval, dispatch=dispatch, on_call=report)
    if args.json:
        print(json_text(result))
    else:
        output.show_result(proposal, result, approval)
    partial = any(entry["outcome"] != "captured" for entry in proposal.scope["entries"])
    return int(partial or any(o["status"] not in {"accepted", "empty"} for o in result["outcomes"]))


def run(args, *, dispatch=None):
    if args.approved_by is not None and not args.approve:
        raise StudyError("--approved-by requires --approve")
    if args.draft is not None:
        return _draft(args, load_recipe(args.input), dispatch)
    if args.approval is not None or args.approve:
        raise StudyError("--approve and --approval require --draft SETTINGS")
    if args.capture_only and args.template is not None:
        raise StudyError("--template applies to a local preview or to --saved-snapshots")
    recipe = load_recipe(args.input)
    extra = {}
    if args.capture_only:
        total = len(set(recipe.urls))

        def report(index, url, outcome):
            progress("Page", index, total, output.status_text(outcome), url)

        manifest = capture_job(recipe, on_page=None if args.json else report)
        if not args.json:
            print(file=sys.stderr)
    elif args.saved_snapshots:
        if args.template is None:
            manifest = replay_job(recipe)
        else:
            template = load_template(args.template)
            manifest, prompts = draft_inputs(recipe, template)
            extra = dict(draft_template=template.identity(), draft_inputs=[prompt.preview() for prompt in prompts])
    else:
        template = load_template(args.template)
        preview = dict(**recipe.preview(), draft_template=dict(**template.identity(), system=template.system,
                                                               message=template.message))
        if args.json:
            print(json_text(preview))
        else:
            output.show_recipe(recipe, preview)
        return 0

    result = dict(job=recipe.job, directory=str(recipe.directory), entries=manifest["entries"], **extra)
    if args.json:
        print(json_text(result))
    else:
        output.show_pages(recipe, result, saved=args.saved_snapshots)
    return int(any(entry["outcome"] != "captured" for entry in manifest["entries"]))
