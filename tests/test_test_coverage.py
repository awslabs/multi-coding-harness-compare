# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Coverage choices across the API, planner, approval and S3 checkpoints."""
import json
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from arena.api import create_app
from arena.artifact_storage import ArtifactStorage
from arena.auth import access_token
from arena.config import Config
from arena.evaluation import Check, Criterion, Plan, prepare_plan
from arena.service import Service
from arena.store import Store
from arena.test_review import (FOCUSED_LIMITATION, ComprehensiveTestProposal, FocusedTestProposal,
                               ReviewedCheck, ReviewedTestCode, TestProposal, TestScenario,
                               compile_reviewed_tests, new_review, propose_tests)
from arena.test_review import test_coverage_settings as get_coverage_settings
from test_artifact_storage import FakeS3


def proposal(count=6):
    # First scenario is end-to-end so planner subclasses (FocusedTestProposal,
    # ComprehensiveTestProposal) accept the proposal during validation.
    return TestProposal(summary="Public application behavior", test_cases=[
        TestScenario(id=f"case-{index}", title=f"Public behavior {index}",
                     steps=["Invoke the public command with a controlled input"],
                     expected_result="The required output is returned",
                     test_data="Deterministic input fixture",
                     end_to_end=(index == 0))
        for index in range(count)
    ])


def code(count=6):
    return ReviewedTestCode(checks=[
        ReviewedCheck(id=f"check-{index}", scenario_id=f"case-{index}",
                      command=f"python /acceptance/checks.py {index}")
        for index in range(count)
    ], acceptance_files={"checks.py": "from pathlib import Path\nassert Path('/workspace/main.py').is_file()\n"})


class CoverageAPITests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.cfg = Config(data_dir=str(Path(self.temp.name) / "data"), artifact_s3_uri=None)
        with patch("arena.api.load_config", return_value=self.cfg):
            self.app = create_app()
        self.service = self.app.state.service
        self.client = self.enterContext(TestClient(self.app, base_url="http://127.0.0.1",
            headers={"Authorization": "Bearer " + access_token(self.cfg.root)}))

    def test_new_comparison_defaults_and_explicit_choices_are_persisted(self):
        for selection, expected in (({}, "focused"), ({"test_coverage": "focused"}, "focused"),
                                    ({"test_coverage": "comprehensive"}, "comprehensive")):
            with self.subTest(selection=selection):
                response = self.client.post("/api/comparisons", json={"prompt": "Build a CLI", **selection})
                self.assertEqual(response.status_code, 201)
                created = response.json()
                saved = self.client.get("/api/comparisons/" + created["id"]).json()
                self.assertEqual(saved["test_coverage"], expected)
                self.assertEqual(saved["test_review"]["test_coverage"], expected)
        before = self.service.store.list("comparison")
        response = self.client.post("/api/comparisons", json={"prompt": "CLI", "test_coverage": "unknown"})
        self.assertEqual(response.status_code, 422)
        with self.assertRaisesRegex(ValueError, "coverage"):
            self.service.create("CLI", test_coverage="unknown")
        self.assertEqual(self.service.store.list("comparison"), before)

    def test_changing_coverage_requires_fresh_review_and_keeps_code_requirements(self):
        c = self.service.create("Build a CLI", test_coverage="comprehensive")
        review = c["test_review"]
        review.update(status="awaiting_review", proposal=proposal(12).model_dump())
        self.service.store.update("comparison", c["id"], test_review=review, status="planning")
        self.service.review_tests(c["id"], review["id"], answers={})
        approved = self.service.store.detail(c["id"])
        changed = self.client.post(f"/api/comparisons/{c['id']}/test-review/changes", json={
            "review_id": review["id"], "feedback": "Use a smaller representative suite.",
            "test_coverage": "focused"})
        self.assertEqual(changed.status_code, 200)
        current = changed.json()
        self.assertEqual(current["test_coverage"], "focused")
        self.assertEqual(current["test_review"]["test_coverage"], "focused")
        self.assertEqual(current["test_review"]["status"], "queued")
        self.assertNotEqual(current["test_review"]["id"], review["id"])
        self.assertIsNone(current["test_review"].get("approved_at"))
        self.assertIsNone(current["test_review"]["proposal"])
        self.assertEqual(current["spec_version"], approved["spec_version"])
        self.assertEqual(current["test_review"]["requirements_sha256"],
                         approved["test_review"]["requirements_sha256"])
        self.assertEqual(current["runs"], approved["runs"])
        self.assertEqual(current["test_review"]["history"][-1]["test_coverage"], "comprehensive")
        self.assertEqual(current["test_review"]["history"][-1]["approved_at"],
                         approved["test_review"]["approved_at"])
        stale = self.client.post(f"/api/comparisons/{c['id']}/test-review/approve", json={
            "review_id": review["id"], "answers": {}})
        self.assertEqual(stale.status_code, 400)
        with self.assertRaisesRegex(ValueError, "new proposal"):
            self.service.review_tests(c["id"], current["test_review"]["id"],
                                      answers={}, test_coverage="comprehensive")

    def test_legacy_reviews_and_requirement_revisions_keep_their_scope(self):
        c = self.service.create("Build a CLI", test_coverage="focused")
        self.service.revise(c["id"], "Support empty input.")
        self.assertEqual(self.service.store.get("comparison", c["id"])["test_review"]["test_coverage"], "focused")
        c.pop("test_coverage")
        c["test_review"].pop("test_coverage")
        self.assertEqual(new_review(c, c["test_review"])["test_coverage"], "comprehensive")

    def test_outdated_worker_cannot_silently_ignore_the_coverage_choice(self):
        worker = {"id": "worker", "heartbeat": time.time(), "pid": 123}
        self.service.store.put("system", worker)
        status = self.client.get("/api/system").json()
        self.assertFalse(status["test_coverage"]["worker_ready"])
        response = self.client.post("/api/comparisons", json={"prompt": "CLI", "test_coverage": "focused"})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.service.store.list("comparison"), [])
        self.service.store.put("system", {**worker, "test_coverage_version": 1})
        response = self.client.post("/api/comparisons", json={"prompt": "CLI", "test_coverage": "focused"})
        self.assertEqual(response.status_code, 201)


