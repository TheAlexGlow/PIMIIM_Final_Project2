from dataclasses import dataclass
from datetime import datetime, timezone
import json
import subprocess
from threading import Lock
from uuid import uuid4

from . import rag
from .case_intent import CASE_SCHEMA
from .mcp_client import call_tool
from .mcp_server import SCHEMAS as MCP_SCHEMAS
from .schemas import choice, object_schema, validate
from .skill_catalog import SkillCatalog
from .sources import PAGES, check_source_page, select_with_qwen

TOPIC_QUERY = {
    "substance": "действующее вещество международное наименование",
    "group": "фармакотерапевтическая группа СИОЗС",
    "form": "лекарственная форма таблетки оболочка",
    "dispensing": "условия отпуска рецептурный",
    "table": "код АТХ",
    "contra": "противопоказания лекарственные сочетания",
    "qtc": "расчёт QTc по Фридериции QT RR",
}
LABELS = {"sertraline": "Золофт сертралин", "escitalopram": "Ципралекс эсциталопрам", "ecg": "ЭКГ"}
SKILLS = ("scope-check", "check-citations")
SCHEMA_TEXT = {"type": "string", "maxLength": 1200}
SCHEMAS = {
    **MCP_SCHEMAS, "scan": object_schema({}), "catalog": object_schema({}),
    "read_skill": object_schema({"name": choice(*SKILLS)}, ("name",)),
    "run_script": object_schema({"name": choice(*SKILLS), "filename": choice("classify.py", "check_case.py", "check.py")},
                                ("name", "filename")),
    "interpret_message": object_schema({}),
    "confirm_case": object_schema({"tool": choice("find_treatment_options", "check_medication_constraints")}, ("tool",)),
    "search_guideline": object_schema({
        "top_k": {"type": "integer", "minimum": 1, "maximum": 12},
        "min_similarity": {"type": "number", "minimum": 0, "maximum": 1},
    }, ("top_k", "min_similarity")),
    "search": object_schema(
        {"drug": choice(*LABELS), "top_k": {"type": "integer", "minimum": 1, "maximum": 12},
         "min_similarity": {"type": "number", "minimum": 0, "maximum": 1}},
        ("drug", "top_k", "min_similarity"),
    ),
    "choose_evidence": object_schema({"drug": choice(*LABELS)}, ("drug",)),
    "check_source_page": object_schema({"drug": choice(*PAGES)}, ("drug",)),
    "write_source_data": object_schema({"text": SCHEMA_TEXT}, ("text",)),
}
TRACE_LOCK = Lock()

MESSAGES = {
    "red_flag": "Сработала проверка тревожного признака.",
    "clinical_decision": "Вопрос требует индивидуального клинического решения.",
    "out_of_scope": "Нет в базе. Вопрос за пределами темы справочника.",
    "not_in_base": "Нет в базе.",
    "ambiguous": "Укажите одну карточку и один предмет поиска.",
    "missing_ecg_parameters": "Для расчёта укажите QT и RR в миллисекундах.",
    "missing_contra_parameter": "Назовите сочетание из учебной выборки: пимозид или ингибиторы МАО.",
    "invalid_ecg_intervals": "Для расчёта нужны положительные интервалы QT и RR, причём QT меньше RR.",
    "approval_required": "Harness ждёт подтверждения вызова инструмента.",
    "approval_declined": "Подтверждение вызова отклонено.",
    "denied": "Политика запретила вызов инструмента.",
    "unknown_tool": "Инструмент отсутствует в реестре.",
    "invalid_arguments": "Аргументы не соответствуют схеме инструмента.",
    "step_limit": "Достигнут лимит шагов Harness.",
    "citation_failed": "Проверка ссылок остановила публикацию ответа.",
    "model_unavailable": "Локальный сервер модели недоступен или вернул недопустимый ответ.",
    "source_unavailable": "Проверить страницу источника сейчас не удалось.",
    "tool_error": "Инструмент завершился с ошибкой.",
    "case_incomplete": "Для продолжения уточните отмеченные поля карточки.",
    "unsupported_case": "Этот клинический сценарий выходит за границы учебного подбора.",
    "unsupported_severe": "Подбор для тяжёлого эпизода в этой версии недоступен. Учебная база поддерживает лёгкие и умеренные эпизоды у взрослых.",
}


