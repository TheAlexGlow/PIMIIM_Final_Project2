from html.parser import HTMLParser
import json
import os
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from urllib.parse import urlsplit


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


OPENER = build_opener(ProxyHandler({}), NoRedirect())
PAGES = {
    "sertraline": ("Vidal.ru", "https://www.vidal.ru/drugs/zoloft-1", ("золофт", "zoloft")),
    "escitalopram": ("РЛС", "https://www.rlsnet.ru/drugs/cipraleks-24934", ("ципралекс", "cipralex")),
}


class PageTitle(HTMLParser):
    def __init__(self):
        super().__init__()
        self.in_title = False
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag == "title":
            self.in_title = True

    def handle_endtag(self, tag):
        if tag == "title":
            self.in_title = False

    def handle_data(self, data):
        if self.in_title:
            self.parts.append(data)


def check_source_page(drug):
    label, url, names = PAGES[drug]
    request = Request(url, headers={"User-Agent": "PharmRef-Educational/1.0"})
    with OPENER.open(request, timeout=5) as response:
        page = response.read(384_000).decode(response.headers.get_content_charset() or "utf-8", errors="replace")
    parser = PageTitle()
    parser.feed(page)
    title = "".join(parser.parts).lower()
    return {"source": label, "url": url, "verified_title": any(name in title for name in names)}


def structured_with_qwen(prompt, payload_data, schema, name="clinical_intent", max_tokens=460):
    """Request structured JSON from the loopback llama.cpp server."""
    base = os.environ.get("PHARMREF_MODEL_URL", "http://127.0.0.1:8088").rstrip("/")
    url = urlsplit(base)
    if url.scheme != "http" or url.hostname not in {"127.0.0.1", "localhost", "::1"} or url.username or url.query or url.fragment:
        raise ValueError("model_endpoint_rejected")
    model = os.environ.get("PHARMREF_MODEL_ID", "qwen2.5-3b-instruct")
    payload = {"model": model, "temperature": 0, "max_tokens": max_tokens, "stream": False,
               "response_format": {"type": "json_schema", "json_schema": {"name": name, "schema": schema}},
               "messages": [{"role": "system", "content": prompt},
                            {"role": "user", "content": json.dumps(payload_data, ensure_ascii=False)}]}
    headers = {"Content-Type": "application/json"}
    api_key = os.environ.get("PHARMREF_MODEL_KEY")
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    request = Request(base + "/v1/chat/completions", data=json.dumps(payload).encode(), headers=headers)
    with OPENER.open(request, timeout=55) as response:
        content = json.load(response)["choices"][0]["message"]["content"]
    return json.loads(content)


def select_with_qwen(intent, fragments):
    """Submit normalized intent and approved fragments to a loopback llama.cpp server."""
    ids = [row["id"] for row in fragments]
    prompt = (
        "Ты выбираешь доказательства для учебного справочника. Верни JSON с ключом citations. "
        "Возвращай только ID переданных фрагментов, прямо отвечающих на справочный запрос. "
        "Для нескольких тем выбери по одному фрагменту на каждую. Если ответа нет, верни пустой список. "
        "Не добавляй выводы, текст, числа, строки таблиц или рекомендации."
    )
    schema = {"type": "object", "additionalProperties": False, "required": ["citations"],
              "properties": {"citations": {"type": "array", "items": {"enum": ids}, "maxItems": len(ids)}}}
    result = structured_with_qwen(prompt, {"intent": intent, "fragments": fragments}, schema, "citations", 180)
    citations = result.get("citations") if isinstance(result, dict) and set(result) == {"citations"} else None
    if (not isinstance(citations, list) or not all(isinstance(item, str) and item in ids for item in citations)
            or len(citations) != len(set(citations))):
        raise ValueError("invalid_model_citations")
    return citations
