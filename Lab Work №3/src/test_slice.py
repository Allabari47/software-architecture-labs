import asyncio
import hashlib
import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import AsyncExitStack
from threading import Barrier
from uuid import uuid4

import httpx
from psycopg import errors, sql
from psycopg.conninfo import make_conninfo

from api import create_app
from database import Database
from repository import AnalysisRepository, LEASE_SECONDS
from rules import AffordanceRule, AttentionRule, Decision, Facts, compare_actions, DEMO_RULE_VERSION, RULEBOOKS
from seed import SAMPLE
from session import owner_hash
from service import AnalysisService, Confirmation, JobPublisher, RevisionConflict
from worker import RecheckWorker, clock


class SliceTests(unittest.TestCase):
    def setUp(self):
        # У каждого теста собственная схема. Запросы обработчика видят только её данные.
        database = Database()
        schema = "test_uc20_" + uuid4().hex
        with database.transaction() as tx:
            tx.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        self.addCleanup(self.drop_schema, database, schema)
        self.db = Database(make_conninfo(database.target, options=f"-c search_path={schema}"))
        app = create_app(self.db, run_worker=False)
        self.runner = self.enterContext(asyncio.Runner())
        stack = AsyncExitStack()
        self.addCleanup(lambda: self.runner.run(stack.aclose()))
        self.runner.run(stack.enter_async_context(app.router.lifespan_context(app)))
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver")
        self.runner.run(stack.enter_async_context(self.client))
        response = self.post("/demo")
        self.assertEqual(response.status_code, 201)
        self.aid = response.json()["analysis_id"]
        self.base = "/analyses/" + self.aid
        self.owner = owner_hash(self.client.cookies["lab_session"])
        self.worker = RecheckWorker(self.db)

    @staticmethod
    def drop_schema(database, schema):
        with database.transaction() as tx:
            tx.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))

    def get(self, path):
        return self.runner.run(self.client.get(path))

    def post(self, path, **kwargs):
        return self.runner.run(self.client.post(path, **kwargs))

    def report(self):
        response = self.get(self.base + "/report")
        self.assertEqual(response.status_code, 200)
        return response.json()

    def confirm(self, revision=1, description="d-save", frame="save", **options):
        return self.post(self.base + "/bindings", json={
            "revision": revision, "description_id": description, "frame_id": frame, **options})

    def job(self, job_id):
        return self.get(self.base + "/jobs/" + job_id).json()

    def finish_binding(self, revision=1, description="d-save", frame="save", **options):
        response = self.confirm(revision, description, frame, **options)
        self.assertEqual(response.status_code, 202)
        self.assertTrue(self.worker.run_once())
        self.assertEqual(self.job(response.json()["job_id"])["state"], "done")
        return self.report()

    def test_primary_report_without_confirmation(self):
        self.assertEqual(self.get("/").status_code, 200)
        first = self.report()
        self.assertEqual(first["revision"], 1)
        self.assertEqual(first["bindings"], [])
        self.assertEqual(first["recommendations"], [])
        self.assertEqual({c["state"] for c in first["checks"]}, {"неприменимо"})
        self.assertFalse(self.worker.run_once())
        self.assertEqual(first, self.report())

    def test_confirmation_recomputes_only_dependent_fields(self):
        first = self.report()
        response = self.confirm()
        self.assertEqual(response.status_code, 202)
        job_id = response.json()["job_id"]
        self.assertNotEqual(job_id, self.aid)
        self.assertEqual(self.job(job_id)["state"], "queued")
        self.assertEqual(self.report(), first)
        self.worker.run_once()
        status, second = self.job(job_id), self.report()
        self.assertEqual((status["state"], status["attempt"], status["result_revision"]), ("done", 1, 2))
        self.assertEqual(second["revision"], 2)
        self.assertEqual([r["rule"] for r in second["recommendations"]], ["R-01", "R-02"])
        self.assertEqual(second["comparisons"][0]["missing"], ["click"])
        self.assertEqual({c["state"] for c in second["checks"] if c["frame_id"] == "email"}, {"неприменимо"})
        for key in ("frames", "size", "image", "attention_map", "release", "rule_version", "expires_at"):
            self.assertEqual(first[key], second[key], key)
        self.assertEqual(second["image_sha256"], hashlib.sha256((SAMPLE / "screen.png").read_bytes()).hexdigest())
        self.assertNotEqual(first["parameters_sha256"], second["parameters_sha256"])

    def test_stale_revision_and_pending_confirmation(self):
        self.assertEqual(self.confirm().status_code, 202)
        self.assertEqual(self.confirm().status_code, 409)
        self.worker.run_once()
        self.assertEqual(self.confirm().status_code, 409)
        self.assertFalse(self.worker.run_once())
        self.assertEqual(self.report()["revision"], 2)

    def test_two_simultaneous_confirmations_accept_one(self):
        barrier = Barrier(2)
        def submit():
            barrier.wait(timeout=4)
            try:
                with self.db.transaction() as tx:
                    repo = AnalysisRepository(tx)
                    AnalysisService(repo, JobPublisher(repo)).confirm(
                        self.aid, Confirmation(1, "d-save", "save"), self.owner, clock())
                return "accepted"
            except RevisionConflict:
                return "conflict"
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = [pool.submit(submit) for _ in range(2)]
            self.assertCountEqual([f.result(timeout=10) for f in results], ["accepted", "conflict"])
        self.assertTrue(self.worker.run_once())
        self.assertFalse(self.worker.run_once())

    def test_binding_must_reference_existing_frame_and_description(self):
        self.assertEqual(self.confirm(description="absent").status_code, 422)
        self.assertEqual(self.confirm(frame="absent").status_code, 422)
        self.assertEqual(self.confirm(revision=0).status_code, 422)
        self.assertFalse(self.worker.run_once())

    def test_job_report_and_write_are_private_to_original_session(self):
        job_id = self.confirm().json()["job_id"]
        self.client.cookies.clear()
        for new_session in (False, True):
            if new_session:
                self.post("/demo")
            self.assertEqual(self.get(self.base + "/report").status_code, 404)
            self.assertEqual(self.get(self.base + "/jobs/" + job_id).status_code, 404)
            self.assertEqual(self.confirm().status_code, 404)

    def test_copy_bindings_and_replace_one_description(self):
        self.finish_binding()
        third = self.finish_binding(2, "d-email", "email")
        self.assertEqual([(p["description_id"], p["frame_id"]) for p in third["bindings"]],
                         [("d-email", "email"), ("d-save", "save")])
        fourth = self.finish_binding(3, "d-email", "save", replace_existing=True)
        self.assertEqual([(p["description_id"], p["frame_id"]) for p in fourth["bindings"]],
                         [("d-email", "save"), ("d-save", "save")])
        with self.db.transaction() as tx:
            old = tx.execute("SELECT body FROM report_revision WHERE analysis_id=%s AND number=3",
                             (self.aid,)).fetchone()
        stored = json.loads(old["body"])
        self.assertEqual(stored, {k: v for k, v in third.items() if k not in ("image", "attention_map")})

    def test_matching_frames_can_still_disagree_with_predicted_actions(self):
        self.finish_binding(description="d-save", frame="save")
        report = self.finish_binding(2, "d-email", "email")
        by_frame = {c["frame_id"]: c for c in report["comparisons"]}
        self.assertEqual(by_frame["email"]["common"], ["input"])
        self.assertEqual(by_frame["email"]["unspecified"], ["click"])
        self.assertEqual(by_frame["save"]["missing"], ["click"])
        self.assertEqual([(r["frame_id"], r["rule"]) for r in report["recommendations"]],
                         [("save", "R-01"), ("save", "R-02")])

    def test_reversed_descriptions_explain_both_action_mismatches(self):
        self.finish_binding(description="d-save", frame="email")
        report = self.finish_binding(2, "d-email", "save")
        by_frame = {c["frame_id"]: c for c in report["comparisons"]}
        self.assertEqual(by_frame["email"]["common"], ["click"])
        self.assertEqual(by_frame["email"]["extra"], ["input"])
        self.assertEqual(by_frame["save"]["missing"], ["input"])
        self.assertEqual([(r["frame_id"], r["rule"]) for r in report["recommendations"]],
                         [("email", "R-02"), ("save", "R-02")])

    def test_same_description_on_two_frames(self):
        self.finish_binding(description="d-save", frame="email")
        both = self.finish_binding(2, "d-save", "save")
        self.assertEqual(both["bindings"], [{"description_id": "d-save", "frame_id": f} for f in ("email", "save")])
        self.assertEqual([(c["frame_id"], c["description_id"], c["state"]) for c in both["checks"]],
                         [("email", "d-save", "без замечания"), ("email", "d-save", "сработало"),
                          ("save", "d-save", "сработало"), ("save", "d-save", "сработало")])
        repeated = self.confirm(3, "d-save", "save")
        self.assertEqual(repeated.status_code, 200)
        self.assertEqual(self.job(repeated.json()["job_id"])["result_revision"], 3)
        self.assertFalse(self.worker.run_once())
        self.assertEqual(self.report(), both)
        only = self.finish_binding(3, "d-save", "save", replace_existing=True)
        self.assertEqual(only["bindings"], [{"description_id": "d-save", "frame_id": "save"}])

    def test_upgrade_preserves_published_revision_and_allows_second_frame(self):
        before = self.finish_binding()
        with self.db.transaction() as tx:
            tx.execute("ALTER TABLE binding DROP CONSTRAINT binding_pkey, ADD PRIMARY KEY (job_id, description_id)")
            # Старые редакции сохраняли полный JSON, включая оба изображения.
            tx.execute("UPDATE report_revision SET body=%s WHERE analysis_id=%s AND number=2",
                       (json.dumps(before), self.aid))
        self.db.initialize()
        self.db.initialize()
        self.assertEqual(before, self.report())
        after = self.finish_binding(2, "d-save", "email")
        self.assertEqual(len(after["bindings"]), 2)
        with self.db.transaction() as tx:
            old = tx.execute("SELECT body FROM report_revision WHERE analysis_id=%s AND number=2", (self.aid,)).fetchone()
        self.assertEqual(json.loads(old["body"]), before)

    def test_failed_recheck_preserves_report_and_can_be_retried(self):
        before = self.report()
        job_id = self.confirm().json()["job_id"]
        # Убираем закреплённую реализацию с тестового стенда, как при неполном развёртывании.
        with self.assertLogs(level="ERROR"):
            self.assertTrue(RecheckWorker(self.db, rulebooks={}).run_once())
        self.assertEqual(self.job(job_id)["state"], "failed")
        self.assertIn("Ошибка", self.job(job_id)["error"])
        self.assertEqual(self.report(), before)
        self.assertEqual(self.finish_binding()["revision"], 2)

    def test_pins_version_and_produces_same_recommendations_five_times(self):
        with self.db.transaction() as tx:
            tx.execute("INSERT INTO rule_set(version,thresholds) VALUES (%s,%s)", ("new-version", "{}"))
        revision = 1
        outcomes = []
        for _ in range(5):
            # Между проверками выбираем другую рамку и явно возвращаем прежнюю пару.
            self.finish_binding(revision, "d-save", "email", replace_existing=True)
            report = self.finish_binding(revision + 1, "d-save", "save", replace_existing=True)
            revision = report["revision"]
            self.assertEqual(report["rule_version"], DEMO_RULE_VERSION)
            outcomes.append((report["parameters_sha256"], report["recommendations"]))
        self.assertTrue(all(result == outcomes[0] for result in outcomes))

    def test_repeat_for_only_target_reuses_job_and_stale_request_still_conflicts(self):
        job = self.confirm().json()["job_id"]
        self.worker.run_once()
        for replace in (False, True):
            response = self.confirm(2, replace_existing=replace)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), {"job_id": job, "state": "done"})
        self.assertEqual(self.confirm(1).status_code, 409)
        self.assertEqual(self.report()["revision"], 2)
        self.assertFalse(self.worker.run_once())

    def test_image_data_is_shared_by_snapshots_and_export_is_complete(self):
        initial = self.report()
        updated = self.finish_binding()
        with self.db.transaction() as tx:
            snapshots = tx.execute("SELECT body FROM report_revision WHERE analysis_id=%s", (self.aid,)).fetchall()
        self.assertEqual(len(snapshots), 2)
        for key in ("image", "attention_map"):
            self.assertTrue(initial[key].startswith("data:image/png;base64,"))
            self.assertEqual(initial[key], updated[key])
            self.assertTrue(all(key not in json.loads(row["body"]) for row in snapshots))

    def test_expired_lease_discards_old_attempt(self):
        self.confirm()
        now = clock()
        with self.db.transaction() as tx:
            repo = AnalysisRepository(tx)
            first = repo.claim(now)
            self.assertIsNone(repo.claim(now + LEASE_SECONDS - 1))
            second = repo.claim(now + LEASE_SECONDS)
            self.assertEqual((first.id, first.attempt + 1), (second.id, second.attempt))
            report = RULEBOOKS[DEMO_RULE_VERSION].report(**repo.inputs(second), revision=2)
            self.assertFalse(repo.finish(first, report, now + LEASE_SECONDS))
            repo.fail(first)
            self.assertEqual(repo.status(self.aid, second.id)["state"], "running")
            self.assertTrue(repo.finish(second, report, now + LEASE_SECONDS))
        self.assertEqual(self.report()["revision"], 2)

    def test_failed_insert_rolls_back_entire_job(self):
        with self.assertRaises(errors.ForeignKeyViolation):
            with self.db.transaction() as tx:
                AnalysisRepository(tx).enqueue(self.aid, Confirmation(1, "d-save", "absent"), self.owner, clock())
        with self.db.transaction() as tx:
            self.assertEqual(tx.execute("SELECT COUNT(*) AS n FROM recheck_job").fetchone()["n"], 0)
            self.assertEqual(tx.execute("SELECT COUNT(*) AS n FROM binding").fetchone()["n"], 0)

    def test_expired_analysis_denies_access_then_purges_private_rows(self):
        job_id = self.confirm().json()["job_id"]
        with self.db.transaction() as tx:
            tx.execute("UPDATE analysis SET expires_at=%s WHERE id=%s", (clock(), self.aid))
        self.assertEqual(self.get(self.base + "/report").status_code, 404)
        self.assertEqual(self.get(self.base + "/jobs/" + job_id).status_code, 404)
        self.assertEqual(self.confirm().status_code, 404)
        self.assertFalse(self.worker.run_once())
        self.worker.purge()
        with self.db.transaction() as tx:
            for table in ("analysis", "frame", "description", "binding", "report_revision", "recheck_job"):
                self.assertEqual(tx.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"], 0, table)
            self.assertEqual(tx.execute("SELECT COUNT(*) AS n FROM rule_set").fetchone()["n"], 1)


class RuleTests(unittest.TestCase):
    def setUp(self):
        sample = json.loads((SAMPLE / "predictions.json").read_text(encoding="utf-8"))
        self.frame = sample["frames"][1]
        self.desc = sample["descriptions"][1]

    def facts(self, frame, desc, thresholds):
        return Facts(frame, desc, compare_actions(frame, desc), thresholds)

    def test_both_rules_satisfy_contract_for_missing_description(self):
        for rule in (AttentionRule(), AffordanceRule()):
            decision = rule.evaluate(self.facts(self.frame, None, {}))
            self.assertIsInstance(decision, Decision)
            self.assertEqual(decision.state, "неприменимо")
            self.assertIsNone(decision.advice)
            self.assertTrue(decision.reason)

    def test_attention_threshold_is_strict_and_needs_importance(self):
        rule = AttentionRule()
        for importance, share, thresholds, expected in (
            (True, 0.149, {"primary": 0.15}, "сработало"),
            (True, 0.15, {"primary": 0.15}, "без замечания"),
            (False, 0.001, {"primary": 0.15}, "без замечания"),
            (None, 0.001, {"primary": 0.15}, "неприменимо"),
            (True, 0.001, {}, "неприменимо"),
        ):
            with self.subTest(importance=importance, share=share, thresholds=thresholds):
                facts = self.facts({**self.frame, "attention": share}, {**self.desc, "important": importance}, thresholds)
                self.assertEqual(rule.evaluate(facts).state, expected)

    def test_r02_reason_reports_verification_for_pinned_release(self):
        frame = {**self.frame, "status": "defined", "actions": ["click"]}
        for state in ("не проверено", "проверено пользователем"):
            facts = self.facts(frame, {**self.desc, "behavior": state}, {})
            result = AffordanceRule().evaluate(facts)
            self.assertEqual(result.state, "без замечания")
            self.assertIn("Фактическое поведение по данным описания: " + state, result.reason)
            old = RULEBOOKS["demo-rules-1"].rules[1].evaluate(facts)
            self.assertEqual(old.reason, "Подтверждённое описание не даёт основания для замечания.")

    def test_none_is_comparable_but_unclear_is_not(self):
        rule = AffordanceRule()
        for status, expected in (("none", "сработало"), ("unclear", "неприменимо")):
            facts = self.facts({**self.frame, "status": status}, self.desc, {})
            self.assertEqual(rule.evaluate(facts).state, expected)

    def test_incomplete_description_does_not_turn_an_extra_action_into_a_problem(self):
        frame = {**self.frame, "status": "defined", "actions": ["click", "input"]}
        desc = {**self.desc, "actions": ["input"], "complete": False}
        facts = self.facts(frame, desc, {})
        self.assertEqual((facts.comparison.extra, facts.comparison.unspecified), ([], ["click"]))
        self.assertEqual(AffordanceRule().evaluate(facts).state, "без замечания")
        facts = self.facts(frame, {**desc, "complete": True}, {})
        self.assertEqual(AffordanceRule().evaluate(facts).state, "сработало")


if __name__ == "__main__":
    unittest.main()
