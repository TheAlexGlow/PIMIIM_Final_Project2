"""Loopback web app for the reference chat. Requires Python 3.11+."""
import argparse
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from secrets import token_urlsafe
from threading import Lock
from time import monotonic
from urllib.parse import urlsplit

from pharmref.harness import Call, Harness
from pharmref.rag import ROOT, ensure_index
from pharmref.sources import OPENER, PAGES
from pharmref.therapy import MEDICINES, MEDICINE_NAMES

STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
}
SESSION_LIMIT = 48
SESSION_TTL = 3600


class Session:
    def __init__(self):
        self.lock = Lock()
        self.touched = monotonic()
        self.prior_drug = None
        self.source_drug = None
        self.run = None
        self.clinical_case = None
        self.search_settings = (5, 0.15)
        self.choice_source = None


class WebServer(ThreadingHTTPServer):
    def __init__(self, address):
        super().__init__(address, Handler)
        self.sessions = {}
        self.sessions_lock = Lock()
        self.harness = Harness()
        self.model_ready = False
        try:
            base = os.environ.get("PHARMREF_MODEL_URL", "http://127.0.0.1:8088").rstrip("/")
            if urlsplit(base).hostname in {"127.0.0.1", "localhost", "::1"}:
                with OPENER.open(base + "/health", timeout=1) as response:
                    self.model_ready = response.status == 200
        except (OSError, ValueError):
            pass

    def get_session(self, cookie_header):
        cookie = SimpleCookie(cookie_header)
        supplied = cookie.get("pharmref")
        with self.sessions_lock:
            now = monotonic()
            self.sessions = {key: value for key, value in self.sessions.items()
                             if now - value.touched < SESSION_TTL or value.lock.locked()}
            if supplied and supplied.value in self.sessions:
                session = self.sessions[supplied.value]
                session.touched = now
                return session, None
            if len(self.sessions) >= SESSION_LIMIT:
                unused = [key for key, value in self.sessions.items() if not value.lock.locked()]
                if not unused:
                    raise OverflowError()
                del self.sessions[min(unused, key=lambda key: self.sessions[key].touched)]
            session_id = token_urlsafe(24)
            session = self.sessions[session_id] = Session()
            return session, session_id


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format_string, *args):
        # Access logs intentionally exclude requests and user data.
        return

    def respond(self, status, body, mime, session_id=None):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'")
        if session_id:
            self.send_header("Set-Cookie", f"pharmref={session_id}; HttpOnly; SameSite=Strict; Path=/")
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, value, status=HTTPStatus.OK, session_id=None):
        self.respond(status, json.dumps(value, ensure_ascii=False).encode(), "application/json; charset=utf-8", session_id)

    def allowed_host(self):
        port = self.server.server_port
        return self.headers.get("Host", "") in {f"127.0.0.1:{port}", f"localhost:{port}"}

    def do_GET(self):
        if not self.allowed_host():
            return self.send_json({"error": "Недопустимый адрес."}, HTTPStatus.FORBIDDEN)
        path = urlsplit(self.path).path
        if path == "/api/config":
            return self.send_json({"model_ready": self.server.model_ready, "medicines": MEDICINE_NAMES,
                                   "candidates": list(MEDICINES)})
        if path in STATIC:
            name, mime = STATIC[path]
            return self.respond(HTTPStatus.OK, (ROOT / "web" / name).read_bytes(), mime)
        return self.send_json({"error": "Страница не найдена."}, HTTPStatus.NOT_FOUND)

    def do_POST(self):
        host = self.headers.get("Host", "")
        if not self.allowed_host() or self.headers.get("Origin") not in {None, f"http://{host}"}:
            return self.send_json({"error": "Недопустимый источник запроса."}, HTTPStatus.FORBIDDEN)
        try:
            length = int(self.headers.get("Content-Length", 0))
            if not 1 <= length <= 8192 or self.headers.get_content_type() != "application/json":
                raise ValueError()
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict):
                raise ValueError()
            session, session_id = self.server.get_session(self.headers.get("Cookie", ""))
        except OverflowError:
            return self.send_json({"error": "Сервер занят."}, HTTPStatus.SERVICE_UNAVAILABLE)
        except (ValueError, UnicodeError):
            return self.send_json({"error": "Некорректный запрос."}, HTTPStatus.BAD_REQUEST)
        with session.lock:
            try:
                result = self.dispatch(session, urlsplit(self.path).path, body)
            except ValueError:
                return self.send_json({"error": "Проверьте параметры запроса."}, HTTPStatus.BAD_REQUEST, session_id)
        self.send_json(result, session_id=session_id)

    def dispatch(self, session, path, body):
        harness = self.server.harness
        if path == "/api/chat":
            question = body.get("question")
            top_k, threshold, model = (body.get(key, default) for key, default in
                                       (("top_k", 5), ("threshold", 0.15), ("model", False)))
            if (not isinstance(question, str) or not 1 <= len(question.strip()) <= 1200
                    or type(top_k) is not int or not 1 <= top_k <= 12
                    or type(threshold) not in (int, float) or not 0 <= threshold <= 1
                    or type(model) is not bool):
                raise ValueError()
            if session.run and session.run.pending:
                raise ValueError()
            session.source_drug = None
            session.choice_source = None
            session.search_settings = (top_k, threshold)
            session.run = harness.start_assistant(question, session.prior_drug, session.clinical_case, top_k, threshold, model)
        elif path == "/api/approve":
            if (not session.run or not session.run.pending or type(body.get("approve")) is not bool
                    or body.get("run_id") != session.run.response["run_id"]):
                raise ValueError()
        elif path == "/api/demo":
            if body.get("scenario") != "unknown_tool" or (session.run and session.run.pending):
                raise ValueError()
            return {**harness.start_unknown_tool_demo().advance(), "can_check_source": False}
        elif path == "/api/case/new":
            if session.run and session.run.pending:
                raise ValueError()
            session.choice_source = session.clinical_case = session.prior_drug = session.source_drug = None
            session.run = harness.start_blank_case(*session.search_settings)
        elif path == "/api/review":
            result = session.run.response if session.run else {}
            reopenable = (result.get("stop") or {}).get("reason") == "case_incomplete" or (
                result.get("status") == "complete" and "therapy" in result)
            if not reopenable or body.get("run_id") != result["run_id"]:
                raise ValueError()
            if result.get("therapy", {}).get("phase") == "plan":
                result = session.choice_source
                if not result:
                    raise ValueError()
            session.choice_source = None
            session.run = harness.reopen_case(result, *session.search_settings)
        elif path == "/api/plan/check":
            source = session.choice_source
            selected = body.get("selection")
            if (not source or body.get("source_run_id") != source["run_id"]
                    or (session.run and session.run.pending)
                    or not isinstance(selected, list) or not selected
                    or len(selected) > len(source["therapy"]["rows"])
                    or not all(isinstance(item, str) and item in source["therapy"]["options_by_id"] for item in selected)
                    or len(set(selected)) != len(selected)):
                raise ValueError()
            session.run = harness.start_plan(source, selected)
        elif path == "/api/plan/record":
            result = session.run.response if session.run else {}
            therapy = result.get("therapy", {})
            note = body.get("note", "")
            if (result.get("status") != "complete" or body.get("run_id") != result["run_id"]
                    or therapy.get("phase") != "plan" or therapy.get("assessment") == "blocked"
                    or body.get("reviewed") is not True or not isinstance(note, str) or len(note) > 400):
                raise ValueError()
            if "decision" not in therapy:
                therapy["decision"] = {"recorded": True, "note": note.strip()}
                session.run.log(Call("decision", "clinician_confirmation", {}, None, None),
                                {"recorded": True, "manual_review_confirmed": True})
            return {**result, "can_check_source": False}
        elif path == "/api/source":
            if not session.source_drug or (session.run and session.run.pending):
                raise ValueError()
            session.run = harness.start_source_check(session.source_drug)
            session.source_drug = None
        elif path == "/api/reset":
            if session.run and session.run.pending:
                session.run.advance(False)
            session.run = session.source_drug = session.prior_drug = session.clinical_case = session.choice_source = None
            return {"status": "reset"}
        else:
            raise ValueError()
        result = session.run.advance(body["approve"] if path == "/api/approve" else None, body.get("case"))
        stop = result["stop"]
        if result["status"] == "complete" and "therapy" in result:
            session.clinical_case = result["therapy"]["case"]
            if result["therapy"]["phase"] == "options":
                session.choice_source = result
        if result["status"] == "complete" and result["drug"] in PAGES:
            session.prior_drug = result["drug"]
        elif stop and stop["reason"] in {"out_of_scope", "red_flag", "clinical_decision"}:
            session.prior_drug = None
            session.clinical_case = None
        if stop and stop["reason"] == "not_in_base" and result["drug"] in PAGES:
            session.source_drug = result["drug"]
        return {**result, "can_check_source": bool(session.source_drug)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8501)
    args = parser.parse_args()
    ensure_index()
    with WebServer(("127.0.0.1", args.port)) as server:
        print(f"PharmRef: http://127.0.0.1:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
