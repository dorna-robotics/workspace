"""The Run tab's Workflow view: the project's workflow in a few lines.

workflow.md at the project root, a short plain description of what the run
does, written by Dorna AI in the same turn as each change it makes to the
workflow (actions.py or the actions/ package, phases). It is ``stale`` when
those files changed after it was written (a change made by hand): the view
says so and offers to have it written again.

    describe(project_dir) → {text, written, stale}
"""
from pathlib import Path

FILE = "workflow.md"


def _workflow_files(proj):
    proj = Path(proj)
    files = [proj / "actions.py", proj / "phases.py"]
    pkg = proj / "actions"
    if pkg.is_dir():
        files += sorted(pkg.rglob("*.py"))
    return [f for f in files if f.is_file()]


def describe(proj):
    f = Path(proj) / FILE
    try:
        text, written = f.read_text(), f.stat().st_mtime
    except OSError:
        text, written = "", None
    newest = max((x.stat().st_mtime for x in _workflow_files(proj)), default=None)
    return {"text": text, "written": written,
            "stale": bool(written and newest and newest > written + 1)}