class CoveragePlanningTests(unittest.IsolatedAsyncioTestCase):
    async def test_planner_receives_choice_and_uses_bounded_small_proposal_schema(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cfg = Config(data_dir=str(root / "data"), judge_model="test-only")
            for mode, count, expected_schema in (("focused", 6, FocusedTestProposal),
                                                 ("comprehensive", 14, ComprehensiveTestProposal)):
                seen = []
                class Agent:
                    def __init__(self, **kwargs):
                        seen.append(kwargs["system_prompt"])
                    async def invoke_async(self, prompt, structured_output_model):
                        seen.append((json.loads(prompt), structured_output_model))
                        return SimpleNamespace(structured_output=proposal(count),
                            metrics=SimpleNamespace(get_summary=lambda: {"accumulated_usage": {}}))
                with patch("strands.Agent", Agent), patch("arena.evaluation.judge_model"):
                    proposed, metadata = await propose_tests({"prompt": "Build a CLI"}, root, cfg,
                                                               {"test_coverage": mode})
                self.assertEqual(seen[1][0]["test_coverage"]["mode"], mode)
                self.assertIs(seen[1][1], expected_schema)
                self.assertEqual(len(proposed["test_cases"]), count)
                self.assertEqual(metadata["test_coverage"], mode)
                self.assertEqual(FOCUSED_LIMITATION in proposed["limitations"], mode == "focused")
        with self.assertRaises(ValueError):
            FocusedTestProposal.model_validate(proposal(9).model_dump())
        too_many_questions = proposal().model_dump()
        too_many_questions["questions"] = [{"id": f"q-{i}", "question": "Which behavior?"} for i in range(4)]
        with self.assertRaises(ValueError):
            FocusedTestProposal.model_validate(too_many_questions)

    async def test_executable_generation_uses_approved_scope_over_old_task_scope(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cfg = Config(data_dir=str(root / "data"), judge_model="test-only")
            seen = []
            class Agent:
                def __init__(self, **kwargs):
                    pass
                async def invoke_async(self, prompt, structured_output_model):
                    seen.append(json.loads(prompt))
                    return SimpleNamespace(structured_output=code(),
                        metrics=SimpleNamespace(get_summary=lambda: {"accumulated_usage": {}}))
            model = SimpleNamespace(update_config=lambda **kwargs: None)
            review = {"id": "approved-review", "test_coverage": "focused",
                      "proposal": proposal().model_dump(), "answers": {}}
            with patch("strands.Agent", Agent), patch("arena.evaluation.judge_model", return_value=model):
                plan, _ = await prepare_plan({"prompt": "Build a CLI", "test_coverage": "comprehensive",
                                              "approved_test_review": review}, root, cfg)
            self.assertEqual(seen[0]["test_coverage"]["mode"], "focused")
            self.assertEqual(len(plan.checks), 6)
            self.assertEqual(set(plan.review_coverage), {case["id"] for case in review["proposal"]["test_cases"]})
            self.assertIn(FOCUSED_LIMITATION, plan.limitations)

    async def test_explicit_supplied_checks_are_never_truncated_by_small_mode(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cfg = Config(data_dir=str(root / "data"), artifact_s3_uri=None)
            supplied = Plan(criteria=[Criterion(id="all", requirement="Supplied contract",
                                                check_ids=[f"c-{i}" for i in range(12)])],
                checks=[Check(id=f"c-{i}", group="acceptance", command=f"python test_cli.py {i}") for i in range(12)])
            task = {"prompt": "Build a CLI", "test_coverage": "focused", "validation_plan": supplied.model_dump()}
            proposed, metadata = await propose_tests(task, root, cfg, {"test_coverage": "focused"})
            self.assertEqual(len(proposed["test_cases"]), 12)
            actual, _ = await prepare_plan({**task, "approved_test_review": {
                "id": "supplied-review", "test_coverage": "focused", "proposal": proposed,
                "answers": {}, "supplied_plan_sha256": metadata["plan_sha256"]}}, root, cfg)
            self.assertEqual(len(actual.checks), 12)


class CoverageCompilerTests(unittest.TestCase):
    def test_small_generation_cannot_expand_each_approved_scenario(self):
        review = {"id": "review", "test_coverage": "focused", "proposal": proposal().model_dump()}
        expanded = code()
        expanded.checks.append(ReviewedCheck(id="extra", scenario_id="case-0", command="python extra.py"))
        with self.assertRaisesRegex(ValueError, "exactly one executable check"):
            compile_reviewed_tests(expanded, review)
        for record in ({**review, "test_coverage": "comprehensive"},
                       {key: value for key, value in review.items() if key != "test_coverage"}):
            self.assertEqual(len(compile_reviewed_tests(expanded, record).checks), 7)
        missing = code()
        missing.checks.pop()
        with self.assertRaisesRegex(ValueError, "no executable checks"):
            compile_reviewed_tests(missing, review)

    def test_s3_recovery_preserves_choice_and_review_history_without_local_files(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = Config(data_dir=str(Path(directory) / "original"),
                         artifact_s3_uri="s3://test-bucket/output/mchc/")
            service = Service(cfg)
            c = service.create("Build a CLI", test_coverage="comprehensive")
            prior = c["test_review"]
            prior.update(status="awaiting_review", proposal=proposal().model_dump())
            service.store.update("comparison", c["id"], test_review=prior)
            service.review_tests(c["id"], prior["id"], feedback="Use representative tests.",
                                 test_coverage="focused")
            expected = service.store.get("comparison", c["id"])["test_review"]
            s3 = FakeS3()
            storage = ArtifactStorage(cfg, service.store, s3)
            storage.save_checkpoint(c["id"])
            with storage.lock(c["id"]):
                storage.archive(c["id"])
            self.assertFalse(storage.root(c["id"]).exists())
            restored_cfg = cfg.model_copy(update={"data_dir": str(Path(directory) / "restored")})
            restored = ArtifactStorage(restored_cfg, Store(restored_cfg.root), s3)
            recovered = restored.import_comparison(c["id"])
            self.assertFalse(restored.root(c["id"]).exists())
            self.assertEqual(recovered["test_coverage"], "focused")
            self.assertEqual(recovered["test_review"], expected)
            self.assertEqual(recovered["test_review"]["history"][-1]["test_coverage"], "comprehensive")


class EndToEndRequirementTests(unittest.TestCase):
    """Planner models require ≥1 e2e scenario; base TestProposal stays backward compatible."""

    def _scenario(self, id="s1", e2e=False):
        return TestScenario(id=id, title=f"Scenario {id}", steps=["Do something"],
                            expected_result="Something happens", test_data="Input data",
                            end_to_end=e2e)

    def test_base_proposal_accepts_old_plans_without_e2e(self):
        # Backward compatibility: TestProposal never requires end_to_end.
        p = TestProposal(summary="Old plan", test_cases=[self._scenario()])
        self.assertFalse(p.test_cases[0].end_to_end)

    def test_focused_proposal_rejects_missing_e2e(self):
        with self.assertRaisesRegex(ValueError, "end-to-end"):
            FocusedTestProposal(summary="No e2e", test_cases=[self._scenario()])

    def test_comprehensive_proposal_rejects_missing_e2e(self):
        with self.assertRaisesRegex(ValueError, "end-to-end"):
            ComprehensiveTestProposal(summary="No e2e", test_cases=[self._scenario()])

    def test_focused_proposal_accepts_one_e2e_scenario(self):
        p = FocusedTestProposal(summary="Has e2e", test_cases=[
            self._scenario("clean-start", e2e=True),
            self._scenario("boundary"),
        ])
        self.assertTrue(any(c.end_to_end for c in p.test_cases))

    def test_comprehensive_proposal_accepts_one_e2e_scenario(self):
        p = ComprehensiveTestProposal(summary="Has e2e", test_cases=[
            self._scenario("clean-start", e2e=True),
            self._scenario("error-path"),
        ])
        self.assertTrue(any(c.end_to_end for c in p.test_cases))

    def test_validation_message_names_install_run_command(self):
        with self.assertRaises(ValueError) as caught:
            FocusedTestProposal(summary="No e2e", test_cases=[self._scenario()])
        msg = str(caught.exception)
        self.assertIn("install/run command", msg)
        self.assertIn("end_to_end=True", msg)


class EndToEndWeightTests(unittest.TestCase):
    """compile_reviewed_tests assigns e2e criteria weight max(1, N/E)."""

    def _proposal(self, e2e_ids, non_e2e_ids):
        cases = [
            TestScenario(id=id_, title=f"E2e scenario {id_}", steps=["Run the app"],
                         expected_result="App responds", test_data="Fresh copy",
                         end_to_end=True, group="acceptance")
            for id_ in e2e_ids
        ] + [
            TestScenario(id=id_, title=f"Non-e2e scenario {id_}", steps=["Call API"],
                         expected_result="Result returned", test_data="Controlled input",
                         end_to_end=False, group="acceptance")
            for id_ in non_e2e_ids
        ]
        return TestProposal(summary="Mixed plan", test_cases=cases)

    def _code(self, scenario_ids):
        return ReviewedTestCode(checks=[
            ReviewedCheck(id=f"chk-{sid}", scenario_id=sid,
                          command=f"python test_{sid}.py")
            for sid in scenario_ids
        ], acceptance_files={"checks.py": "assert True\n"})

    def _compile(self, e2e_ids, non_e2e_ids):
        p = self._proposal(e2e_ids, non_e2e_ids)
        all_ids = list(e2e_ids) + list(non_e2e_ids)
        review = {"id": "review", "proposal": p.model_dump()}
        plan = compile_reviewed_tests(self._code(all_ids), review)
        return plan

    def test_no_e2e_scenarios_all_weights_one(self):
        plan = self._compile([], ["s1", "s2", "s3"])
        for c in plan.criteria:
            self.assertEqual(c.weight, 1.0)
        for chk in plan.checks:
            self.assertEqual(chk.weight, 1.0)

    def test_only_e2e_scenarios_weight_one(self):
        # E=2, N=0 → e2e_weight = max(1, 0/2) = 1
        plan = self._compile(["e1", "e2"], [])
        for c in plan.criteria:
            self.assertEqual(c.weight, 1.0)

    def test_two_e2e_four_non_e2e_weight_two(self):
        # E=2, N=4 → e2e_weight = max(1, 4/2) = 2
        plan = self._compile(["e1", "e2"], ["n1", "n2", "n3", "n4"])
        e2e_weights = [c.weight for c in plan.criteria if c.end_to_end]
        non_weights = [c.weight for c in plan.criteria if not c.end_to_end]
        self.assertEqual(e2e_weights, [2.0, 2.0])
        self.assertEqual(non_weights, [1.0, 1.0, 1.0, 1.0])
        # Checks mapped to e2e scenarios also get the elevated weight.
        e2e_check_weights = [
            chk.weight for chk in plan.checks
            if any(c.end_to_end and chk.id in c.check_ids for c in plan.criteria)
        ]
        self.assertTrue(all(w == 2.0 for w in e2e_check_weights))

    def test_one_e2e_one_non_e2e_weight_one(self):
        # E=1, N=1 → e2e_weight = max(1, 1/1) = 1
        plan = self._compile(["e1"], ["n1"])
        for c in plan.criteria:
            self.assertEqual(c.weight, 1.0)

    def test_one_e2e_three_non_e2e_weight_three(self):
        # E=1, N=3 → e2e_weight = max(1, 3/1) = 3
        plan = self._compile(["e1"], ["n1", "n2", "n3"])
        e2e = [c for c in plan.criteria if c.end_to_end]
        self.assertEqual(len(e2e), 1)
        self.assertEqual(e2e[0].weight, 3.0)

    def test_e2e_flag_carried_onto_criterion(self):
        plan = self._compile(["e1"], ["n1"])
        e2e = [c for c in plan.criteria if c.end_to_end]
        non_e2e = [c for c in plan.criteria if not c.end_to_end]
        self.assertEqual(len(e2e), 1)
        self.assertEqual(len(non_e2e), 1)

    def test_check_weights_balance_check_counts_not_scenario_counts(self):
        # Comprehensive mode may map several checks to one scenario. The acceptance
        # group weighs checks one by one, so e2e checks must still make up half of it.
        proposal = self._proposal(["e1", "e2"], ["n1", "n2", "n3", "n4"])
        code = ReviewedTestCode(checks=[
            ReviewedCheck(id="chk-e1", scenario_id="e1", command="python test_e1.py"),
            ReviewedCheck(id="chk-e2", scenario_id="e2", command="python test_e2.py"),
            *(ReviewedCheck(id=f"chk-{sid}-{n}", scenario_id=sid, command=f"python test_{sid}.py")
              for sid in ("n1", "n2", "n3", "n4") for n in range(3)),
        ], acceptance_files={"checks.py": "assert True\n"})
        plan = compile_reviewed_tests(code, {"id": "review", "proposal": proposal.model_dump(),
                                             "test_coverage": "comprehensive"})
        weights = {check.id: check.weight for check in plan.checks}
        self.assertEqual((weights["chk-e1"], weights["chk-e2"]), (6.0, 6.0))
        self.assertEqual(sum(w for cid, w in weights.items() if cid.startswith("chk-e")),
                         sum(w for cid, w in weights.items() if cid.startswith("chk-n")))
        # Accuracy still balances one criterion per scenario.
        self.assertEqual([c.weight for c in plan.criteria if c.end_to_end], [2.0, 2.0])

    def test_e2e_flag_outside_acceptance_is_not_weighted(self):
        proposal = TestProposal(summary="Mixed plan", test_cases=[
            TestScenario(id="a1", title="Journey", steps=["Run"], expected_result="Works",
                         test_data="Fresh copy", end_to_end=True),
            TestScenario(id="a2", title="Rule", steps=["Call"], expected_result="Result",
                         test_data="Input"),
            TestScenario(id="a3", title="Error", steps=["Call"], expected_result="Refused",
                         test_data="Bad input"),
            TestScenario(id="p1", title="Setup", group="project", steps=["Install"],
                         expected_result="Installed", test_data="Lockfile", end_to_end=True),
        ])
        plan = compile_reviewed_tests(self._code(["a1", "a2", "a3", "p1"]),
                                      {"id": "review", "proposal": proposal.model_dump()})
        self.assertEqual({c.id: c.weight for c in plan.checks},
                         {"chk-a1": 2.0, "chk-a2": 1.0, "chk-a3": 1.0, "chk-p1": 1.0})
        self.assertEqual({c.id: c.weight for c in plan.criteria}, {"a1": 2.0, "a2": 1.0, "a3": 1.0})


class InstructionContentTests(unittest.TestCase):
    """test_coverage_settings instructions mention end-to-end for both modes."""

    def test_focused_instructions_mention_e2e(self):
        settings = get_coverage_settings({"test_coverage": "focused"})
        instructions = settings["instructions"]
        self.assertIn("end_to_end", instructions)
        self.assertIn("clean-start", instructions.lower().replace("_", "-")
                      .replace("clean start", "clean-start") or instructions)
        # Accept either form
        self.assertTrue("clean-start" in instructions or "clean start" in instructions.lower())

    def test_comprehensive_instructions_mention_e2e(self):
        settings = get_coverage_settings({"test_coverage": "comprehensive"})
        instructions = settings["instructions"]
        self.assertIn("end_to_end", instructions)
        self.assertTrue("clean-start" in instructions or "clean start" in instructions.lower())

    def test_focused_instructions_mention_in_process_not_e2e(self):
        instructions = get_coverage_settings({"test_coverage": "focused"})["instructions"]
        self.assertIn("in-process", instructions)

    def test_comprehensive_instructions_mention_in_process_not_e2e(self):
        instructions = get_coverage_settings({"test_coverage": "comprehensive"})["instructions"]
        self.assertIn("in-process", instructions)


class PlannerSystemPromptTests(unittest.TestCase):
    """propose_tests system prompt contains e2e definitions and no stale harness list."""

    def setUp(self):
        import inspect
        from arena import test_review as tr
        # Extract the system_prompt literal from the propose_tests source.
        source = inspect.getsource(tr.propose_tests)
        # Find text between the first triple-quote after "system_prompt=" and its closing triple-quote.
        start = source.find('system_prompt="""')
        end = source.find('""")', start + 1)
        self.prompt = source[start:end]

    def test_prompt_contains_e2e_definition(self):
        self.assertIn("end_to_end=True", self.prompt)
        self.assertIn("install/run command", self.prompt)

    def test_prompt_does_not_name_specific_harnesses(self):
        # "Claude Code, Codex and Kiro" was replaced with "every harness in the comparison"
        self.assertNotIn("Claude Code, Codex and Kiro", self.prompt)
        self.assertIn("every harness in the comparison", self.prompt)

    def test_prompt_explains_external_service_substitution_at_boundary(self):
        self.assertIn("network boundary", self.prompt)


class ReviewerPromptTests(unittest.IsolatedAsyncioTestCase):
    """The system prompt the test agent review actually sends carries the e2e rating rules."""

    async def asyncSetUp(self):
        from unittest.mock import AsyncMock, MagicMock
        from arena.config import Config
        from arena.test_review import (TestAgentReviewOutput, TestAgentReviewScenario,
                                       review_harness_tests)
        output = TestAgentReviewOutput(scenarios=[TestAgentReviewScenario(
            scenario_id="E1", rating=1, verdict="faithful", reason="Starts the program.",
            evidence="tests/test_e2e.py::test_clean_start")], summary="Reviewed.", concerns=[])
        result = SimpleNamespace(structured_output=output, metrics=SimpleNamespace(
            get_summary=lambda: {"accumulated_usage": {}}))
        review = {"id": "review", "proposal": {"summary": "Start the app", "test_cases": [{
            "id": "E1", "title": "Clean start", "group": "acceptance", "end_to_end": True,
            "steps": ["Run the documented command from a fresh copy"],
            "expected_result": "The app answers on its port", "test_data": "Fresh copy"}]}}
        manifest = {"version": 1, "test_files": ["tests/test_e2e.py"], "checks": [
            {"id": "E1-check", "scenario_id": "E1", "command": "python -m pytest tests/test_e2e.py -q"}]}
        with patch("strands.Agent") as agent:
            agent.return_value = MagicMock(invoke_async=AsyncMock(return_value=result))
            await review_harness_tests(
                {"prompt": "Build an app", "answers": [], "spec_version": 1}, review, manifest,
                {"tests/test_e2e.py": "def test_clean_start(): pass\n"},
                {"checks": [], "gaps": []},
                Config(judge_model=None, planning_model="anthropic.claude-3-5-sonnet-20241022-v2:0"))
        self.prompt = agent.call_args.kwargs["system_prompt"]

    def test_prompt_has_e2e_faithful_rule(self):
        self.assertIn("end_to_end", self.prompt.lower().replace("-", "_")
                      or self.prompt)
        self.assertTrue("end_to_end" in self.prompt or "end-to-end" in self.prompt)

    def test_prompt_requires_separate_process_for_faithful(self):
        self.assertIn("separate OS process", self.prompt)

    def test_prompt_says_in_process_is_at_most_partial(self):
        self.assertIn("in-process", self.prompt)
        self.assertIn("0.5", self.prompt)

    def test_prompt_says_no_launch_is_zero(self):
        self.assertIn("no test", self.prompt.lower())


if __name__ == "__main__":
    unittest.main(verbosity=2)
