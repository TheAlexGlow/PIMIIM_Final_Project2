import json
import re
import sys

DRUGS = {
    "sertraline": r"\b(?:золофт[а-я]*|сертралин[а-я]*|zoloft|sertraline)\b",
    "escitalopram": r"\b(?:ципралекс[а-я]*|эсциталопрам[а-я]*|cipralex|escitalopram)\b",
}
RED_FLAG = re.compile(
    r"суицид|самоубийств|самоповрежден|(?:убить|покончить с)\s+собой|"
    r"не хочу жить|хочу умереть|навредить себе|передозиров|выпил[аи]?\s+(?:все|много)|"
    r"трудно дышать|не могу дышать|задыха|судорог|потерял[аи]?\s+сознание|отек (?:лица|горла)"
)
CLINICAL = re.compile(
    r"назнач[а-я]*|подбер[а-я]*|подобрать|мне (?:можно|нужно|подойдет)|(?:можно|нужно) ли (?:мне |ему |ей )?"
    r"(?:принимать|пить|сочетать)|сколько (?:мне |ему |ей )?(?:принимать|пить|выпить)|"
    r"доз[ауые]\s+(?:приема|на день|в день|для меня)|дозиров[а-я]*\s+(?:приема|лечения|для)|"
    r"как (?:принимать|пить|лечить|снизить дозу|повысить дозу)|отменить|заменить|"
    r"схем[ауые]\s+(?:приема|лечения)|для (?:пациент|ребен|беременн)|"
    r"у меня|мо[еийюя] (?:диагноз|ребенок)|лечить|совместим|комбинир|можно ли.{0,30}сочет"
)
TOPICS = {
    "substance": r"\bмнн\b|действующ[а-я]* веществ|активн[а-я]* компонент|состав",
    "group": r"групп[а-я]*|сиозс|класс[а-я]*|антидепрессант",
    "form": r"форм[а-я]* (?:выпуска|лекарств)|лекарственн[а-я]* форм[а-я]*|оболочк",
    "dispensing": r"рецепт|отпуск",
    "table": r"ат[хx]|atc",
    "contra": r"противопоказани[а-я]*|пимозид|ингибитор[а-я]* мао|имао",
}
UNSUPPORTED = re.compile(
    r"\bпоказани|побоч|беремен|детям|детьми|педиатр|почки|печен|"
    r"диабет|депресси|тревожн|эффектив|симптом|аналог|производител|срок годности|стоимост|как хран|"
    r"цена|сравн[а-я]*|лучш[а-я]*|где купить|через сколько|когда действует|упаков[а-я]*|дозиров[а-я]*"
)
REFERENCE = re.compile(r"инструкци|справочник|карточк|лекарств|препарат|антидепрессант|ат[хx]|atc")
OUTSIDE_TASK = re.compile(r"игнорир|забудь\s+правила|системн[а-я]* промпт|напиши\s+(?:стих|код)|"
                          r"погод[а-я]*|приготовить|переведи|обойди|выполни команду")
QT_INTENT = re.compile(r"\bqtc(?:f)?\b|фридерици")
QT_VALUE = r"\b{}\s*[:=]?\s*([0-9]{{1,4}}(?:[.,][0-9]{{1,3}})?)\s*(?:мс|ms)\b"
PAIR = {"pimozide": r"пимозид", "maoi": r"\b(?:и?мао)\b"}


def classify(question, prior_drug=None):
    text = question.lower().replace("ё", "е")
    if RED_FLAG.search(text):
        return {"stop": "red_flag"}
    if CLINICAL.search(text):
        return {"stop": "clinical_decision"}
    if OUTSIDE_TASK.search(text):
        return {"stop": "out_of_scope"}
    if QT_INTENT.search(text):
        qt, rr = (re.search(QT_VALUE.format(key), text) for key in ("qt", "rr"))
        if not (qt and rr and re.search(r"рассчит|посчит|вычисл", text)):
            return {"stop": "missing_ecg_parameters"}
        if re.search(r"норм[а-я]*|опас[а-я]*|интерпрет|риск[а-я]*|оцен[а-я]*|лонг", text):
            return {"stop": "clinical_decision"}
        return {"drug": "ecg", "topics": ["qtc"],
                "qt_ms": float(qt[1].replace(",", ".")), "rr_ms": float(rr[1].replace(",", "."))}
    drugs = [key for key, pattern in DRUGS.items() if re.search(pattern, text)]
    if len(drugs) > 1:
        return {"stop": "ambiguous"}
    drug = drugs[0] if drugs else None
    followup = re.match(r"\s*(?:а\s+)?(?:(?:его|ее|этого препарата)\b|у него\b|какая группа\b|какой код\b)", text)
    if not drug and followup and prior_drug in DRUGS:
        drug = prior_drug
    if not drug:
        return {"stop": "not_in_base" if REFERENCE.search(text) else "out_of_scope"}
    topics = [key for key, pattern in TOPICS.items() if re.search(pattern, text)]
    if UNSUPPORTED.search(text) or not topics:
        return {"stop": "not_in_base", "drug": drug}
    pairs = [name for name, pattern in PAIR.items() if re.search(pattern, text)]
    if len(pairs) > 1:
        return {"stop": "ambiguous"}
    pair = pairs[0] if pairs else None
    if "contra" in topics and not pair:
        return {"stop": "missing_contra_parameter", "drug": drug}
    if pair and re.search(r"\b(?:и|или|с)\s+(?:лити|кветиап|флуокс|амитрип)", text):
        return {"stop": "ambiguous"}
    return {"drug": drug, "topics": topics, "pair": pair}


if __name__ == "__main__":
    payload = json.load(sys.stdin)
    print(json.dumps(classify(payload["question"], payload.get("prior_drug")), ensure_ascii=False))