@dataclass(frozen=True)
class Call:
    step: str
    name: str
    args: dict
    execute: object
    summarize: object
    external: bool = True
    hidden: tuple = ()
    amend: object = None


class Stop(Exception):
    def __init__(self, step, reason):
        self.step, self.reason = step, reason


class Harness:
    """Run a bounded series of tool calls. Keep the continuation suspended for ask."""

    def __init__(self, trace_dir=None, max_steps=16, index=rag.INDEX):
        self.permissions = rag.load_json(rag.ROOT / "permissions.json")
        self.trace_dir = trace_dir or rag.ROOT / ".runtime" / "traces"
        self.max_steps = max_steps
        self.index = index

    def start(self, question, prior_drug=None, top_k=5, threshold=0.15, model=False):
        response = self.new_response()
        script = self.workflow(response, question, prior_drug, top_k, threshold, model)
        return Run(self, response, script)

    def start_assistant(self, question, prior_drug=None, prior_case=None, top_k=5, threshold=0.15, model=False):
        from .clinical import workflow

        response = self.new_response()
        return Run(self, response, workflow(self, response, question, prior_drug, prior_case, top_k, threshold, model))

    def reopen_case(self, result, top_k, threshold):
        from .clinical import workflow

        response = self.new_response()
        intent = {"case": dict(result["case_draft"]), "tool": result["routing"]["tool"],
                  "source": "confirmed_edit"}
        return Run(self, response, workflow(self, response, "", None, None, top_k, threshold, False, intent))

    def start_plan(self, source, selected):
        from .clinical import plan_workflow

        response = self.new_response()
        return Run(self, response, plan_workflow(self, response, source, selected))

    def start_blank_case(self, top_k, threshold):
        from .case_intent import blank_case
        from .clinical import workflow

        response = self.new_response()
        intent = {"case": blank_case(), "tool": "find_treatment_options", "source": "manual_form"}
        return Run(self, response, workflow(self, response, "", None, None, top_k, threshold, False, intent))

    def start_unknown_tool_demo(self):
        def demo():
            yield Call("demo_harness", "unregistered_demo_tool", {}, lambda: None, lambda _: {})

        return Run(self, self.new_response(), demo())

    def start_source_check(self, drug):
        response = self.new_response()

        def workflow():
            arguments = {"drug": drug}
            source, url, _ = PAGES[drug]

            def read_source():
                try:
                    return check_source_page(drug)
                except (OSError, ValueError):
                    response["external_sources"] = [{"source": source, "url": url, "verified_title": False}]
                    raise

            match = yield Call("source_lookup", "check_source_page", arguments,
                               read_source, lambda item: {"verified_title": item["verified_title"] is True})
            response["external_sources"] = [{"source": source, "url": url,
                                             "verified_title": match["verified_title"] is True}]

        return Run(self, response, workflow())

    @staticmethod
    def new_response():
        return {"run_id": uuid4().hex, "status": "running", "answer": [], "hits": [], "trace": [],
                "external_sources": [], "drug": None, "model": None, "stop": None, "search_query": None}

    def workflow(self, response, question, prior_drug, top_k, threshold, model, *, catalog=None):
        skills = catalog or SkillCatalog()
        if not catalog:
            yield from self.open_skills(skills)

        scope = yield Call("scope", "run_script", {"name": "scope-check", "filename": "classify.py"},
                           lambda: skills.run_script("scope-check", "classify.py",
                                                     {"question": question, "prior_drug": prior_drug}),
                           lambda item: {"intent": item.get("topics", []), "gate": item.get("stop", "allowed")})
        drug = response["drug"] = scope.get("drug")
        if scope.get("stop"):
            raise Stop("scope", scope["stop"])
        topics = scope["topics"]
        lookup_args = {"drug": drug, "top_k": top_k, "min_similarity": threshold}
        query = LABELS[drug] + " " + " ".join(TOPIC_QUERY[topic] for topic in topics)
        response["search_query"] = query
        hits = yield Call("search", "search", lookup_args,
                          lambda: rag.search(query, top_k, threshold, self.index),
                          lambda rows: {"fragments": [{"id": row["id"], "current": row["current"]} for row in rows]})
        response["hits"] = hits
        eligible = {row["topic"]: row for row in hits if row["current"] and row["drug"] == drug
                    and row["topic"] in topics}
        if set(eligible) != set(topics):
            raise Stop("search", "not_in_base")

        evidence = {}
        textual = [eligible[topic] for topic in topics if topic not in {"table", "contra", "qtc"}]
        if textual:
            ids = [row["id"] for row in textual]
            if model:
                model_input = [{key: row[key] for key in ("id", "heading", "text")} for row in textual]
                ids = yield Call("select_evidence", "choose_evidence", {"drug": drug},
                                 lambda: select_with_qwen({"drug": drug, "topics": [row["topic"] for row in textual]},
                                                          model_input),
                                 lambda selected: {"accepted_ids": [item for item in selected if item in ids]})
                response["model"] = "Qwen 2.5 3B Instruct"
            else:
                response["model"] = "Извлечение из корпуса"
            for row in textual:
                if row["id"] in ids:
                    evidence[row["id"]] = [row["text"]]
            if len(evidence) != len(textual):
                raise Stop("select_evidence", "not_in_base")

        for topic in topics:
            if topic in {"table", "contra"}:
                field, key = ("atc", "atc") if topic == "table" else ("contra", scope["pair"])
                args = {"drug": drug, "field": field, "key": key}
                row = yield Call("mcp_lookup", "lookup_label_row", args,
                                 lambda: call_tool("lookup_label_row", args),
                                 lambda value: {"row": value["row"], "fragment": value["fragment"]}
                                 if value else {"match": False})
                if not row or row["fragment"] != eligible[topic]["id"]:
                    raise Stop("mcp_lookup", "not_in_base")
                evidence[row["fragment"]] = [f"Строка {row['row']} · {row['brand']} · "
                                             f"{row['label']}\n{row['value']}"]
            if topic == "qtc":
                args = {key: scope[key] for key in ("qt_ms", "rr_ms")}
                qtc = yield Call("mcp_calculate", "calculate_qtcf", args,
                                 lambda: call_tool("calculate_qtcf", args),
                                 lambda value: {"calculated": True, "fragment": value["fragment"]},
                                 hidden=("qt_ms", "rr_ms"))
                if qtc["fragment"] != eligible[topic]["id"]:
                    raise Stop("mcp_calculate", "citation_failed")
                qtc_value = str(qtc["qtcf_ms"]).replace(".", ",")
                evidence[qtc["fragment"]] = [f"QTc по Фридериции = {qtc_value} мс.\n{qtc['formula']}"]

        paragraphs = [{"id": fragment, "text": text} for fragment, texts in evidence.items() for text in texts]
        yield from self.verify_citations(skills, paragraphs, evidence)
        fragment_map = {row["id"]: row for row in eligible.values()}
        response["answer"] = [{**item, "url": fragment_map[item["id"]]["url"],
                               "version": fragment_map[item["id"]]["version"]} for item in paragraphs]

    @staticmethod
    def open_skills(skills):
        yield Call("skills_scan", "scan", {}, skills.scan, lambda names: {"skills": names})
        yield Call("skills_catalog", "catalog", {}, skills.catalog,
                   lambda entries: {"skills": [entry["name"] for entry in entries]})
        yield Call("scope_skill", "read_skill", {"name": "scope-check"},
                   lambda: skills.read_skill("scope-check"), lambda _: {"level": 2})

    @staticmethod
    def verify_citations(skills, paragraphs, evidence):
        yield Call("citation_skill", "read_skill", {"name": "check-citations"},
                   lambda: skills.read_skill("check-citations"), lambda _: {"level": 2})
        verified = yield Call("check_citations", "run_script",
                              {"name": "check-citations", "filename": "check.py"},
                              lambda: skills.run_script("check-citations", "check.py",
                                                        {"paragraphs": paragraphs, "evidence": evidence}),
                              lambda result: {"valid": result["valid"]})
        if not verified["valid"]:
            raise Stop("check_citations", "citation_failed")


