"use strict";

const byId = (id) => document.getElementById(id);
let waiting = false;
let busy = false;
let active = null;
let latest = null;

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
    for (const id of ["hits", "trace"]) {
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
        detail.append(node("summary", fragment.heading + " · " + fragment.score.toFixed(3)));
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

function renderRun(container, run) {
    container.className = "message assistant " + run.status;
    container.replaceChildren();
    waiting = run.status === "waiting";
    latest = run.run_id;
    if (run.stop) {
        container.append(node("p", run.stop.message));
        container.append(node("p", "Шаг " + run.stop.step + " · " + run.stop.reason, "result-meta"));
    }
    for (const answer of run.answer) {
        container.append(node("p", answer.text));
        const citation = node("a", "[" + answer.id + "] · " + answer.version);
        citation.href = "#fragment-" + answer.id;
        citation.addEventListener("click", (event) => {
            event.preventDefault();
            renderEvidence(run);
            selectTab("hits");
            const fragment = byId("fragment-" + answer.id);
            fragment.open = true;
            fragment.scrollIntoView({block: "nearest"});
            fragment.querySelector("summary").focus();
        });
        container.append(citation);
    }
    for (const source of run.external_sources) {
        if (!run.stop) {
            container.append(node("p", source.verified_title ? "Карточка найдена у источника." : "Заголовок карточки не удалось подтвердить."));
        }
        container.append(sourceLink(source.source, source.url));
    }
    const actions = node("div", "", "actions");
    if (waiting) {
        for (const [label, approve] of [["Подтвердить", true], ["Отклонить", false]]) {
            actions.append(button(label, () => requestRun("/api/approve", {approve, run_id: run.run_id}, container),
                approve ? "primary" : "secondary"));
        }
    } else {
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
    byId("chat").scrollTop = byId("chat").scrollHeight;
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
document.querySelectorAll(".example").forEach((item) => item.addEventListener("click", () => ask(item.dataset.query)));
byId("tab-hits").addEventListener("click", () => selectTab("hits"));
byId("tab-trace").addEventListener("click", () => selectTab("trace"));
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
    byId("model").checked = config.model_ready;
    byId("model").dispatchEvent(new Event("change"));
}).catch(() => {});
