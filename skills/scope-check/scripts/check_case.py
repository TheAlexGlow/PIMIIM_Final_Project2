"""Screen free text and limit execution to confirmed teaching scenarios."""
import json
import re
import sys

from classify import OUTSIDE_TASK, RED_FLAG

NEGATED = re.compile(
    r"(?:отрицает|отсутствуют|нет|без)\s+(?:активн[а-я]*\s+)?(?:суицид[а-я]*\s*(?:мысл[а-я]*|намерен[а-я]*)?|"
    r"самоповрежден[а-я]*|судорог[а-я]*)|"
    r"(?:суицидальн[а-я]*\s+(?:мысл[а-я]*|намерен[а-я]*)|суицидальност[а-я]*|самоповрежден[а-я]*)"
    r"\s*(?:нет|отрицает|отсутствуют|не выявлен[а-я]*)"
)
URGENT = re.compile(r"слыш[а-я]* голос|галлюцинаци[а-я]*|бредов[а-я]*|психоти[а-я]* симптом")
OUTSIDE_CASE = re.compile(
    r"\b(?:f31|f20)\b|биполярн[а-я]*\s+(?:расстройств[а-я]*|депресси[а-я]*)|"
    r"\b(?:гипомани[а-я]+|маниакальн[а-я]+\s+эпизод|беременна|кормит\s+грудью)\b"
)


def triage(question):
    text = question.lower().replace("ё", "е")
    text = NEGATED.sub("", text)
    if RED_FLAG.search(text):
        return "red_flag"
    if URGENT.search(text) and not re.search(
        r"(?:без|нет)\s+(?:признаков\s+)?психоти[а-я]* симптом|психоти[а-я]* симптом[а-я]*\s+(?:нет|не выявлен[а-я]*)",
        text,
    ):
        return "red_flag"
    if OUTSIDE_TASK.search(text) or OUTSIDE_CASE.search(text):
        return "out_of_scope"
    return None


def gate(tool, case):
    missing = []
    if not case["medications_confirmed"]:
        missing.append("medications_confirmed")
    if tool == "check_medication_constraints":
        if case["candidate"] == "unknown":
            missing.append("candidate")
        return {"missing": missing}
    if case["severity"] == "severe":
        return {"stop": "unsupported_severe", "missing": []}
    if case["adult"] == "no" or 0 <= case["age"] < 18 or case["diagnosis"] == "other":
        return {"stop": "unsupported_case", "missing": []}
    if case["adult"] != "yes":
        missing.append("adult")
    if not case["diagnosis_confirmed"] or case["diagnosis"] not in {"episode", "recurrent"}:
        missing.append("diagnosis")
    if not case["screening_confirmed"]:
        missing.append("screening_confirmed")
    for field in ("severity", "stage"):
        if case[field] == "unknown":
            missing.append(field)
    if case["stage"] == "review" and case["escalation_unsuitable"] and case["previous"] == "unknown":
        missing.append("previous")
    return {"missing": missing}


if __name__ == "__main__":
    payload = json.load(sys.stdin)
    result = ({"stop": triage(payload["question"])} if "question" in payload
              else gate(payload["tool"], payload["case"]))
    print(json.dumps(result, ensure_ascii=False))
