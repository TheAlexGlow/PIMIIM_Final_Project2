"""MCP 2025-03-26 server. Stdout carries only newline-delimited JSON-RPC."""
import json
import math
import sys

from .rag import DATA, load_json
from .schemas import choice, object_schema, validate
from .therapy import CLINICAL_SCHEMAS, check_medication_constraints, find_treatment_options

PROTOCOL = "2025-03-26"
DRUG = choice("sertraline", "escitalopram")
SCHEMAS = {
    **CLINICAL_SCHEMAS,
    "lookup_label_row": object_schema(
        {"drug": DRUG, "field": choice("atc", "contra"), "key": choice("atc", "pimozide", "maoi")},
        ("drug", "field", "key"),
    ),
    "calculate_qtcf": object_schema(
        {"qt_ms": {"type": "number", "minimum": 1, "maximum": 3000},
         "rr_ms": {"type": "number", "minimum": 1, "maximum": 10000}},
        ("qt_ms", "rr_ms"),
    ),
}
DESCRIPTIONS = {
    "find_treatment_options": "Найти варианты по разделам клинических рекомендаций для подтверждённого сценария.",
    "check_medication_constraints": "Сопоставить лекарственные варианты с выбранными противопоказаниями учебного каталога.",
    "lookup_label_row": "Вернуть проверенную строку АТХ или противопоказания из учебного каталога.",
    "calculate_qtcf": "Рассчитать QTc по Фридериции из QT и RR в миллисекундах.",
}


def lookup_label_row(drug, field, key):
    return next(
        (row for row in load_json(DATA / "label-rows.json")
         if (row["drug"], row["field"], row["key"]) == (drug, field, key)),
        None,
    )


def calculate_qtcf(qt_ms, rr_ms):
    if qt_ms >= rr_ms:
        raise ValueError("invalid_ecg_intervals")
    return {"qt_ms": qt_ms, "rr_ms": rr_ms,
            "qtcf_ms": round(qt_ms / math.cbrt(rr_ms / 1000), 1),
            "formula": "QTcF = QT / ∛(RR / 1000)", "fragment": "ecg-qtc-fridericia-v2"}


TOOLS = {"lookup_label_row": lookup_label_row, "calculate_qtcf": calculate_qtcf,
         "find_treatment_options": find_treatment_options,
         "check_medication_constraints": check_medication_constraints}


def main():
    initialized = False
    ready = False
    for line in sys.stdin:
        request = {}
        try:
            request = json.loads(line)
            if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
                raise ValueError()
            method = request.get("method")
            params = request.get("params", {})
            if method == "notifications/initialized" and "id" not in request:
                ready = initialized
                continue
            if "id" not in request:
                continue
            if method == "initialize":
                initialized = True
                result = {"protocolVersion": PROTOCOL, "capabilities": {"tools": {}},
                          "serverInfo": {"name": "pharmref-labels", "version": "1.0.0"}}
            elif method == "ping":
                result = {}
            elif ready and method == "tools/list":
                result = {"tools": [
                    {"name": name, "inputSchema": schema, "description": DESCRIPTIONS[name]}
                    for name, schema in SCHEMAS.items()
                ]}
            elif ready and method == "tools/call":
                name = params.get("name")
                arguments = params.get("arguments", {})
                if name not in TOOLS:
                    raise ValueError("unknown_tool")
                try:
                    validate(SCHEMAS[name], arguments)
                    output = {"data": TOOLS[name](**arguments)}
                    is_error = False
                except ValueError as exc:
                    output, is_error = {"error": str(exc)}, True
                result = {"content": [{"type": "text", "text": json.dumps(output, ensure_ascii=False)}],
                          "isError": is_error}
            else:
                raise LookupError()
            reply = {"result": result}
        except json.JSONDecodeError:
            reply = {"error": {"code": -32700, "message": "Parse error"}}
        except LookupError:
            reply = {"error": {"code": -32601, "message": "Method not available"}}
        except (ValueError, AttributeError, TypeError):
            reply = {"error": {"code": -32602, "message": "Invalid request or parameters"}}
        request_id = request.get("id") if isinstance(request, dict) else None
        print(json.dumps({"jsonrpc": "2.0", "id": request_id, **reply}, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
