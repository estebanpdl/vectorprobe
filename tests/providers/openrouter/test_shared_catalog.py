"""Cross-study catalog publication, permissions and immutable campaign provenance."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
from unittest.mock import Mock, call, patch
from urllib.error import HTTPError

from vectorprobe.auth import protection
from vectorprobe.auth.store import CredentialStore
from vectorprobe.cli import main
from vectorprobe.configuration.schema import StudyError
from vectorprobe.configuration.study import load_study
from vectorprobe.execution.adapter import fake_transport
from vectorprobe.execution.campaign import read_campaign
from vectorprobe.execution.journal import connect
from vectorprobe.execution.runner import publish, resume
from vectorprobe.knowledge.catalog import current_snapshot
from vectorprobe.planning.planner import compile_plan
from vectorprobe.providers.openrouter import catalog
from tests.support import BASE, ROW, STUDY_HEADER, StudyCase, forbid_provider_key_reads
from tests.support.campaigns import silent
from tests.support.blueprint_models import MODELS, write_draft_route
from tests.support.openrouter import MODEL, public_listing


OTHER = "example/another-model"
STUDY = STUDY_HEADER + ROW + f'[providers.openrouter]\nmodels=["{MODEL}"]\n'
INDEX = f"{catalog.ROOT}/models"


def listing_for(model):
    return json.loads(json.dumps(public_listing()).replace(MODEL, model))


def refresh(model):
    return catalog.refresh(models=[model], fetch=listing_for(model).__getitem__)


class SharedCatalogTests(StudyCase):
    def setUp(self):
        super().setUp()
        self.home = protection.home_path()
        self.directory = self.home / "knowledge" / "catalog"
        self.pointer = self.directory / "current"
        self.enterContext(patch.object(Path, "home", side_effect=AssertionError("real home access")))
        self.enterContext(patch.object(CredentialStore, "read", side_effect=AssertionError("credential read")))
        self.enterContext(forbid_provider_key_reads())

    def test_refresh_without_study_fetches_literal_text_models_once(self):
        data = public_listing()
        other = listing_for(OTHER)
        data.update({key: row for key, row in other.items() if key.endswith("/endpoints")})
        row = data[INDEX][0]
        data[INDEX].extend([*other[INDEX], row, {"id": "openrouter/auto"}, row | {"id": "example/a:online"},
                            row | {"id": "example/image", "architecture": {"input_modalities": ["text"],
                                                                           "output_modalities": ["image"]}}])
        with patch.object(catalog, "public_json", side_effect=data.__getitem__) as fetch, \
                redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
            self.assertEqual(main(["refresh-models", "--json"]), 0, err.getvalue())
        self.assertEqual(err.getvalue(), "")
        report = json.loads(out.getvalue())
        self.assertEqual((report["models"], report["endpoints"]), (2, 6))
        self.assertEqual([c.args[0] for c in fetch.call_args_list],
                         [INDEX, f"{catalog.ROOT}/endpoints/zdr", f"{INDEX}/{OTHER}/endpoints", f"{INDEX}/{MODEL}/endpoints"])
        path = Path(report["file"])
        self.assertEqual(path.parent, self.directory)
        self.assertRegex(path.name, r"^openrouter-\d{8}T\d{6}\.\d{6}Z\.json$")
        for directory in (self.home, self.directory.parent, self.directory):
            protection.check_private(directory, directory=True)
        for private in (path, self.pointer, self.directory / ".catalog.lock"):
            protection.check_private(private)
        self.assertFalse((self.home / "credentials.json").exists())
        self.assertFalse(list(self.root.iterdir()))

    def test_full_refresh_reports_failed_ids_and_keeps_prior_evidence(self):
        _, previous = refresh(MODEL)
        data = public_listing()
        good = listing_for(OTHER)
        data[INDEX].extend([*good[INDEX], {"id": "example/malformed"}])
        data[f"{INDEX}/{OTHER}/endpoints"] = good[f"{INDEX}/{OTHER}/endpoints"]
        failed = f"{INDEX}/{MODEL}/endpoints"

        def fetch(url):
            if url == failed:
                raise HTTPError(url, 429, "busy", {"Retry-After": "0"}, None)
            return data[url]

        with patch.object(catalog, "public_json", side_effect=fetch) as calls:
            for args in (["--json"], []):
                with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
                    self.assertEqual(main(["refresh-models", *args]), 0, err.getvalue())
                self.assertEqual(calls.call_args_list.count(call(failed)), 3)
                calls.reset_mock()
                if args:
                    report = json.loads(out.getvalue())
                    self.assertEqual((report["models"], report["skipped"]), (1, 2))
                    self.assertEqual(report["skipped_models"], ["example/malformed", MODEL])
                else:
                    self.assertIn(f"Skipped    2 (example/malformed, {MODEL})", out.getvalue())
                snapshot = current_snapshot().data
                self.assertEqual(snapshot["models"][MODEL], previous["models"][MODEL])
                self.assertIn(OTHER, snapshot["models"])

    def test_transient_retry_waits_and_targeted_failure_is_atomic(self):
        sleep = Mock()
        failures = [503, 429]
        data = public_listing()

        def fetch(url):
            if url.endswith("/endpoints") and failures:
                raise HTTPError(url, failures.pop(0), "busy", {"Retry-After": "4"}, None)
            return data[url]

        catalog.refresh(fetch=fetch, sleep=sleep)
        self.assertEqual(sleep.call_args_list, [call(4), call(4)])
        before = self.pointer.read_bytes()
        failures.extend([503] * 3)
        with self.assertRaisesRegex(StudyError, "503"):
            catalog.refresh(self.write(STUDY), fetch=fetch, sleep=sleep)
        self.assertEqual(self.pointer.read_bytes(), before)
        self.assertEqual(sleep.call_count, 4)
        failures.append(404)
        path, skipped = catalog.refresh(fetch=fetch, sleep=sleep)
        self.assertIsNone(path)
        self.assertEqual(skipped["skipped_models"], [MODEL])
        self.assertEqual(self.pointer.read_bytes(), before)
        self.assertEqual(sleep.call_count, 4)

    def test_empty_listing_survives_unrelated_updates_and_failed_reads_until_relisted(self):
        refresh(MODEL)
        data = public_listing()
        data[f"{INDEX}/{MODEL}/endpoints"]["endpoints"] = []
        with self.assertRaises(StudyError):
            catalog.refresh(models=[MODEL], fetch=data.__getitem__)
        self.assertIn(MODEL, current_snapshot().data["models"])
        path, updated = catalog.refresh(fetch=data.__getitem__)
        self.assertTrue(path.is_file())
        self.assertEqual(updated["skipped_models"], [])
        self.assertEqual(current_snapshot().data["models"], {})
        confirmed = {MODEL: updated["retrieved_at"]}
        self.assertEqual(current_snapshot().data["empty_models"], confirmed)
        refresh(OTHER)
        self.assertEqual(current_snapshot().data["empty_models"], confirmed)
        mixed = listing_for(OTHER)
        mixed[INDEX].extend(data[INDEX])
        catalog.refresh(fetch=mixed.__getitem__)
        self.assertEqual(current_snapshot().data["empty_models"], confirmed)
        catalog.refresh(fetch=listing_for(OTHER).__getitem__)
        self.assertEqual(current_snapshot().data["empty_models"], confirmed)
        refresh(MODEL)
        self.assertEqual(current_snapshot().data["empty_models"], {})
        self.assertIn(MODEL, current_snapshot().data["models"])

    def test_confirmed_empty_overrides_sidecar_and_bundled_only_for_covered_models(self):
        source = self.root / "bundle.toml"
        write_draft_route(source)
        bundled = catalog.sidecar(source)
        self.enterContext(patch.object(catalog, "BUNDLED", bundled))
        model = MODELS["openrouter"]
        data = listing_for(model)
        data[f"{INDEX}/{model}/endpoints"]["endpoints"] = []
        cfg = STUDY.replace(MODEL, model)
        study = self.study(cfg)
        for origin in ("bundled", "sidecar"):
            with self.subTest(source=origin), patch.object(protection, "home_path", return_value=self.home / origin):
                if origin == "sidecar":
                    catalog.sidecar(self.path).write_bytes(bundled.read_bytes())
                catalog.refresh(fetch=public_listing().__getitem__)
                uncovered = compile_plan(study).cells[0].request
                self.assertEqual(uncovered["gateway_catalog"]["origin"], origin)
                self.assertEqual(uncovered["route"], "orchard")
                catalog.refresh(fetch=data.__getitem__)
                fresh = compile_plan(study).cells[0].request
                self.assertEqual(fresh["gateway_catalog"], current_snapshot().reference())
                self.assertIsNone(fresh["route"])
                self.assertTrue(fresh["gateway_unlisted"])
                self.assertNotIn("gateway_endpoint", fresh)
                self.assertNotIn("gateway_pool", fresh)
                catalog.refresh(fetch=public_listing().__getitem__)
                omitted = compile_plan(study).cells[0].request
                self.assertEqual(omitted["gateway_catalog"], current_snapshot().reference())
                self.assertIsNone(omitted["route"])
                with self.assertRaises(catalog.RouteError):
                    compile_plan(self.study(cfg + f'[providers.openrouter.model_settings."{model}"]\nroute="orchard"\n'))
                self.write(cfg)
                refresh(model)
                self.assertIsNotNone(compile_plan(study).cells[0].request["route"])

    def test_delisting_blocks_old_routes_until_a_positive_listing_returns(self):
        original, _ = refresh(MODEL)
        old = catalog.sidecar(self.path)
        old.write_bytes(original.read_bytes())
        study = self.study(STUDY)
        self.assertIsNotNone(compile_plan(study).cells[0].request["route"])
        _, dropped = catalog.refresh(fetch=listing_for(OTHER).__getitem__)
        when = dropped["retrieved_at"]
        self.assertEqual(dropped["delisted_models"], {MODEL: when})
        self.assertEqual(dropped["empty_models"], {})
        self.assertIsNone(compile_plan(study).cells[0].request["route"])
        old.unlink()
        with patch.object(catalog, "BUNDLED", original):
            catalog.refresh(fetch=listing_for(OTHER).__getitem__)
            refresh(OTHER)
            self.assertEqual(current_snapshot().data["delisted_models"], {MODEL: when})
            fresh = compile_plan(study).cells[0].request
            self.assertIsNone(fresh["route"])
            self.assertEqual(fresh["gateway_catalog"], current_snapshot().reference())
            catalog.refresh(fetch=public_listing().__getitem__)
            self.assertNotIn(MODEL, current_snapshot().data["delisted_models"])
            self.assertIsNotNone(compile_plan(study).cells[0].request["route"])

    def test_complete_refresh_can_still_repair_corrupt_data_but_respects_link_checks(self):
        broken, _ = refresh(MODEL)
        broken.write_bytes(b"{}")
        with self.assertRaises(StudyError):
            refresh(OTHER)
        replaced, _ = catalog.refresh(fetch=listing_for(OTHER).__getitem__)
        self.assertIn(OTHER, current_snapshot().data["models"])
        os.link(replaced, self.root / "alias")
        with self.assertRaisesRegex(StudyError, "link count is unsafe"):
            catalog.refresh(fetch=public_listing().__getitem__)

    def test_all_failed_is_nonzero_with_complete_json_and_a_bounded_console_summary(self):
        data = public_listing()
        ids = [f"example/model-{i:02d}" for i in range(13)]
        data[INDEX] = [{"id": model} for model in ids]
        with patch.object(catalog, "public_json", side_effect=data.__getitem__):
            for args in (["--json"], []):
                with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
                    self.assertEqual(main(["refresh-models", *args]), 1, err.getvalue())
                if args:
                    report = json.loads(out.getvalue())
                    self.assertIsNone(report["file"])
                    self.assertEqual(report["skipped_models"], ids)
                else:
                    self.assertIn("3 more", out.getvalue())
                    self.assertNotIn(ids[-1], out.getvalue())
        self.assertFalse(self.pointer.exists())

    def test_invalid_endpoint_does_not_block_later_models(self):
        data = public_listing()
        invalid = listing_for(OTHER)
        data[INDEX].extend(invalid[INDEX])
        key = f"{INDEX}/{OTHER}/endpoints"
        data[key] = invalid[key]
        data[key]["endpoints"][0]["context_length"] = -1
        _, snapshot = catalog.refresh(fetch=data.__getitem__)
        self.assertEqual(snapshot["skipped_models"], [OTHER])
        self.assertEqual(list(snapshot["models"]), [MODEL])

    def test_targeted_update_preserves_unrelated_models_and_their_actual_age(self):
        first, data = refresh(MODEL)
        before = first.read_bytes()
        other_study = self.root / "another" / "study.toml"
        other_study.parent.mkdir()
        other_study.write_text(STUDY.replace(MODEL, OTHER), encoding="utf-8")
        urls = listing_for(OTHER)
        urls[INDEX].extend(public_listing()[INDEX])
        fetch = Mock(side_effect=urls.__getitem__)
        latest, result = catalog.refresh(other_study, fetch=fetch)
        self.assertEqual(fetch.call_count, 3)
        self.assertFalse(catalog.sidecar(other_study).exists())
        self.assertEqual(first.read_bytes(), before)
        self.assertNotEqual(first, latest)
        self.assertEqual(set(result["models"]), {MODEL, OTHER})
        self.assertEqual(result["models"][MODEL], data["models"][MODEL])
        self.assertEqual(current_snapshot().data, result)
        req = compile_plan(self.study(STUDY)).cells[0].request
        self.assertEqual(req["gateway_endpoint"]["retrieved_at"], data["retrieved_at"])
        self.assertEqual(req["gateway_catalog"], {"origin": "shared", "sha256": sha256(latest.read_bytes()).hexdigest(),
                                                  "retrieved_at": result["retrieved_at"]})
        self.assertEqual(compile_plan(load_study(other_study)).cells[0].request["gateway_catalog"], req["gateway_catalog"])
        self.assertFalse(catalog.sidecar(self.path).exists())

    def test_concurrent_targeted_publication_preserves_both_models(self):
        with ThreadPoolExecutor(max_workers=2) as writers:
            files = list(writers.map(refresh, (MODEL, OTHER)))
        self.assertNotEqual(files[0][0], files[1][0])
        self.assertEqual(set(current_snapshot().data["models"]), {MODEL, OTHER})

    def test_targeted_publication_while_private_pointer_reader_is_open(self):
        first, _ = refresh(MODEL)
        with os.fdopen(protection.open_private(self.pointer), "rb") as reader:
            second, _ = refresh(OTHER)
            self.assertEqual(json.load(reader)["file"], first.name)
            self.assertEqual(json.loads(self.pointer.read_bytes())["file"], second.name)
            self.assertEqual(set(current_snapshot().data["models"]), {MODEL, OTHER})
        self.assertEqual(set(self.directory.glob("openrouter-*.json")), {first, second})

    def test_replacement_during_pointer_validation_rechecks_new_file(self):
        refresh(MODEL)
        check = protection.check_private
        pending = True

        def overlap(path, **kwargs):
            nonlocal pending
            if pending and path == self.pointer and kwargs.get("fd") is not None:
                pending = False
                refresh(OTHER)
            check(path, **kwargs)

        with patch.object(protection, "check_private", side_effect=overlap):
            self.assertEqual(set(current_snapshot().data["models"]), {MODEL, OTHER})

    def test_invalid_inputs_and_interrupted_publication_keep_current(self):
        first, _ = refresh(MODEL)
        saved = self.pointer.read_bytes()
        self.write(BASE + ROW)
        with self.assertRaisesRegex(StudyError, "literal OpenRouter"):
            catalog.refresh(self.path, fetch=Mock(side_effect=AssertionError))
        with patch("os.replace", side_effect=OSError("interrupted")), self.assertRaisesRegex(StudyError, "interrupted"):
            refresh(OTHER)
        self.assertEqual(self.pointer.read_bytes(), saved)
        self.assertEqual(current_snapshot().sha256, sha256(first.read_bytes()).hexdigest())
        self.assertFalse(list(self.directory.glob("*.tmp")))
        self.assertEqual(list(self.directory.glob("openrouter-*.json")), [first])

    def test_failed_snapshot_sync_cleans_up_without_replacing_current(self):
        first, _ = refresh(MODEL)
        saved = self.pointer.read_bytes()
        with patch.object(protection, "sync_directory", side_effect=[None, OSError("sync failed")]), \
                self.assertRaisesRegex(StudyError, "sync failed"):
            refresh(OTHER)
        self.assertEqual(self.pointer.read_bytes(), saved)
        self.assertEqual(list(self.directory.glob("openrouter-*.json")), [first])
        self.assertFalse(list(self.directory.glob("*.tmp")))

    def test_directory_sync_failure_after_replacement_keeps_selected_snapshot(self):
        refresh(MODEL)
        with patch.object(protection, "sync_directory", side_effect=[None, None, OSError("sync failed")]), \
                self.assertRaisesRegex(StudyError, "sync failed"):
            refresh(OTHER)
        self.assertEqual(set(current_snapshot().data["models"]), {MODEL, OTHER})

    def test_pointer_cannot_escape_and_snapshot_bytes_are_verified(self):
        path, _ = refresh(MODEL)
        original = self.pointer.read_bytes()
        self.pointer.write_text(json.dumps({"file": "../credentials.json"}), encoding="utf-8")
        with self.assertRaisesRegex(StudyError, "invalid snapshot name"):
            compile_plan(self.study(STUDY))
        self.pointer.write_bytes(original)
        path.write_bytes(path.read_bytes() + b" ")
        with self.assertRaisesRegex(StudyError, "fingerprint mismatch"):
            compile_plan(self.study(STUDY))
        os.link(path, self.root / "alias")
        with self.assertRaisesRegex(StudyError, "link count is unsafe"):
            compile_plan(self.study(STUDY))
        with self.assertRaisesRegex(StudyError, "link count is unsafe"):
            refresh(OTHER)

    def test_bundled_and_unlisted_fingerprints_without_creating_user_files(self):
        source = self.root / "bundle.toml"
        write_draft_route(source)
        self.enterContext(patch.object(catalog, "BUNDLED", catalog.sidecar(source)))
        listed = MODELS["openrouter"]
        for model in (listed, MODEL):
            request = compile_plan(self.study(STUDY.replace(MODEL, model))).cells[0].request
            self.assertEqual(request["gateway_catalog"]["origin"], "bundled")
            self.assertEqual(request["gateway_catalog"]["sha256"], sha256(catalog.BUNDLED.read_bytes()).hexdigest())
            self.assertEqual("gateway_unlisted" in request, model == MODEL)
        self.assertFalse(self.home.exists())
        refresh(OTHER)
        bundled = compile_plan(self.study(STUDY.replace(MODEL, listed))).cells[0].request
        self.assertEqual(bundled["gateway_catalog"]["origin"], "bundled")

    def test_shared_data_supersedes_a_sidecar_for_new_plans_but_never_rewrites_it(self):
        sidecar = catalog.sidecar(self.path)
        existing = b'{"format":1, "retrieved_at":"2025-01-01T00:00:00Z", "models":{}}'
        sidecar.write_bytes(existing)
        study = self.study(STUDY)
        old = compile_plan(study).cells[0].request
        self.assertEqual(old["gateway_catalog"]["sha256"], sha256(existing).hexdigest())
        self.assertEqual(old["gateway_catalog"]["origin"], "sidecar")
        refresh(MODEL)
        fresh = compile_plan(study).cells[0].request
        self.assertEqual(fresh["gateway_catalog"]["origin"], "shared")
        self.assertIsNotNone(fresh["route"])
        self.assertEqual(sidecar.read_bytes(), existing)

    def test_journal_keeps_the_original_digest_and_resume_needs_no_catalog(self):
        path, data = refresh(MODEL)
        plan = compile_plan(self.study(STUDY))
        ref = {"origin": "shared", "sha256": sha256(path.read_bytes()).hexdigest(),
               "retrieved_at": data["retrieved_at"]}
        self.assertNotIn("gateway_catalog", plan.cells[0].request["wire"])
        publish(plan, fake_transport, silent)
        directory = plan.study.output / plan.run_id
        refresh(MODEL)
        with patch("vectorprobe.knowledge.catalog.current_snapshot", side_effect=AssertionError):
            self.assertEqual(compile_plan(plan.study).cells, plan.cells)
            resume(self.path, Mock(side_effect=AssertionError), silent)
        with connect(directory, readonly=True) as db:
            saved = read_campaign(db).manifest["cells"][0]["request"]
        self.assertEqual(saved["gateway_catalog"], ref)
        self.assertNotIn(str(self.home), json.dumps(saved))
        self.assertIn(ref["sha256"], (directory / "study.snapshot.json").read_text("utf-8"))

    def _legacy_pin(self, *, bundled=False):
        source = self.root / "baseline.toml" if bundled else self.path
        write_draft_route(source)
        if bundled:
            self.enterContext(patch.object(catalog, "BUNDLED", catalog.sidecar(source)))
        cfg = STUDY.replace(MODEL, MODELS["openrouter"])
        plan = compile_plan(self.study(cfg))
        reference = plan.cells[0].request.pop("gateway_catalog")
        with patch("vectorprobe.execution.campaign.EXPORT_SCHEMA_VERSION", 11):
            publish(plan, fake_transport, silent)
        return plan, cfg + "[run]\nrepetitions=2\n", reference

    def test_new_repetition_fingerprints_matching_sidecar_and_retains_historical_admission(self):
        plan, extended, reference = self._legacy_pin()
        self.assertEqual(reference["origin"], "sidecar")
        refresh(MODELS["openrouter"])
        grown = compile_plan(self.study(extended))
        first, second = grown.cells
        self.assertEqual(first, plan.cells[0])
        self.assertEqual(second.request["gateway_catalog"], reference)
        self.assertEqual(second.request["gateway_endpoint"], first.request["gateway_endpoint"])
        publish(grown, fake_transport, silent)
        directory = plan.study.output / plan.run_id
        with connect(directory, readonly=True) as db:
            jobs = read_campaign(db).jobs
            self.assertEqual(jobs[first.admission.job_id].cell, first)
            self.assertEqual(jobs[second.admission.job_id].cell, second)
        with patch("vectorprobe.knowledge.catalog.local_snapshot", side_effect=AssertionError):
            resume(directory, Mock(side_effect=AssertionError), silent)

    def test_new_repetition_fingerprints_matching_bundled_listing(self):
        plan, extended, reference = self._legacy_pin(bundled=True)
        self.assertEqual(reference["origin"], "bundled")
        first, second = compile_plan(self.study(extended)).cells
        self.assertEqual(first, plan.cells[0])
        self.assertEqual(second.request["gateway_catalog"], reference)

    def test_missing_or_different_sidecar_cannot_supply_a_digest_for_saved_facts(self):
        plan, extended, _ = self._legacy_pin()
        sidecar = catalog.sidecar(self.path)
        data = json.loads(sidecar.read_bytes())
        data["models"][MODELS["openrouter"]]["endpoints"][0]["prices"]["prompt"] = "9"
        sidecar.write_text(json.dumps(data), encoding="utf-8")
        refresh(MODELS["openrouter"])
        for state in ("changed", "missing"):
            with self.subTest(state=state):
                if state == "missing":
                    sidecar.unlink()
                first, second = compile_plan(self.study(extended)).cells
                self.assertEqual(first, plan.cells[0])
                self.assertEqual(second.request["gateway_endpoint"], first.request["gateway_endpoint"])
                self.assertEqual(second.request["gateway_catalog"], {
                    "origin": "inherited", "retrieved_at": first.request["gateway_endpoint"]["retrieved_at"]})

    def test_legacy_campaign_keeps_its_pool_when_a_shared_listing_appears(self):
        path, _ = refresh(MODEL)
        sidecar = catalog.sidecar(self.path)
        sidecar.write_bytes(path.read_bytes())
        # Simulate opening a campaign on a different machine, before the first refresh.
        with patch.object(protection, "home_path", return_value=self.root / "new-home"):
            study = self.study(STUDY + "allow_fallbacks=true\n")
            plan = compile_plan(study)
            # Older journal entries did not record a catalog fingerprint.
            self.assertEqual(plan.cells[0].request.pop("gateway_catalog")["origin"], "sidecar")
            publish(plan, fake_transport, silent)
            data = public_listing()
            data[f"{INDEX}/{MODEL}/endpoints"]["endpoints"].pop()
            catalog.refresh(self.path, fetch=data.__getitem__)
            self.assertEqual(compile_plan(study).cells, plan.cells)
            fresh = compile_plan(self.study(STUDY + 'allow_fallbacks=true\n[run]\nkey="fresh"\n'))
            self.assertEqual(fresh.cells[0].request["gateway_catalog"]["origin"], "shared")
            self.assertEqual(len(fresh.cells[0].request["gateway_pool"]), 2)
            self.assertEqual(sidecar.read_bytes(), path.read_bytes())
            data[f"{INDEX}/{MODEL}/endpoints"]["endpoints"] = []
            catalog.refresh(fetch=data.__getitem__)
            self.assertEqual(compile_plan(study).cells, plan.cells)
            self.assertIsNone(compile_plan(fresh.study).cells[0].request["route"])
            sidecar.unlink()
            grown = compile_plan(self.study(STUDY + "allow_fallbacks=true\n[run]\nrepetitions=2\n"))
            self.assertEqual(grown.cells[0], plan.cells[0])
            self.assertEqual(grown.cells[1].request["gateway_pool"], plan.cells[0].request["gateway_pool"])
            self.assertEqual(grown.cells[1].request["gateway_catalog"]["origin"], "inherited")
