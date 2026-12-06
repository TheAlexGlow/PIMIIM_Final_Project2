import argparse
from collections import Counter
from contextlib import closing
import hashlib
import json
import math
from pathlib import Path
import re
import sqlite3
import tempfile

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
INDEX = ROOT / ".runtime" / "vectors.sqlite3"
DOCUMENTS = ("vidal-sertraline", "rls-escitalopram", "qtc-method", "vidal-sertraline-archive",
             "depression-guideline", "therapy-labels", "therapy-doses")


def load_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def chunks():
    """Split the curated source snapshots on headings and retain stable IDs."""
    for name in DOCUMENTS:
        source = load_json(DATA / f"{name}.json")
        for doc in source if isinstance(source, list) else [source]:
            for i, (topic, fragment_id, heading, body) in enumerate(doc["sections"], 1):
                yield {
                    "id": fragment_id, "topic": topic, "heading": heading, "text": body,
                    "section": i, **{key: doc[key] for key in ("source", "url", "version", "current", "drug")},
                }


def features(text):
    words = re.findall(r"[a-zа-я0-9]+", text.lower().replace("ё", "е"))
    counts = Counter()
    for word in words:
        counts["word:" + word] += 2
        if len(word) >= 4:
            wrapped = "^" + word + "$"
            counts.update("tri:" + wrapped[i:i + 3] for i in range(len(wrapped) - 2))
    return counts


def embed(text, idf):
    vector = {term: (1 + math.log(count)) * idf[term]
              for term, count in features(text).items() if term in idf}
    norm = math.sqrt(sum(x * x for x in vector.values()))
    return {term: value / norm for term, value in vector.items()} if norm else {}


def fingerprint():
    digest = hashlib.sha256(Path(__file__).read_bytes())
    for name in DOCUMENTS:
        digest.update((DATA / f"{name}.json").read_bytes())
    return digest.hexdigest()


def build_index(path=INDEX):
    fragments = list(chunks())
    texts = [f"{row['heading']} {row['text']}" for row in fragments]
    frequency = Counter(term for text in texts for term in features(text))
    idf = {term: 1 + math.log((1 + len(texts)) / (1 + count))
           for term, count in frequency.items()}
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        pending = Path(handle.name)
    try:
        with closing(sqlite3.connect(pending)) as db:
            with db:
                db.executescript("""
                    CREATE TABLE metadata (digest TEXT NOT NULL, idf TEXT NOT NULL);
                    CREATE TABLE vectors (id TEXT PRIMARY KEY, fragment TEXT NOT NULL, vector TEXT NOT NULL);
                """)
                db.execute("INSERT INTO metadata VALUES (?, ?)", (fingerprint(), json.dumps(idf)))
                db.executemany("INSERT INTO vectors VALUES (?, ?, ?)", (
                    (row["id"], json.dumps(row, ensure_ascii=False), json.dumps(embed(text, idf)))
                    for row, text in zip(fragments, texts)
                ))
        pending.replace(path)
    finally:
        pending.unlink(missing_ok=True)
    return len(fragments)


def ensure_index(path=INDEX):
    try:
        with closing(sqlite3.connect(path)) as db:
            digest = db.execute("SELECT digest FROM metadata").fetchone()[0]
        if digest == fingerprint():
            return
    except (sqlite3.Error, TypeError):
        pass
    build_index(path)


def search(query, top_k=5, min_similarity=0.15, path=INDEX, topic=None):
    """Exact cosine search over sparse TF-IDF vectors in SQLite."""
    with closing(sqlite3.connect(path)) as db:
        idf = json.loads(db.execute("SELECT idf FROM metadata").fetchone()[0])
        query_vector = embed(query, idf)
        matches = []
        for fragment, vector in db.execute("SELECT fragment, vector FROM vectors"):
            metadata = json.loads(fragment)
            if topic and metadata["topic"] != topic:
                continue
            score = sum(query_vector.get(term, 0) * val for term, val in json.loads(vector).items())
            if score > 0 and score >= min_similarity:
                matches.append({**metadata, "score": round(min(score, 1), 5)})
    return sorted(matches, key=lambda match: (-match["score"], match["id"]))[:top_k]


def get_fragments(ids, path=INDEX):
    """Fetch exact, current evidence cited by structured tables."""
    identifiers = sorted(set(ids))
    if not identifiers:
        return {}
    placeholders = ",".join("?" for _ in identifiers)
    with closing(sqlite3.connect(path)) as db:
        records = [json.loads(value) for (value,) in db.execute(
            f"SELECT fragment FROM vectors WHERE id IN ({placeholders})", identifiers)]
    return {fragment["id"]: fragment for fragment in records if fragment["current"]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Сборка и просмотр векторного индекса.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("build_index")
    query = commands.add_parser("search")
    query.add_argument("query")
    query.add_argument("--top-k", type=int, default=5)
    query.add_argument("--min-similarity", type=float, default=0.15)
    args = parser.parse_args()
    if args.command == "build_index":
        print(f"Фрагментов в индексе: {build_index()}")
    else:
        ensure_index()
        print(json.dumps(search(args.query, args.top_k, args.min_similarity), indent=2, ensure_ascii=False))
