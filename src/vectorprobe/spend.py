"""Track settled charges and outstanding reservations under the campaign writer lock."""

from dataclasses import dataclass
from decimal import Decimal
import json

from .journal import encode
from .pricing import load_catalog, money, quote, snapshot, total_usd, usd
from .schema import StudyError


@dataclass
class Balance:
    settled: Decimal = Decimal(0)
    reserved: Decimal = Decimal(0)
    unknown: int = 0


def held_bound(row):
    amount = money(row["reservation_usd"]) if "reservation_usd" in row.keys() else None
    if amount is not None and "accounting" in row.keys() and row["accounting"]:
        details = json.loads(row["accounting"])
        if details.get("unbounded_exposure"):
            return None
        subtotal = money(details.get("known_subtotal_usd"))
        if subtotal is not None:
            amount = max(subtotal, amount)
    return amount


def outstanding(db, job_id=None):
    query = """SELECT job_id,attempt_id,state,cost_usd,reservation_usd,accounting FROM exposures
               WHERE state IN ('reserved','unresolved','unpriced')"""
    params = ()
    if job_id is not None:
        query += " AND job_id=?"
        params = (job_id,)
    records = []
    for row in db.execute(query + " ORDER BY rowid", params):
        records.append({k: row[k] for k in row.keys() if k != "accounting"} | {"upper_usd": usd(held_bound(row))})
    return records


def balance(db, excluding=None):
    result = Balance()
    if db is None:
        return result
    columns = "attempt_id, state, cost_usd"
    if db.execute("PRAGMA user_version").fetchone()[0] >= 2:
        columns += ", reservation_usd, accounting"
    for row in db.execute(f"SELECT {columns} FROM exposures"):
        if excluding is not None and row["attempt_id"] == excluding:
            continue
        if row["state"] in ("settled", "uncharged"):
            amount = money(row["cost_usd"])
            if amount is None:
                result.unknown += 1
            else:
                result.settled = total_usd((result.settled, amount))
        else:
            amount = held_bound(row)
            if amount is None:
                result.unknown += 1
            else:
                result.reserved = total_usd((result.reserved, amount))
    return result


def proposed_budget(plan, previous):
    budget = dict(previous)
    settings = plan.study.budget
    if settings.max_usd is not None:
        budget["max_usd"] = None if settings.max_usd == "unlimited" else settings.max_usd
    if settings.price_catalog is not None:
        budget["price_catalog"] = str(settings.price_catalog)
        budget["catalog"] = load_catalog(settings.price_catalog)
    elif "catalog" not in budget:
        budget["catalog"] = load_catalog(budget.get("price_catalog"))
    return budget


class CapStop(Exception):
    """This attempt cannot be admitted under the saved ceiling."""


def check_cap(db, cap, upper, *, excluding=None):
    if cap is None:
        return
    if upper is None:
        raise CapStop("the attempt has no priced upper bound")
    current = balance(db, excluding)
    if current.unknown:
        raise CapStop(f"{current.unknown} earlier exposure(s) have no upper bound")
    if total_usd((current.settled, current.reserved, upper)) > Decimal(cap):
        raise CapStop(f"settled {usd(current.settled)} + outstanding {usd(current.reserved)} "
                      f"+ attempt {usd(upper)} exceeds USD {cap}")


def reserve(db, job, work, attempt_id, budget, revision):
    existing = None
    if work.prepared_id is not None:
        existing = db.execute("SELECT * FROM exposures WHERE attempt_id=?", (attempt_id,)).fetchone()
        if existing is None or existing["state"] != "reserved":
            raise StudyError("Prepared attempt has no active reservation")
    if existing is not None and existing["price_snapshot"] is not None:
        check_cap(db, budget.get("max_usd"), money(existing["reservation_usd"]), excluding=attempt_id)
        return
    prices = snapshot(budget["catalog"], job.cell.request)
    estimate = quote(job.cell.request, prices)
    if budget.get("max_usd") is not None and estimate.limits:
        raise CapStop(", ".join(estimate.limits))
    check_cap(db, budget.get("max_usd"), estimate.bound, excluding=attempt_id)
    values = (usd(estimate.bound), encode(prices), revision, attempt_id)
    if existing is None:
        db.execute("""INSERT INTO exposures(reservation_usd,price_snapshot,pricing_revision,attempt_id,job_id,state)
                      VALUES (?,?,?,?,?,'reserved')""", (*values, job.id))
    else:
        # A legacy prepared attempt never crossed the dispatch marker and can still be priced.
        db.execute("""UPDATE exposures SET reservation_usd=?,price_snapshot=?,pricing_revision=?
                      WHERE attempt_id=?""", values)
