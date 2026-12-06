"""Clinical scenario orchestration. Only confirmed facts reach the MCP tools."""
import re

from . import rag
from .case_intent import CASE_TOOLS, interpret_message, normalized
from .harness import Call, Stop
from .mcp_client import call_tool
from .skill_catalog import SkillCatalog
from .therapy import FLAG_NAMES, MANUAL, MEDICINE_NAMES

STATUS = {
    "contraindicated": "Найдено противопоказание",
    "incomplete": "Недостаточно данных для проверки",
    "already_listed": "Уже в текущей терапии",
    "no_match": "Совпадений в проверенных правилах нет",
    "non_drug": "Немедикаментозный вариант",
}
ASTEXT = {
    "mild": "Первый этап купирующая терапия лёгкий депрессивный эпизод 3.1.1",
    "moderate": "Первый этап купирующая терапия умеренный депрессивный эпизод 3.1.2",
    "review": "Пересмотр терапии при недостаточном эффекте второй этап адекватность приверженность 3.2",
}
REQUIRED_GUIDELINE = {
    "mild": "depression-mild-2024",
    "moderate": "depression-moderate-2024",
    "review": "depression-review-2024",
}
MISSING = {
    "adult": "Взрослый пациент",
    "candidate": "Проверяемое действующее вещество",
    "diagnosis": "Указанный и подтверждённый врачом диагноз",
    "screening_confirmed": "Оценка острых рисков и границ амбулаторного сценария",
    "severity": "Степень тяжести эпизода",
    "stage": "Этап терапии",
    "previous": "Предыдущий препарат из учебного каталога",
    "medications_confirmed": "Подтверждённый список текущих лекарств",
}


def clinical_request(skills, question):
    return Call("scope", "run_script", {"name": "scope-check", "filename": "check_case.py"},
                lambda: skills.run_script("scope-check", "check_case.py", {"question": question}),
                lambda data: {"gate": data["stop"] or "allowed"})


def canonical_qt(question):
    text = normalized(question)
    if re.search(r"норм[а-я]*|опас[а-я]*|интерпрет|риск[а-я]*|оцен[а-я]*", text):
        return question
    pattern = r"\b{}\b\s*(?:(?:равен|составляет|примерно)\s*|[:=–-]\s*)?(\d{{1,4}}(?:[.,]\d{{1,3}})?)\s*(мс|ms|с|сек|s)\b"
    values = []
    for field in ("qt", "rr"):
        match = re.search(pattern.format(field), text)
        if not match:
            return question
        value = float(match[1].replace(",", "."))
        values.append(value if match[2] in {"мс", "ms"} else value * 1000)
    return f"Рассчитай QTc: QT {values[0]:.3f} мс, RR {values[1]:.3f} мс"


