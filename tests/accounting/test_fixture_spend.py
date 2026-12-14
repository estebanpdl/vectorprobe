from contextlib import redirect_stdout
import io
import json
from unittest.mock import Mock, patch

from vectorprobe.execution.adapter import TransportReceipt, fake_transport
from vectorprobe.cli import main
from vectorprobe.execution.journal import FORMAT, connect
from vectorprobe.planning.planner import compile_plan
from vectorprobe.execution.runner import publish
from vectorprobe.accounting.spend import Balance, balance, outstanding
from tests.support import BASE, ROW, StudyCase
from tests.support.campaigns import Interrupted, image, records, silent


class FixtureSpendTests(StudyCase):
    def setUp(self):
        super().setUp()
        self.resolve = self.enterContext(patch("vectorprobe.auth.store.CredentialStore.read",
                                               side_effect=AssertionError("offline credential lookup")))

    def cli(self, verb, transport, *args):
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(main([verb, str(self.path), *args], transport=transport), 0)
        return output.getvalue()

    def assert_fixture_rows(self, directory, count):
        attempts = records(directory, "attempts.jsonl")
        self.assertEqual(len(attempts), count)
        for row in attempts + records(directory):
            self.assertEqual((row["transport_mode"], row["search"]["scope"], row["cost_kind"], row["cost_usd"]),
                             ("fake", "offline", "fixture", "0"))
        self.assertTrue(all((a["exposure"], a["reservation_usd"]) == ("uncharged", "0") for a in attempts))
        self.assertTrue(all(row["outstanding_exposure"] == [] for row in records(directory)))
        self.resolve.assert_not_called()

    def test_fixture_calls_have_zero_exposure_during_dispatch_and_after_rebuild(self):
        cfg = BASE + ROW + '[defaults.generation]\nmax_output_tokens=128\n[budget]\nmax_usd="1"\n'
        plan = compile_plan(self.study(cfg))
        directory = plan.study.output / plan.run_id
        def respond(wire):
            with connect(directory, readonly=True) as db:
                self.assertEqual((balance(db), outstanding(db)), (Balance(), []))
                self.assertTrue(all(tuple(row) == ("uncharged", "0", "0", "fixture") for row in db.execute(
                    """SELECT state,cost_usd,reservation_usd,json_extract(accounting,'$.kind') FROM exposures""")))
            return TransportReceipt(fake_transport(wire),
                                    reported_charge={"currency": "USD", "amount": "2", "source": "synthetic receipt"})
        send = Mock(side_effect=respond)
        output = self.cli("run", send, "--runs", "3")
        self.assertRegex(output, r"Fixture spend +USD 0")
        self.assertEqual(send.call_count, 3)
        self.assert_fixture_rows(directory, 3)
        before = records(directory)
        (directory / "results.jsonl").unlink()
        self.cli("resume", send)
        self.assertEqual(records(directory), before)
        self.assertEqual(send.call_count, 3)

    def test_unbounded_search_and_missing_prices_do_not_block_local_fixtures(self):
        catalog = self.root / "empty.json"
        catalog.write_text(json.dumps({"currency": "USD", "version": "empty", "entries": []}), encoding="utf-8")
        cfg = BASE + ROW + '[run]\nweb_search=[true]\n[budget]\nmax_usd="0.000001"\nprice_catalog="empty.json"\n'
        plan = compile_plan(self.study(cfg))
        send = Mock(side_effect=fake_transport)
        output = self.cli("run", send)
        self.assertIn("run.summary.json", output)
        data = json.loads((plan.study.output / plan.run_id / "run.summary.json").read_bytes())
        group, = data["pricing"]["selected"]["groups"]
        self.assertIn("missing input price", group["missing"])
        self.assertIn("search has no enforced invocation limit", group["limits"])
        self.assert_fixture_rows(plan.study.output / plan.run_id, 1)
        send.assert_called_once()

    def test_older_fixture_journals_preview_at_zero_and_recover_prepared_attempts(self):
        for version in (1, 2):
            with self.subTest(version=version):
                cfg = BASE + ROW + f'[run]\nkey="old-{version}"\nrepetitions=3\n[operations]\nmax_in_flight=1\n'
                plan = compile_plan(self.study(cfg))
                directory = plan.study.output / plan.run_id
                prepared = 0
                def interrupt_third(point):
                    nonlocal prepared
                    if point == "after_prepared":
                        prepared += 1
                        if prepared == 3:
                            raise Interrupted()
                with self.assertRaises(Interrupted):
                    publish(plan, fake_transport, silent, fault=interrupt_third)
                with connect(directory) as db, db:
                    ids = [r[0] for r in db.execute("SELECT attempt_id FROM attempts ORDER BY rowid")]
                    manifest = db.execute("SELECT manifest FROM revisions WHERE revision=1").fetchone()[0]
                    for attempt_id, state, cost in zip(ids, ("settled", "unpriced", "reserved"), ("2", None, None)):
                        db.execute("""UPDATE exposures SET state=?,cost_usd=?,reservation_usd='0.525096',
                                      accounting=NULL WHERE attempt_id=?""", (state, cost, attempt_id))
                    if version == 1:
                        for column in ("accounting", "pricing_revision", "price_snapshot", "reservation_usd"):
                            db.execute(f"ALTER TABLE exposures DROP COLUMN {column}")
                    db.execute(f"PRAGMA user_version={version}")
                self.write(cfg + '[budget]\nmax_usd="0.000001"\n')
                before = image(directory)
                send = Mock(side_effect=fake_transport)
                output = self.cli("estimate", send)
                self.assertRegex(output, r"Fixture spend +USD 0")
                report = plan.study.output / f"{plan.run_id[:16]}.estimate.summary.json"
                self.assertEqual(json.loads(report.read_bytes())["pricing"]["balance"],
                                 dict(settled_usd="0", known_subtotal_usd="0", outstanding_bounded_usd="0",
                                      outstanding_unbounded=0))
                self.assertEqual(image(directory), before)
                with connect(directory, readonly=True) as db:
                    self.assertEqual(balance(db), Balance())
                # A cap-only run can keep one unfinished job and therefore exit with status 1.
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(main(["run", str(self.path)], transport=send), 1)
                send.assert_not_called()
                self.cli("resume", send)
                send.assert_called_once()
                self.assert_fixture_rows(directory, 3)
                self.assertEqual([a["attempt_id"] for a in records(directory, "attempts.jsonl")], ids)
                with connect(directory, readonly=True) as db:
                    self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], FORMAT)
                    self.assertEqual(db.execute("SELECT manifest FROM revisions WHERE revision=1").fetchone()[0], manifest)
                    self.assertEqual((balance(db), outstanding(db)), (Balance(), []))
