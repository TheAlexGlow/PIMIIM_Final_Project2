"""Versioned guideline and drug-label tables used by the local MCP server."""
from .rag import DATA, load_json
from .schemas import choice, object_schema

CATALOG = load_json(DATA / "therapy-catalog.json")
MEDICINES = {item["id"]: item for item in CATALOG["options"]}
DOSE_EXCERPTS = {
    fragment_id: text for doc in load_json(DATA / "therapy-doses.json")
    for kind, fragment_id, _, text in doc["sections"] if kind == "dosage"
}
MEDICINE_NAMES = {
    **{key: item["name"] for key, item in MEDICINES.items()},
    "pimozide": "Пимозид", "thioridazine": "Тиоридазин",
    "fluvoxamine": "Флувоксамин", "ciprofloxacin": "Ципрофлоксацин",
    "maoi": "Ингибитор МАО, тип не указан", "irreversible-maoi": "Необратимый ингибитор МАО",
    "nonselective-irreversible-maoi": "Неселективный необратимый ингибитор МАО",
    "other": "Другое лекарство без указанного названия",
}
LABEL_IDS = {item["label"] for item in MEDICINES.values()}
MANUAL = ("Проверка использует загруженную подборку правил из инструкций Vidal.ru и РЛС. "
          "Отсутствие совпадений не подтверждает совместимость препаратов.")
FLAG_NAMES = {
    "maoi_type_unknown": "Для проверки этой пары уточните тип ингибитора МАО.",
    "crcl_missing": "Клиренс креатинина в мл/мин не указан. Проверка этого ограничения неполная.",
}
MAOI_SPECIFICITY = ("maoi", "irreversible-maoi", "nonselective-irreversible-maoi")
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
        "check_new_pairs": {"type": "boolean"},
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
        if severity not in item["severities"] or (stage == "review" and item["id"] == previous):
            continue
        option = {key: item[key] for key in ("id", "name", "group", "label", "dose")}
        option["dose_text"] = DOSE_EXCERPTS[option["dose"]]
        option["evidence"] = severity_id
        if stage == "review":
            option["strategy"] = "depression-switch-2024"
        options.append(option)
    return {"evidence": evidence, "options": options, "review_needed": False}


def medication_matches(rule, name):
    keys = (MAOI_SPECIFICITY[:MAOI_SPECIFICITY.index(name) + 1]
            if name in MAOI_SPECIFICITY else (name,))
    return rule.get("medication") in keys or (
        "medication_group" in rule and rule["medication_group"] == MEDICINES.get(name, {}).get("group"))


def rule_result(rule, peer=None):
    return {"id": rule["id"], "fragment": rule["fragment"], "text": rule["text"],
            "level": rule.get("level", "contraindicated"), "with": peer}


def check_medication_constraints(candidates, medications, crcl_ml_min=None, check_new_pairs=False):
    all_rules = CATALOG["rules"]
    peers = list(dict.fromkeys([*medications, *(candidates if check_new_pairs else [])]))
    results = []
    for name in candidates:
        option = MEDICINES[name]
        checks = [rule for rule in all_rules if rule["drug"] == name]
        matched = [
            rule_result(rule)
            for rule in checks
            if "crcl_below" in rule and crcl_ml_min is not None and crcl_ml_min < rule["crcl_below"]
        ]
        flags = []
        pair_keys = {rule["medication"] for rule in checks if "medication" in rule}
        unchecked_pairs = []
        for peer in peers:
            if peer == name:
                continue
            known = [rule for rule in checks if medication_matches(rule, peer)]
            known += [rule for rule in all_rules if rule["drug"] == peer and medication_matches(rule, name)]
            if known:
                matched.extend(rule_result(rule, peer) for rule in known)
            else:
                unchecked_pairs.append(peer)
        if any(medication in MAOI_SPECIFICITY[:-1] for medication in unchecked_pairs) and pair_keys.intersection(MAOI_SPECIFICITY):
            flags.append("maoi_type_unknown")
        if name == "duloxetine" and crcl_ml_min is None:
            flags.append("crcl_missing")
        already_listed = name in medications
        if any(match["level"] == "contraindicated" for match in matched):
            status = "contraindicated"
        elif already_listed:
            status = "already_listed"
        elif matched:
            status = "caution"
        elif unchecked_pairs or flags:
            status = "incomplete"
        else:
            status = "no_match"
        results.append({"id": name, "name": option["name"], "label": option["label"],
                        "status": status, "matches": matched, "flags": flags,
                        "unchecked_pairs": unchecked_pairs, "already_listed": already_listed})
    return {"checks": results}