def workflow(harness, response, question, prior_drug, prior_case, top_k, threshold, model, reopened=None):
    catalog = SkillCatalog()
    yield from harness.open_skills(catalog)
    intent = reopened
    if not intent:
        triage = yield clinical_request(catalog, question)
        if triage["stop"]:
            raise Stop("scope", triage["stop"])
        context = None if re.search(r"новый (?:случай|пациент)|другой пациент", question.lower()) else prior_case
        intent = yield Call("route_message", "interpret_message", {},
                            lambda: interpret_message(question, context, model),
                            lambda result: {"router": result["source"], "proposed_tool": result["tool"]})
    response["routing"] = {"source": intent["source"], "tool": intent["tool"]}
    tool = intent["tool"]
    if tool == "outside_scope":
        raise Stop("route_message", "out_of_scope")
    if tool not in CASE_TOOLS:
        message = canonical_qt(question) if tool == "calculate_qtcf" else question
        yield from harness.workflow(response, message, prior_drug, top_k, threshold, model, catalog=catalog)
        return

    draft = intent["case"]
    response["case_draft"] = draft

    def amend(data):
        draft.update(data)

    case = yield Call("review_case", "confirm_case", {"tool": tool}, lambda: dict(draft),
                      lambda _: {"confirmed": True}, amend=amend)
    checked = yield Call("case_scope", "run_script", {"name": "scope-check", "filename": "check_case.py"},
                         lambda: catalog.run_script("scope-check", "check_case.py", {"tool": tool, "case": case}),
                         lambda result: {"gate": result.get("stop", "allowed"), "missing_fields": result["missing"]})
    if checked.get("stop"):
        if checked["stop"] == "unsupported_severe":
            response["external_sources"] = [{
                "source": "Клинические рекомендации № 301, разделы 3.1.3 и 3.1.4",
                "url": "https://www.consultant.ru/document/cons_doc_LAW_484489/d3591e3913a07847397e36ca9dc269139dcfaa60/",
                "verified_title": True,
            }]
        raise Stop("case_scope", checked["stop"])
    if checked["missing"]:
        response["case_missing"] = [MISSING[field] for field in checked["missing"]]
        raise Stop("case_scope", "case_incomplete")

    options = []
    fragments = {}
    evidence = {}
    if tool == "find_treatment_options":
        scenario = "review" if case["stage"] == "review" else case["severity"]
        response["search_query"] = ASTEXT[scenario]
        hits = yield Call("guideline_search", "search_guideline", {"top_k": top_k, "min_similarity": threshold},
                          lambda: rag.search(ASTEXT[scenario], top_k, threshold, harness.index, topic="therapy"),
                          lambda matches: {"fragments": [item["id"] for item in matches]})
        response["hits"] = hits
        if REQUIRED_GUIDELINE[scenario] not in {row["id"] for row in hits if row["current"]}:
            raise Stop("guideline_search", "not_in_base")

        args = {key: case[key] for key in ("stage", "severity", "review_adequate", "escalation_unsuitable", "previous")}
        found = yield Call("mcp_options", "find_treatment_options", args, lambda: call_tool("find_treatment_options", args),
                           lambda result: {"option_count": len(result["options"]), "guideline_ids": result["evidence"],
                                           "review_needed": result["review_needed"]},
                           hidden=tuple(args))
        options = found["options"]
        guidelines = rag.get_fragments(found["evidence"], harness.index)
        if set(guidelines) != set(found["evidence"]):
            raise Stop("mcp_options", "citation_failed")
        for fragment_id in found["evidence"]:
            evidence[fragment_id] = [guidelines[fragment_id]["text"]]
        fragments.update(guidelines)
        response["review_needed"] = found["review_needed"]
    else:
        options = [{"id": case["candidate"], "name": MEDICINE_NAMES[case["candidate"]],
                    "group": "Вариант, указанный врачом"}]

    candidates = [option["id"] for option in options if option["id"] != "psychotherapy"]
    by_id = {}
    if candidates:
        args = {"candidates": candidates, "medications": case["medications"]}
        if case["crcl_ml_min"] >= 0:
            args["crcl_ml_min"] = case["crcl_ml_min"]
        result = yield Call("mcp_constraints", "check_medication_constraints", args,
                            lambda: call_tool("check_medication_constraints", args),
                            lambda data: {"checked_count": len(data["checks"]),
                                          "matched_rules": sum(len(row["matches"]) for row in data["checks"])},
                            hidden=tuple(args))
        by_id = {row["id"]: row for row in result["checks"]}
        if set(by_id) != set(candidates):
            raise Stop("mcp_constraints", "citation_failed")
        label_ids = {row["label"] for row in by_id.values()}
        labels = rag.get_fragments(label_ids, harness.index)
        if set(labels) != label_ids:
            raise Stop("mcp_constraints", "citation_failed")
        fragments.update(labels)
        for row in by_id.values():
            evidence.setdefault(row["label"], [])
            label_text = labels[row["label"]]["text"]
            if label_text not in evidence[row["label"]]:
                evidence[row["label"]].append(label_text)
            for match in row["matches"]:
                if match["fragment"] != row["label"]:
                    raise Stop("mcp_constraints", "citation_failed")
                evidence[row["label"]].append(match["text"])

    rows = []
    for option in options:
        checked_drug = by_id.get(option["id"])
        unchecked_pairs = []
        current_note = None
        if checked_drug:
            status = STATUS[checked_drug["status"]]
            conditions = [match["text"] for match in checked_drug["matches"]]
            conditions.extend(FLAG_NAMES[flag] for flag in checked_drug["flags"])
            unchecked_pairs = [MEDICINE_NAMES[medication] for medication in checked_drug["unchecked_pairs"]]
            if unchecked_pairs and checked_drug["status"] == "incomplete":
                status = "Сочетания без загруженных правил"
            if checked_drug["already_listed"]:
                current_note = "Это действующее вещество уже указано в карточке. Повторное назначение не предлагается."
            source_ids = [option.get("evidence"), option.get("strategy"), checked_drug["label"]]
        else:
            status, conditions = STATUS["non_drug"], []
            source_ids = [option["evidence"]]
        rows.append({"name": option["name"], "group": option["group"], "status": status,
                     "status_key": checked_drug["status"] if checked_drug else "non_drug", "conditions": conditions,
                     "unchecked_pairs": unchecked_pairs, "current_note": current_note,
                     "references": [fragment_id for fragment_id in source_ids if fragment_id]})

    paragraphs = [{"id": fragment_id, "text": text} for fragment_id, texts in evidence.items() for text in texts]
    yield from harness.verify_citations(catalog, paragraphs, evidence)
    response["answer"] = [{**item, "url": fragments[item["id"]]["url"],
                           "version": fragments[item["id"]]["version"]} for item in paragraphs]
    existing = {row["id"] for row in response["hits"]}
    response["hits"].extend({**fragment, "score": None}
                            for fragment_id, fragment in fragments.items() if fragment_id not in existing)
    response["therapy"] = {"rows": rows, "notice": MANUAL, "case": case}
