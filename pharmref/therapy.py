"""Versioned guideline and drug-label tables used by the local MCP server."""
from .rag import DATA, load_json
from .schemas import choice, object_schema

CATALOG = load_json(DATA / "therapy-catalog.json")
MEDICINES = {item["id"]: item for item in CATALOG["options"]}
MEDICINE_NAMES = {
    **{key: item["name"] for key, item in MEDICINES.items()},
    "pimozide": "Пимозид", "thioridazine": "Тиоридазин",
    "fluvoxamine": "Флувоксамин", "ciprofloxacin": "Ципрофлоксацин",
    "maoi": "Ингибитор МАО, тип не указан", "irreversible-maoi": "Необратимый ингибитор МАО",
    "nonselective-irreversible-maoi": "Неселективный необратимый ингибитор МАО",
    "other": "Другое лекарство вне справочника",
}
LABEL_IDS = {item["label"] for item in MEDICINES.values()}
MANUAL = "Проверка охватывает только правила учебного каталога. Сверьте полную инструкцию и весь список назначений."
FLAG_NAMES = {
    "medication_outside_catalog": "В списке есть лекарство за пределами каталога взаимодействий.",
    "maoi_type_unknown": "Нужно уточнить тип ингибитора МАО.",
    "crcl_missing": "Клиренс креатинина в мл/мин не указан. Проверка этого ограничения неполная.",
    "already_listed": "Действующее вещество уже есть в списке текущих лекарств.",
}
MAX_OPTIONS = len(MEDICINES)
CLINICAL_SCHEMAS = {
    "find_treatment_options": object_schema({
        "stage": choice("initial", "review"),
        "severity": choice("mild", "moderate"),
        "review_adequate": {"type": "boolean"},
        "escalation_unsuitable": {"type": "boolean"},
        "previous": choice("unknown", *MEDICINES),
    }, ("stage", "severity", "review_adequate", "escalation_unsuitable", "previous")),
    "check_medication_constraints": object_schema({
        "candidates": {"type": "array", "items": choice(*MEDICINES), "minItems": 1,
                       "maxItems": MAX_OPTIONS, "uniqueItems": True},
        "medications": {"type": "array", "items": choice(*MEDICINE_NAMES), "maxItems": 20,
                        "uniqueItems": True},
        "crcl_ml_min": {"type": "number", "minimum": 0, "maximum": 400},
    }, ("candidates", "medications")),
}


def find_treatment_options(stage, severity, review_adequate, escalation_unsuitable, previous):
    severity_id = {"mild": "depression-mild-2024", "moderate": "depression-moderate-2024"}[severity]
    evidence = [severity_id] if stage == "initial" else ["depression-review-2024"]
    options = [
        {"id": "psychotherapy", "name": "Психотерапия", "group": "Немедикаментозный вариант",
         "evidence": "depression-psychotherapy-2024"},
    ]
    if stage == "initial":
        evidence.append("depression-psychotherapy-2024")
    elif review_adequate and escalation_unsuitable:
        evidence += ["depression-switch-2024", severity_id, "depression-psychotherapy-2024"]
    else:
        return {"evidence": evidence, "options": [], "review_needed": True}

    for item in MEDICINES.values():
        if severity not in item["severities"] or item["id"] == previous:
            continue
        option = {key: item[key] for key in ("id", "name", "group", "label")}
        option["evidence"] = severity_id
        if stage == "review":
            option["strategy"] = "depression-switch-2024"
        options.append(option)
    return {"evidence": evidence, "options": options, "review_needed": False}


def check_medication_constraints(candidates, medications, crcl_ml_min=None):
    meds = set(medications)
    if "nonselective-irreversible-maoi" in meds:
        meds.add("irreversible-maoi")
    if "irreversible-maoi" in meds:
        meds.add("maoi")
    results = []
    for name in candidates:
        option = MEDICINES[name]
        checks = [rule for rule in CATALOG["rules"] if rule["drug"] == name]
        matched = [
            {"id": rule["id"], "fragment": rule["fragment"], "text": rule["text"]}
            for rule in checks
            if rule.get("medication") in meds
            or ("crcl_below" in rule and crcl_ml_min is not None and crcl_ml_min < rule["crcl_below"])
        ]
        flags = []
        if "other" in meds:
            flags.append("medication_outside_catalog")
        # A known medication name can still be outside this candidate's pairwise rule coverage.
        pair_keys = {rule["medication"] for rule in checks if "medication" in rule}
        uncovered = set(medications) - {"other", name}
        if "nonselective-irreversible-maoi" in uncovered and pair_keys & {
            "maoi", "irreversible-maoi", "nonselective-irreversible-maoi"
        }:
            uncovered.discard("nonselective-irreversible-maoi")
        if "irreversible-maoi" in uncovered and pair_keys & {"maoi", "irreversible-maoi"}:
            uncovered.discard("irreversible-maoi")
        if uncovered - pair_keys:
            if "medication_outside_catalog" not in flags:
                flags.append("medication_outside_catalog")
        if "maoi" in meds and name in {"sertraline", "escitalopram"} and not pair_keys & meds:
            flags.append("maoi_type_unknown")
        if name == "duloxetine" and crcl_ml_min is None:
            flags.append("crcl_missing")
        if name in meds:
            flags.append("already_listed")
        status = "contraindicated" if matched else "incomplete" if flags else "no_match"
        results.append({"id": name, "name": option["name"], "label": option["label"],
                        "status": status, "matches": matched, "flags": flags})
    return {"checks": results}
