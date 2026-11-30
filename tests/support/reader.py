from datetime import datetime, timedelta, timezone

import pyarrow as pa
import pyarrow.parquet as pq

from . import ROOT


APP = ROOT / "src/vectorprobe/app/streamlit_app"
START = datetime(2025, 1, 1, tzinfo=timezone.utc)
SOURCE_SCHEMA = pa.schema([(key, pa.string()) for key in ("run_id", "job_id", "attempt_id", "kind", "url")]
                          + [("rank", pa.int64())])


def cell(run="original", job="job", attempt="first", hour=0, **changes):
    row = dict(schema_version=4, study_id="sample", query_id="question", language="en",
               run_id=run, job_id=job, attempt_id=attempt, provider="openrouter",
               requested_model="sample/model", requested_route="sample/fp8", variant=None,
               search_requested=True, reasoning_requested=True, reasoning_condition="on", repetition_index=1,
               status="answered", scheduled_at=START, ended_at=START + timedelta(hours=hour),
               source_count=0, answer="A fixture answer.", listed_route_precision="fp8")
    return row | changes


def source(row, rank):
    return {key: row[key] for key in ("run_id", "job_id", "attempt_id")} | {
        "rank": rank, "kind": "cited", "url": f"https://example.org/{rank}"}


def write_pair(study, stem, rows, sources=()):
    path = study / "exports" / (stem + ".parquet")
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.Table.from_pylist(rows), path)
    companion = path.with_name(path.stem + ".sources.parquet")
    pq.write_table(pa.Table.from_pylist(list(sources), schema=SOURCE_SCHEMA), companion)
    return path, companion
