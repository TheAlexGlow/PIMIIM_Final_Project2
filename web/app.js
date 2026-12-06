"use strict";

const byId = (id) => document.getElementById(id);
let waiting = false;
let busy = false;
let active = null;
let latest = null;
let medicines = {};
let candidates = [];
const caseInfo = {
    adult: ["Взрослый пациент", {unknown: "Уточнить", yes: "Да", no: "Нет"}],
    diagnosis: ["Диагноз, указанный врачом", {unknown: "Уточнить", episode: "Депрессивный эпизод", recurrent: "Рекуррентное депрессивное расстройство", other: "Другой диагноз"}],
    severity: ["Тяжесть", {unknown: "Уточнить", mild: "Лёгкая", moderate: "Умеренная", severe: "Тяжёлая"}],
    stage: ["Этап", {unknown: "Уточнить", initial: "Первичный выбор", review: "Пересмотр терапии"}],
};
const symptoms = {low_mood: "Сниженное настроение", anhedonia: "Потеря интереса", sleep: "Нарушение сна",
    fatigue: "Утомляемость", anxiety: "Тревога", appetite: "Изменение аппетита"};
const routeNames = {
    find_treatment_options: "Поиск вариантов терапии",
    check_medication_constraints: "Проверка лекарственного варианта",
    calculate_qtcf: "Расчёт QTc по Фридериции",
    lookup_label_row: "Поиск по инструкции",
    reference_search: "Справочный поиск",
    outside_scope: "Запрос вне темы",
};

function node(tag, value = "", className = "") {
    const element = document.createElement(tag);
    element.textContent = value;
    if (className) element.className = className;
    return element;
}

function sourceLink(text, url) {
    const element = node("a", text);
    element.href = url;
    element.target = "_blank";
    element.rel = "noopener noreferrer";
    return element;
}

function button(text, onClick, className = "secondary") {
    const element = node("button", text, className);
    element.type = "button";
    element.addEventListener("click", onClick);
    return element;
}

