import json
from pathlib import Path
from zipfile import ZipFile

from vectorprobe.execution.campaign import locate
from vectorprobe.execution.journal import writer_lock
from . import FIXTURE_ROOT


def silent(*args):
    pass


class Interrupted(RuntimeError):
    pass


def interrupt(at):
    def check(point):
        if point == at:
            raise Interrupted(at)
    return check


def records(directory, name="results.jsonl"):
    return [json.loads(line) for line in (directory / name).read_text("utf-8").splitlines()]


def image(directory):
    # A read-only WAL snapshot can create a shared-memory index and an empty log.
    # Compare the database, every nonempty WAL, and all published files byte for byte.
    files = {p.name: p.read_bytes() for p in directory.iterdir() if p.is_file() and p.name != "journal.sqlite-shm"}
    if files.get("journal.sqlite-wal") == b"":
        del files["journal.sqlite-wal"]
    return files


class TestClock:
    def __init__(self):
        self.t = 1000.0
        self.sleeps = []

    def now(self):
        return self.t

    monotonic = now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.t += seconds

    def jitter(self, low, high):
        return high


def original_records(db):
    tables = []
    for table, derived in (("attempts", {"outcome"}), ("exposures", {"state", "cost_usd", "accounting"}),
                           ("jobs", set()), ("revisions", set()), ("cooldowns", set())):
        columns = [r["name"] for r in db.execute(f"PRAGMA table_info({table})") if r["name"] not in derived]
        tables.append(list(map(tuple, db.execute(f"SELECT {','.join(columns)} FROM {table} ORDER BY rowid"))))
    return tables


FIXTURES = FIXTURE_ROOT / "campaigns"


def unpack_campaign(name, root):
    with ZipFile(FIXTURES / (name + ".zip")) as archive:
        study = Path(archive.extract("study.toml", root))
        directory, _ = locate(study)
        if name == "pre-journal":
            archive.extractall(root)
        else:
            # The ZIP has no filesystem ACLs. Create the campaign as the CLI does.
            with writer_lock(directory):
                archive.extractall(root)
    return study, directory
