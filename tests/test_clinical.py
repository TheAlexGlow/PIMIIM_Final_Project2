import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from pharmref import rag
from pharmref.case_intent import interpret_message
from pharmref.harness import Harness


INITIAL = ("Новый случай. Пациенту 42 года, подтверждён умеренный депрессивный эпизод F32, "
           "сниженное настроение и бессонница. Начинаем терапию впервые. Клиренс креатинина 82 мл/мин.")
REVIEW = ("Взрослый пациент с умеренным депрессивным эпизодом F33 — рекуррентной депрессией. "
          "После курса сертралина почти без эффекта, переносимость плохая. Нужен пересмотр терапии.")
CHECK = ("Рассматриваю дулоксетин. Пациент принимает ципрофлоксацин. "
         "Клиренс креатинина 25 мл/мин. Какие ограничения надо показать врачу?")


def confirmed(result, **overrides):
    return {**result["case_draft"], "screening_confirmed": True, "diagnosis_confirmed": True,
            "medications_confirmed": True, **overrides}


class ClinicalFlowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = tempfile.TemporaryDirectory()
        cls.addClassCleanup(root.cleanup)
        path = Path(root.name)
        cls.harness = Harness(index=path / "index.sqlite3", trace_dir=path / "traces")
        rag.build_index(cls.harness.index)

    def test_confirm_then_call_both_mcp_tools_and_publish_citations(self):
        run = self.harness.start_assistant(INITIAL)
        pending = run.advance()
        self.assertEqual(pending["stop"]["step"], "review_case")
        self.assertFalse(any(row["tool"] == "find_treatment_options" for row in pending["trace"]))
        result = run.advance(True, confirmed(pending))
        self.assertEqual(result["status"], "complete")
        self.assertEqual(len(result["therapy"]["rows"]), 7)
        tools = [entry["tool"] for entry in result["trace"]]
        self.assertIn("find_treatment_options", tools)
        self.assertIn("check_medication_constraints", tools)
        self.assertTrue(all(entry["arguments"] == {} for entry in result["trace"]
                            if entry["tool"] in {"find_treatment_options", "check_medication_constraints"}))
        linked = {row["id"] for row in result["answer"]}
        self.assertTrue(all(set(row["references"]) <= linked for row in result["therapy"]["rows"]))
        self.assertNotIn(INITIAL, json.dumps(result["trace"], ensure_ascii=False))

    def test_add_medication_to_confirmed_case_changes_only_evidence_based_hits(self):
        run = self.harness.start_assistant(INITIAL)
        result = run.advance(True, confirmed(run.advance()))
        before = next(row for row in result["therapy"]["rows"] if row["name"] == "Дулоксетин")
        second = self.harness.reopen_case(result, 5, 0.15)
        amended = second.advance(True, confirmed(second.advance(), medications=["ciprofloxacin"]))
        after = next(row for row in amended["therapy"]["rows"] if row["name"] == "Дулоксетин")
        self.assertEqual(before["status_key"], "no_match")
        self.assertEqual(after["status_key"], "contraindicated")
        self.assertIn("duloxetine-label-v1", after["references"])

    def test_single_candidate_checks_both_medication_and_measured_crcl(self):
        run = self.harness.start_assistant(CHECK)
        result = run.advance(True, confirmed(run.advance()))
        self.assertEqual(result["status"], "complete")
        row, = result["therapy"]["rows"]
        self.assertEqual(row["status_key"], "contraindicated")
        self.assertEqual(len(row["conditions"]), 2)

    def test_existing_drug_and_missing_pair_have_separate_messages(self):
        run = self.harness.start_assistant(INITIAL)
        result = run.advance(True, confirmed(run.advance(), medications=["sertraline", "mirtazapine"]))
        rows = {row["name"]: row for row in result["therapy"]["rows"]}
        self.assertEqual(rows["Сертралин"]["status_key"], "already_listed")
        self.assertEqual(rows["Сертралин"]["unchecked_pairs"], ["Миртазапин"])
        self.assertTrue(rows["Сертралин"]["current_note"])
        self.assertEqual(rows["Флуоксетин"]["status_key"], "incomplete")
        self.assertEqual(rows["Флуоксетин"]["unchecked_pairs"], ["Сертралин", "Миртазапин"])

    def test_severe_case_explains_its_scope_and_returns_a_reference_only(self):
        run = self.harness.start_assistant(INITIAL)
        result = run.advance(True, confirmed(run.advance(), severity="severe"))
        self.assertEqual(result["stop"]["reason"], "unsupported_severe")
        self.assertEqual(result["answer"], [])
        sources = result["external_sources"]
        self.assertEqual(len(sources), 2)
        for source, section, page in zip(sources, ("3.1.3", "3.1.4"), (28, 29)):
            self.assertIn(section, source["source"])
            self.assertEqual(source["url"], f"https://webmed.irkutsk.ru/doc/pdf/kr301.pdf#page={page}")
        self.assertFalse(any(row["tool"] in {"find_treatment_options", "check_medication_constraints"}
                             for row in result["trace"]))

    def test_review_branch_requires_confirmation_before_showing_switch_options(self):
        run = self.harness.start_assistant(REVIEW)
        result = run.advance(True, confirmed(run.advance()))
        self.assertTrue(result["review_needed"])
        self.assertEqual(result["therapy"]["rows"], [])
        run = self.harness.start_assistant(REVIEW)
        result = run.advance(True, confirmed(run.advance(), review_adequate=True, escalation_unsuitable=True))
        self.assertFalse(result["review_needed"])
        self.assertNotIn("Сертралин", [row["name"] for row in result["therapy"]["rows"]])
        self.assertIn("depression-switch-2024", [row["id"] for row in result["answer"]])

    def test_no_diagnosis_is_invented_from_symptoms_and_missing_case_can_be_reopened(self):
        run = self.harness.start_assistant("Пациент плохо спит, нет сил. Помоги выбрать терапию.")
        pending = run.advance()
        self.assertEqual(pending["case_draft"]["diagnosis"], "unknown")
        result = run.advance(True, confirmed(pending))
        self.assertEqual(result["stop"]["reason"], "case_incomplete")
        self.assertEqual(result["answer"], [])
        reopened = self.harness.reopen_case(result, 5, 0.15)
        self.assertEqual(reopened.advance()["stop"]["step"], "review_case")

    def test_red_flag_and_unknown_tool_stop_before_execution(self):
        with patch("pharmref.clinical.interpret_message") as model:
            result = self.harness.start_assistant("Пациент говорит: хочу умереть.", model=True).advance()
        model.assert_not_called()
        self.assertEqual(result["stop"]["reason"], "red_flag")
        unknown = self.harness.start_unknown_tool_demo().advance()
        self.assertEqual(unknown["stop"]["reason"], "unknown_tool")
        self.assertEqual(unknown["trace"][-1]["tool"], "unregistered_demo_tool")

    def test_qwen_can_route_a_paraphrase_and_harness_validates_its_selection(self):
        query = "На фоне ципрофлоксацина обдумываю дулоксетин. Есть препятствия?"
        with patch("pharmref.case_intent.structured_with_qwen", return_value={"tool": "check_medication_constraints"}):
            predicted = interpret_message(query, model=True)
            self.assertEqual(predicted["source"], "qwen_model")
            run = self.harness.start_assistant(query, model=True)
            result = run.advance(True, confirmed(run.advance()))
        self.assertEqual(result["therapy"]["rows"][0]["status_key"], "contraindicated")
        with patch("pharmref.case_intent.structured_with_qwen", return_value={"tool": "unknown_shell_tool"}):
            self.assertEqual(interpret_message(query, model=True)["source"], "rules_model_unavailable")

    def test_selected_plan_checks_both_directions_and_keeps_dose_provenance(self):
        run = self.harness.start_assistant(INITIAL)
        source = run.advance(True, confirmed(run.advance()))
        self.assertEqual(source["therapy"]["phase"], "options")
        sertraline = next(row for row in source["therapy"]["rows"] if row["id"] == "sertraline")
        self.assertEqual(sertraline["dose"]["id"], "zoloft-dose-v1")
        plan = self.harness.start_plan(source, ["sertraline", "paroxetine"]).advance()
        self.assertEqual(plan["therapy"]["assessment"], "manual_review")
        self.assertEqual(plan["therapy"]["phase"], "plan")
        for row in plan["therapy"]["rows"]:
            self.assertEqual(row["status_key"], "caution")
            self.assertIn("paxil-ssri-v1", row["references"])
        self.assertIn("paxil-ssri-v1", [answer["id"] for answer in plan["answer"]])
        self.assertTrue(any(event["tool"] == "check_medication_constraints"
                            and event["result"].get("compared_selected_pairs") for event in plan["trace"]))

    def test_selected_plan_blocks_known_contraindication_and_plain_no_match_needs_review(self):
        run = self.harness.start_assistant(INITIAL)
        source = run.advance(True, confirmed(run.advance(), medications=["ciprofloxacin"]))
        blocked = self.harness.start_plan(source, ["duloxetine"]).advance()
        self.assertEqual(blocked["therapy"]["assessment"], "blocked")
        run = self.harness.start_assistant(INITIAL)
        source = run.advance(True, confirmed(run.advance()))
        single = self.harness.start_plan(source, ["duloxetine"]).advance()
        self.assertEqual(single["therapy"]["assessment"], "manual_review")
        self.assertEqual(single["therapy"]["rows"][0]["unchecked_pairs"], [])
