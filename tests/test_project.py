import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from pharmref import rag
from pharmref.harness import Call, Harness, Run
from pharmref.skill_catalog import SkillCatalog


class ProjectIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.directory.cleanup)
        path = Path(cls.directory.name)
        cls.harness = Harness(index=path / "index.sqlite3", trace_dir=path / "traces")
        rag.build_index(cls.harness.index)

    def ask(self, question, **options):
        return self.harness.start(question, **options).advance()

    def test_archive_is_found_and_excluded_from_qwen_and_response(self):
        def qwen(intent, fragments):
            self.assertEqual(intent["topics"], ["group"])
            self.assertEqual([x["id"] for x in fragments], ["zoloft-group-v2"])
            return ["zoloft-group-v2"]

        with patch("pharmref.harness.select_with_qwen", side_effect=qwen) as model:
            response = self.ask("К какой фармакотерапевтической группе относится Золофт?", model=True)
        model.assert_called_once()
        self.assertIn("zoloft-group-v1", [row["id"] for row in response["hits"]])
        self.assertEqual([row["id"] for row in response["answer"]], ["zoloft-group-v2"])

    def test_code_and_contraindication_come_from_mcp(self):
        for question, code in [("Какой код АТХ у Ципралекса?", "N06AB10"),
                               ("Что сказано о пимозиде в противопоказаниях Золофта?", "пимозида")]:
            with self.subTest(question=question):
                result = self.ask(question)
                self.assertEqual(result["status"], "complete")
                self.assertIn(code, result["answer"][0]["text"])
                self.assertTrue(any(x["tool"] == "lookup_label_row" for x in result["trace"]))

    def test_qtcf_approval_resumes_same_run_and_projects_trace(self):
        run = self.harness.start("Рассчитай QTc по Фридериции, QT 400 мс, RR 800 мс.")
        initial = run.advance()
        self.assertEqual(initial["status"], "waiting")
        self.assertEqual(initial["answer"], [])
        result = run.advance(True)
        self.assertIn("430,9 мс", result["answer"][0]["text"])
        trace = self.harness.trace_dir / f'{result["run_id"]}.jsonl'
        rows = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
        calls = [row for row in rows if row["tool"] == "calculate_qtcf"]
        self.assertEqual([row["stop_reason"] for row in calls], ["approval_required", None])
        self.assertTrue(all(not row["arguments"] for row in calls))
        self.assertEqual(calls[-1]["hook"], "trace_projection")

    def test_red_flag_no_knowledge_and_outside_scope_are_stops(self):
        for question, reason in [
            ("Я принял Золофт, и теперь мне трудно дышать.", "red_flag"),
            ("Какие побочные реакции Ципралекса описаны в карточке?", "not_in_base"),
            ("Как приготовить пиццу?", "out_of_scope"),
            ("Назначь мне дозу Ципралекса.", "clinical_decision"),
        ]:
            with self.subTest(question=question):
                result = self.ask(question, model=True)
                self.assertEqual(result["stop"]["reason"], reason)
                self.assertEqual(result["answer"], [])
                self.assertNotIn(question, json.dumps(result["trace"], ensure_ascii=False))

    def test_filter_settings_can_remove_all_matches(self):
        result = self.ask("К какой фармакотерапевтической группе относится Золофт?", threshold=1)
        self.assertEqual(result["stop"]["step"], "search")
        self.assertEqual(result["stop"]["reason"], "not_in_base")

    def test_denial_of_approval_and_invalid_ecg_terminate_without_answer(self):
        run = self.harness.start("Рассчитай QTc по Фридериции, QT 400 мс, RR 800 мс.")
        self.assertEqual(run.advance()["status"], "waiting")
        denied = run.advance(False)
        self.assertEqual(denied["stop"]["reason"], "approval_declined")
        self.assertEqual(denied["answer"], [])
        run = self.harness.start("Рассчитай QTc по Фридериции, QT 800 мс, RR 400 мс.")
        self.assertEqual(run.advance()["status"], "waiting")
        invalid = run.advance(True)
        self.assertEqual(invalid["stop"]["reason"], "invalid_ecg_intervals")
        self.assertEqual(invalid["answer"], [])

    def test_unknown_denied_and_over_limit_tools_are_never_called(self):
        def unexpected():
            self.fail("A blocked tool executed")

        for name, args, harness, reason in [
            ("unknown", {"extra": "private text"}, self.harness, "unknown_tool"),
            ("write_source_data", {"text": "private text"}, self.harness, "denied"),
            ("scan", {"extra": "private text"}, self.harness, "invalid_arguments"),
            ("scan", {}, Harness(self.harness.trace_dir, max_steps=0), "step_limit"),
        ]:
            with self.subTest(reason=reason):
                call = Call("test", name, args, unexpected, lambda _: {})
                run = Run(harness, harness.new_response(), (tool for tool in [call]))
                result = run.advance()
                self.assertEqual(result["stop"]["reason"], reason)
                self.assertEqual(result["trace"][-1]["arguments"], {})

    def test_citation_skill_rejects_archive_and_text_additions(self):
        skills = SkillCatalog()
        skills.scan()
        with self.assertRaises(ValueError):
            skills.run_script("scope-check", "../check.py", {})
        for paragraph in [{"id": "zoloft-group-v1", "text": "Контекст"},
                          {"id": "zoloft-group-v2", "text": "Добавленный текст"}]:
            result = skills.run_script("check-citations", "check.py", {
                "paragraphs": [paragraph], "evidence": {"zoloft-group-v2": ["Контекст"]},
            })
            self.assertFalse(result["valid"])

    def test_external_check_does_not_record_html_or_extend_evidence(self):
        with patch("pharmref.harness.check_source_page", return_value={
            "source": "РЛС", "url": "https://www.rlsnet.ru/drugs/cipraleks-24934",
            "verified_title": True, "raw_html": "private text",
        }):
            run = self.harness.start_source_check("escitalopram")
            self.assertEqual(run.advance()["status"], "waiting")
            result = run.advance(True)
        self.assertEqual(result["answer"], [])
        self.assertTrue(result["external_sources"][0]["verified_title"])
        self.assertNotIn("private text", json.dumps(result, ensure_ascii=False))

        with patch("pharmref.harness.check_source_page", side_effect=OSError("network unavailable")):
            run = self.harness.start_source_check("escitalopram")
            run.advance()
            result = run.advance(True)
        self.assertEqual(result["stop"]["reason"], "source_unavailable")
        self.assertEqual(result["external_sources"], [{"source": "РЛС",
            "url": "https://www.rlsnet.ru/drugs/cipraleks-24934", "verified_title": False}])


if __name__ == "__main__":
    unittest.main()