class Run:
    def __init__(self, harness, response, script):
        self.harness = harness
        self.response = response
        self.script = script
        self.pending = None
        self.executed = 0

    def log(self, call, result=None, reason=None, hook=None):
        step, name, args = (call.step, call.name, call.args) if call else ("finish", "harness", {})
        safe_args = {}
        for key, rule in SCHEMAS.get(name, {}).get("properties", {}).items():
            if key not in args or (call and key in call.hidden):
                continue
            value = args[key]
            if (value in rule.get("enum", ()) or (type(value) in (int, float)
                    and rule.get("minimum", 0) <= value <= rule.get("maximum", 0))):
                safe_args[key] = value
        entry = {"timestamp": datetime.now(timezone.utc).isoformat(), "step": step, "tool": name,
                 "arguments": safe_args, "result": result, "stop_reason": reason, "hook": hook,
                 "turn": len(self.response["trace"]) + 1}
        self.response["trace"].append(entry)
        path = self.harness.trace_dir / f"{self.response['run_id']}.jsonl"
        with TRACE_LOCK:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as file:
                file.write(json.dumps(entry, ensure_ascii=False, allow_nan=False) + "\n")

    def stop(self, step, reason, call=None, waiting=False):
        if call is None:
            call = Call(step, "harness", {}, None, None)
        self.log(call, reason=reason)
        self.response.update(status="waiting" if waiting else "stopped", answer=[],
                             stop={"step": step, "reason": reason, "message": MESSAGES[reason]})
        if not waiting:
            self.script.close()
            self.pending = None
        return self.response

    def advance(self, approval=None, amendments=None):
        if self.response["status"] in {"complete", "stopped"}:
            return self.response
        if self.pending and approval is None:
            return self.response
        if self.pending and approval is False:
            return self.stop(self.pending.step, "approval_declined", self.pending)
        if self.pending and approval is True and self.pending.amend:
            validate(CASE_SCHEMA, amendments)
            self.pending.amend(amendments)
        approval = bool(self.pending and approval is True)
        call = self.pending
        self.pending = None
        self.response.update(status="running", stop=None)
        value = None
        while True:
            try:
                call = call or self.script.send(value)
                if self.executed >= self.harness.max_steps:
                    return self.stop(call.step, "step_limit", call)
                schema = SCHEMAS.get(call.name)
                if schema is None:
                    return self.stop(call.step, "unknown_tool", call)
                try:
                    validate(schema, call.args)
                except ValueError:
                    return self.stop(call.step, "invalid_arguments", call)
                policy = self.harness.permissions.get(call.name, "deny")
                if policy not in {"allow", "ask"}:
                    return self.stop(call.step, "denied", call)
                if policy == "ask" and approval is not True:
                    self.pending = call
                    return self.stop(call.step, "approval_required", call, waiting=True)
                approval = None
                self.executed += 1
                try:
                    value = call.execute()
                    # Projection hook: external outputs can only contribute known safe fields to JSONL.
                    safe_result = call.summarize(value)
                except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, KeyError) as exc:
                    reason = "tool_error"
                    if call.name == "choose_evidence":
                        reason = "model_unavailable"
                    elif call.name == "check_source_page":
                        reason = "source_unavailable"
                    elif isinstance(exc, ValueError) and str(exc) == "invalid_ecg_intervals":
                        reason = "invalid_ecg_intervals"
                    if call.external:
                        self.log(call, {"error": reason}, hook="trace_projection")
                    return self.stop(call.step, reason, call)
                self.log(call, safe_result, hook="trace_projection" if call.external else None)
                call = None
            except StopIteration:
                self.log(None, {"status": "complete"}, reason="complete")
                self.response["status"] = "complete"
                return self.response
            except Stop as stop:
                return self.stop(stop.step, stop.reason)