async function post(path, payload) {
    const response = await fetch(path, {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify(payload),
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error);
    return result;
}

function lock(value) {
    busy = value;
    byId("submit").disabled = busy || waiting;
    byId("question").disabled = busy || waiting;
    byId("reset").disabled = busy;
    document.querySelectorAll(".example, .actions button").forEach((item) => {
        item.disabled = busy || (item.classList.contains("example") && waiting);
    });
}

function selectTab(name) {
    for (const id of ["hits", "trace", "guide"]) {
        byId("tab-" + id).setAttribute("aria-selected", String(id === name));
        byId(id).hidden = id !== name;
    }
}

function renderEvidence(run) {
    const hits = byId("hits");
    const events = byId("events");
    hits.replaceChildren();
    events.replaceChildren();
    if (run.search_query) hits.append(node("p", "Поисковый запрос: " + run.search_query, "hint"));
    for (const fragment of run.hits) {
        const detail = node("details", "", "fragment");
        detail.id = "fragment-" + fragment.id;
        const score = typeof fragment.score === "number" ? fragment.score.toFixed(3) : "Источник правила";
        detail.append(node("summary", fragment.heading + " · " + score));
        detail.append(node("p", fragment.id + " · " + fragment.version, fragment.current ? "" : "archive"));
        detail.append(node("p", fragment.text));
        detail.append(sourceLink(fragment.source, fragment.url));
        detail.open = !fragment.current || run.answer.some((answer) => answer.id === fragment.id);
        hits.append(detail);
    }
    if (!run.hits.length) hits.append(node("p", "Подходящих фрагментов в этом обороте нет.", "hint"));
    for (const entry of run.trace) {
        const detail = node("details", "", "event");
        const suffix = entry.stop_reason ? " · " + entry.stop_reason : "";
        detail.append(node("summary", entry.turn + ". " + entry.step + " · " + entry.tool + suffix));
        detail.append(node("pre", JSON.stringify(entry, null, 2)));
        detail.open = Boolean(entry.stop_reason && entry.stop_reason !== "complete");
        events.append(detail);
    }
    byId("download").disabled = !run.trace.length;
    active = run;
}

function citationLink(run, fragmentId, title = fragmentId) {
    const citation = node("a", title);
    citation.href = "#fragment-" + fragmentId;
    citation.addEventListener("click", (event) => {
        event.preventDefault();
        renderEvidence(run);
        selectTab("hits");
        const fragment = byId("fragment-" + fragmentId);
        if (fragment) {
            fragment.open = true;
            fragment.scrollIntoView({block: "nearest"});
            fragment.querySelector("summary").focus();
        }
    });
    return citation;
}

function caseEditor(run) {
    const draft = structuredClone(run.case_draft);
    const element = node("section", "", "case-card");
    const choosingTherapy = run.routing.tool === "find_treatment_options";
    element.append(node("h3", "Карточка случая"));
    const grid = node("div", "", "case-grid");
    const severityHint = node("p", "Подбор для тяжёлой степени недоступен. После подтверждения можно открыть соответствующий раздел рекомендаций.", "hint");
    severityHint.hidden = draft.severity !== "severe";
    const medicineOptions = {unknown: "Уточнить", ...Object.fromEntries(candidates.map((id) => [id, medicines[id]]))};

    function select(key, title, values) {
        const label = node("label", "", "case-field");
        label.append(node("span", title));
        const control = node("select");
        for (const [value, text] of Object.entries(values)) {
            const option = node("option", text);
            option.value = value;
            control.append(option);
        }
        control.value = draft[key];
        control.addEventListener("change", () => {
            draft[key] = control.value;
            if (key === "stage" && reviewFields) reviewFields.hidden = control.value !== "review";
            if (key === "severity") severityHint.hidden = control.value !== "severe";
        });
        label.append(control);
        return label;
    }

    function checkbox(key, labelText) {
        const label = node("label", "", "case-check");
        const control = node("input");
        control.type = "checkbox";
        control.checked = draft[key];
        control.addEventListener("change", () => { draft[key] = control.checked; });
        label.append(control, node("span", labelText));
        return label;
    }

    let reviewFields = null;
    if (choosingTherapy) {
        for (const [key, [title, options]] of Object.entries(caseInfo)) {
            grid.append(select(key, title, options));
        }
    } else {
        grid.append(select("candidate", "Проверяемое действующее вещество", medicineOptions));
    }
    const crcl = node("label", "", "case-field");
    crcl.append(node("span", "Клиренс креатинина, мл/мин"));
    const value = node("input");
    Object.assign(value, {type: "number", min: "0", max: "400", step: "any", placeholder: "Нет данных"});
    if (draft.crcl_ml_min >= 0) value.value = draft.crcl_ml_min;
    value.addEventListener("input", () => {
        draft.crcl_ml_min = value.value === "" ? -1 : Number(value.value);
    });
    crcl.append(value);
    grid.append(crcl);
    element.append(grid);
    if (choosingTherapy) element.append(severityHint);
    if (draft.symptoms.length) {
        element.append(node("p", "Распознано в тексте: " + draft.symptoms.map((key) => symptoms[key]).join(", "), "hint"));
    }

    const drugs = node("details", "", "case-medications");
    const summary = node("summary");
    const refreshSummary = () => {
        summary.textContent = draft.medications.length
            ? "Текущие препараты: " + draft.medications.map((id) => medicines[id]).join(", ")
            : "Текущие препараты: список пуст";
    };
    refreshSummary();
    drugs.append(summary);
    const list = node("div", "", "case-grid");
    for (const [id, title] of Object.entries(medicines)) {
        const label = node("label", "", "case-check");
        const control = node("input");
        control.type = "checkbox";
        control.checked = draft.medications.includes(id);
        control.addEventListener("change", () => {
            draft.medications = control.checked
                ? [...draft.medications, id] : draft.medications.filter((name) => name !== id);
            draft.medications_confirmed = false;
            confirmation.querySelector("input").checked = false;
            refreshSummary();
        });
        label.append(control, node("span", title));
        list.append(label);
    }
    drugs.append(list);
    const confirmation = checkbox("medications_confirmed", "Подтверждаю список текущих лекарств, включая пустой список.");
    element.append(drugs, confirmation);
    if (choosingTherapy) {
        element.append(checkbox("diagnosis_confirmed", "Диагноз указан и подтверждён врачом."));
        element.append(checkbox("screening_confirmed", "Проверены острые риски, психотические и смешанные симптомы, беременность/лактация. Случай входит в амбулаторный сценарий."));
        reviewFields = node("div", "", "review-fields");
        reviewFields.hidden = draft.stage !== "review";
        reviewFields.append(select("previous", "Предыдущий препарат", medicineOptions));
        reviewFields.append(checkbox("review_adequate", "Для пересмотра проверены диагноз, адекватность курса и приверженность."));
        reviewFields.append(checkbox("escalation_unsuitable", "По оценке врача увеличение дозы нецелесообразно."));
        element.append(reviewFields);
    }
    return {element, draft, valid: () => value.reportValidity()};
}

function therapyTable(run) {
    const section = node("section", "", "therapy-panel");
    section.append(node("h3", run.routing.tool === "find_treatment_options" ? "Варианты для рассмотрения" : "Результат проверки"));
    if (run.review_needed) {
        section.append(node("p", "Показан раздел о повторной оценке курса. Для ветки смены подтвердите проверку курса и укажите, что увеличение дозы нецелесообразно."));
    }
    if (run.therapy.rows.length) {
        const table = node("table", "", "therapy-table");
        const header = node("tr");
        for (const label of ["Вариант", "Результат проверки", "Источники"]) {
            const cell = node("th", label);
            cell.scope = "col";
            header.append(cell);
        }
        table.createTHead().append(header);
        const body = table.createTBody();
        for (const row of run.therapy.rows) {
            const line = body.insertRow();
            line.className = row.status_key;
            const medicine = line.insertCell();
            medicine.append(node("strong", row.name), node("p", row.group, "hint"));
            const check = line.insertCell();
            check.append(node("strong", row.status));
            if (row.current_note) check.append(node("p", row.current_note, "hint"));
            for (const text of row.conditions) check.append(node("p", text, "hint"));
            if (row.unchecked_pairs.length) {
                const coverage = node("p", "", "hint");
                coverage.append(node("strong", "В загруженной базе нет правила для пары с "));
                coverage.append(document.createTextNode(row.unchecked_pairs.join(", ") + "."));
                check.append(coverage);
            }
            const references = line.insertCell();
            for (const id of row.references) references.append(citationLink(run, id));
        }
        section.append(table);
    }
    section.append(node("p", run.therapy.notice, "hint"));
    return section;
}

function renderRun(container, run) {
    container.className = "message assistant " + run.status;
    container.replaceChildren();
    waiting = run.status === "waiting";
    latest = run.run_id;
    const editingCase = waiting && run.stop?.step === "review_case" && run.case_draft;
    if (run.routing) {
        const routing = run.routing.source === "qwen_model" ? "Маршрут Qwen" : "Маршрут по правилам";
        container.append(node("p", routing + " · " + (routeNames[run.routing.tool] ?? run.routing.tool), "result-meta"));
    }
    if (run.stop && !editingCase) {
        container.append(node("p", run.stop.message));
        container.append(node("p", "Шаг " + run.stop.step + " · " + run.stop.reason, "result-meta"));
    }
    if (run.case_missing?.length) {
        const missing = node("ul", "", "missing-fields");
        run.case_missing.forEach((field) => missing.append(node("li", field)));
        container.append(missing);
    }
    if (run.therapy) container.append(therapyTable(run));
    const evidenceText = run.therapy ? node("details", "", "answer-evidence") : container;
    if (run.therapy) evidenceText.append(node("summary", "Тексты обоснований и правил"));
    for (const answer of run.answer) {
        evidenceText.append(node("p", answer.text));
        evidenceText.append(citationLink(run, answer.id, "[" + answer.id + "] · " + answer.version));
    }
    if (run.therapy) container.append(evidenceText);
    for (const source of run.external_sources) {
        if (!run.stop) {
            container.append(node("p", source.verified_title ? "Карточка найдена у источника." : "Заголовок карточки не удалось подтвердить."));
        }
        container.append(sourceLink(source.source, source.url));
    }
    const actions = node("div", "", "actions");
    if (editingCase) {
        const editor = caseEditor(run);
        container.append(editor.element);
        actions.append(button("Подтвердить и продолжить", () => {
            if (editor.valid()) requestRun("/api/approve", {approve: true, run_id: run.run_id, case: editor.draft}, container);
        }, "primary"));
        actions.append(button("Отменить", () => requestRun("/api/approve", {approve: false, run_id: run.run_id}, container)));
    } else if (waiting) {
        for (const [label, approve] of [["Подтвердить", true], ["Отклонить", false]]) {
            actions.append(button(label, () => requestRun("/api/approve", {approve, run_id: run.run_id}, container),
                approve ? "primary" : "secondary"));
        }
    } else {
        if (run.stop?.reason === "case_incomplete" || run.therapy) {
            const label = run.therapy ? "Изменить карточку и сравнить" : "Исправить карточку";
            actions.append(button(label, () => {
                if (latest === run.run_id) requestRun("/api/review", {run_id: run.run_id}, container);
            }));
        }
        actions.append(button("Показать фрагменты и трассу", () => {
            renderEvidence(run);
            selectTab(run.stop ? "trace" : "hits");
        }));
        if (run.can_check_source) {
            actions.append(button("Поиск у источника", () => {
                if (latest !== run.run_id || busy || waiting) return;
                const external = node("article", "", "message assistant");
                byId("chat").append(external);
                requestRun("/api/source", {}, external);
            }));
        }
    }
    container.append(actions);
    renderEvidence(run);
    selectTab(run.stop ? "trace" : "hits");
    if (editingCase || run.therapy) {
        container.scrollIntoView({block: "start"});
    } else {
        byId("chat").scrollTop = byId("chat").scrollHeight;
    }
}

async function requestRun(path, payload, output) {
    if (busy) return;
    lock(true);
    const old = [...output.childNodes];
    output.replaceChildren(node("p", "Выполняется запрос…"));
    try {
        renderRun(output, await post(path, payload));
    } catch (error) {
        output.replaceChildren(...old, node("p", error.message, "result-meta"));
    } finally {
        lock(false);
    }
}

function ask(question) {
    if (!question || busy || waiting) return;
    byId("welcome")?.remove();
    const user = node("article", "", "message user");
    user.append(node("p", question));
    const output = node("article", "", "message assistant");
    byId("chat").append(user, output);
    byId("question").value = "";
    requestRun("/api/chat", {
        question, top_k: Number(byId("top-k").value), threshold: Number(byId("threshold").value),
        model: byId("model").checked,
    }, output);
    byId("chat").scrollTop = byId("chat").scrollHeight;
}

byId("form").addEventListener("submit", (event) => {
    event.preventDefault();
    ask(byId("question").value.trim());
});
document.querySelectorAll(".example").forEach((item) => item.addEventListener("click", () => {
    if (!item.dataset.demo) return ask(item.dataset.query);
    if (busy || waiting) return;
    byId("welcome")?.remove();
    const user = node("article", item.textContent, "message user");
    const output = node("article", "", "message assistant");
    byId("chat").append(user, output);
    requestRun("/api/demo", {scenario: item.dataset.demo}, output);
}));
byId("tab-hits").addEventListener("click", () => selectTab("hits"));
byId("tab-trace").addEventListener("click", () => selectTab("trace"));
byId("tab-guide").addEventListener("click", () => selectTab("guide"));
for (const id of ["top-k", "threshold"]) {
    byId(id).addEventListener("input", () => {
        byId(id + "-value").value = id === "threshold" ? Number(byId(id).value).toFixed(2) : byId(id).value;
    });
}
byId("download").addEventListener("click", () => {
    if (!active) return;
    const data = active.trace.map((event) => JSON.stringify(event)).join("\n") + "\n";
    const url = URL.createObjectURL(new Blob([data], {type: "application/x-ndjson"}));
    const link = node("a");
    link.download = active.run_id + ".jsonl";
    link.href = url;
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 300);
});
byId("reset").addEventListener("click", async () => {
    if (busy) return;
    lock(true);
    try {
        await post("/api/reset", {});
        location.reload();
    } catch (error) {
        byId("chat").append(node("p", error.message, "result-meta"));
    } finally {
        lock(false);
    }
});
byId("model").addEventListener("change", () => {
    byId("engine").textContent = byId("model").checked ? "Локальный Qwen" : "Поиск по корпусу";
});
fetch("/api/config").then((response) => response.json()).then((config) => {
    medicines = config.medicines;
    candidates = config.candidates;
    byId("model").checked = config.model_ready;
    byId("model").dispatchEvent(new Event("change"));
}).catch(() => {});
