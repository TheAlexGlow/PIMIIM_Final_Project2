import json
import sys


def check_citations(paragraphs, evidence):
    if not isinstance(paragraphs, list) or not paragraphs:
        return False
    return all(
        isinstance(item, dict) and set(item) == {"id", "text"}
        and isinstance(item["id"], str) and isinstance(item["text"], str)
        and item["text"] in evidence.get(item["id"], ())
        for item in paragraphs
    )


if __name__ == "__main__":
    payload = json.load(sys.stdin)
    print(json.dumps({"valid": check_citations(payload["paragraphs"], payload["evidence"])}))
