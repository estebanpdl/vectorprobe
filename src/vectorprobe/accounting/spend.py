"""Track settled charges and outstanding reservations under the campaign writer lock."""

from dataclasses import dataclass
from decimal import Decimal
import json

from ..execution.journal import FINISHED_SDK_FIXTURE, encode
from .pricing import load_catalog, money, quote, snapshot, total_usd, usd
from .model_prices import with_overrides
from ..configuration.schema import StudyError


@dataclass
class Balance:
    settled: Decimal = Decimal(0)
    reserved: Decimal = Decimal(0)
    unknown: int = 0
    known_unsettled: Decimal = Decimal(0)

    @property
    def known_subtotal(self):
        return total_usd((self.settled, self.known_unsettled))


def _open_amounts(row):
    reservation = money(row["reservation_usd"]) if "reservation_usd" in row.keys() else None
    details = json.loads(row["accounting"]) if "accounting" in row.keys() and row["accounting"] else {}
    receipt_bound = money(details.get("retry_exposure_upper_usd"))
    if receipt_bound is not None:
        reservation = receipt_bound
    known = money(details.get("known_subtotal_usd")) or Decimal(0)
    upper = None if reservation is None or details.get("unbounded_exposure") else max(known, reservation)
    return upper, known


def outstanding(db, job_id=None):
    query = """SELECT job_id,attempt_id,state,cost_usd,reservation_usd,accounting FROM exposures
               WHERE state IN ('reserved','unresolved','unpriced')"""
    params = ()
    if job_id is not None:
        query += " AND job_id=?"
        params = (job_id,)
    records = []
    for row in db.execute(query + " ORDER BY rowid", params):
        upper, _ = _open_amounts(row)
        records.append({k: row[k] for k in row.keys() if k != "accounting"} | {"upper_usd": usd(upper)})
    return records


def balance(db, excluding=None):
    result = Balance()
    if db is None:
        return result
    columns = "attempt_id, state, cost_usd"
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version >= 2:
        columns += ", reservation_usd, accounting"
    # A read-only preview can see an older journal before its first writer upgrades it.
    where = ""
    if version < 3:
        saved = db.execute("""SELECT json_extract(manifest,'$.transport_mode') FROM revisions
                              ORDER BY revision DESC LIMIT 1""").fetchone()
        if saved and saved[0] == "fake":
            return result
        where = f" WHERE NOT {FINISHED_SDK_FIXTURE}"
    for row in db.execute(f"SELECT {columns} FROM exposures{where}"):
        if excluding is not None and row["attempt_id"] == excluding:
            continue
        if row["state"] in ("settled", "uncharged"):
            amount = money(row["cost_usd"])
            if amount is None:
                result.unknown += 1
            else:
                result.settled = total_usd((result.settled, amount))
        else:
            amount, known = _open_amounts(row)
            result.known_unsettled = total_usd((result.known_unsettled, known))
            if amount is None:
                result.unknown += 1
            else:
                result.reserved = total_usd((result.reserved, amount))
    return result


def proposed_budget(plan, previous):
    budget = dict(previous)
    settings = plan.study.budget
    if settings.max_usd is not None:
        cap = None if settings.max_usd == "unlimited" else settings.max_usd
        if "max_usd" not in budget or cap != budget["max_usd"] or "cap_origin" in budget:
            budget["cap_origin"] = "explicit TOML"
        budget["max_usd"] = cap
    elif not previous:
        budget["cap_origin"] = "omitted, uncapped"
    if settings.price_catalog is not None:
        budget["price_catalog"] = str(settings.price_catalog)
        budget["catalog"] = load_catalog(settings.price_catalog)
    elif "catalog" not in budget:
        budget["catalog"] = load_catalog(budget.get("price_catalog"))
    if any(target.price for target in plan.study.targets):
        overrides = ((t.provider, t.model, t.price) for t in plan.study.targets if t.price)
        budget["catalog"] = with_overrides(budget["catalog"], overrides)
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


def reserve(db, job, work, attempt_id, budget, revision, mode):
    fixture = mode == "fake"
    state = "uncharged" if fixture else "reserved"
    existing = None
    if work.prepared_id is not None:
        existing = db.execute("SELECT * FROM exposures WHERE attempt_id=?", (attempt_id,)).fetchone()
        if existing is None or existing["state"] != state:
            raise StudyError("Prepared attempt has no active reservation")
    if existing is not None and existing["price_snapshot"] is not None:
        if not fixture:
            check_cap(db, budget.get("max_usd"), money(existing["reservation_usd"]), excluding=attempt_id)
        return
    prices = snapshot(budget["catalog"], job.cell.request)
    upper = Decimal(0)
    if not fixture:
        estimate = quote(job.cell.request, prices)
        if budget.get("max_usd") is not None and estimate.limits:
            raise CapStop(", ".join(estimate.limits))
        upper = estimate.bound
        check_cap(db, budget.get("max_usd"), upper, excluding=attempt_id)
    values = (usd(upper), encode(prices), revision, attempt_id)
    if existing is None:
        db.execute("""INSERT INTO exposures(reservation_usd,price_snapshot,pricing_revision,attempt_id,
                      job_id,state,cost_usd,accounting) VALUES (?,?,?,?,?,?,?,?)""",
                   (*values, job.id, state, "0" if fixture else None, encode({"kind": "fixture"}) if fixture else None))
    else:
        # A legacy prepared attempt never crossed the dispatch marker and can still be priced.
        db.execute("""UPDATE exposures SET reservation_usd=?,price_snapshot=?,pricing_revision=?
                      WHERE attempt_id=?""", values)
