import os
import html
import json
import threading
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

#the memory server: loads qwen once and is the only one that touches memory.json
#run: python server.py     (UNO_PORT and UNO_MEMORY change the port and the file)

PORT = int(os.environ.get("UNO_PORT", "8765"))
MAX_WORDS = 25    #a long text is read as one averaged key, so notes are one short sentence
MAX_CHARS = 200
lock = threading.Lock()   #one request at a time on the memory


def check(text):
    # INPUT : a note
    # OUTPUT: what is wrong with it, or None
    if len(text) == 0:
        return "empty note"
    if len(text.splitlines()) > 1:
        return "note has more than one line: write one short sentence per note"
    if len(text.split()) > MAX_WORDS or len(text) > MAX_CHARS:
        return ("note too long (" + str(len(text.split())) + " words, " + str(len(text)) + " characters): write one short sentence, at most "
                + str(MAX_WORDS) + " words and " + str(MAX_CHARS) + " characters, or split it into several notes")
    return None


def run(req):
    # INPUT : {"cmd": .., "text": .., "id": ..}
    # OUTPUT: the reply
    cmd = req["cmd"]
    if cmd == "add" or cmd == "replace":
        text = req["text"].strip()
        wrong = check(text)
        if wrong:
            return {"error": wrong}
        if cmd == "add":
            return {"id": uno.add(text)}
        if uno.replace(req["id"], text):
            return {"id": req["id"]}
        return {"error": "no note with id " + str(req["id"])}
    if cmd == "forget":
        if uno.forget(req["id"]):
            return {"id": req["id"]}
        return {"error": "no note with id " + str(req["id"])}
    if cmd == "search":
        text = req["text"].strip()
        if len(text) == 0:
            return {"error": "empty query"}
        out = [];
        for i, dist, note in uno.answer(text):
            out.append({"id": i, "distance": dist, "note": note})
        return {"notes": out}
    if cmd == "list":
        out = [];
        for i in uno.notes:
            out.append({"id": i, "note": uno.notes[i]})
        return {"notes": out}
    return {"error": "unknown command " + cmd}


def page():
    #every note as a web page, for a person to read, newest first
    with lock:
        notes = list(uno.notes.items())
    rows = "";
    for i, note in reversed(notes):
        rows += "<tr><td>" + str(i) + "</td><td>" + html.escape(note) + "</td></tr>\n"
    return ('<!doctype html><meta charset="utf-8"><meta http-equiv="refresh" content="5"><title>Seshat memory</title>'
            '<style>body{font:15px sans-serif;max-width:900px;margin:30px auto;padding:0 15px}'
            'table{border-collapse:collapse;width:100%}td{border-bottom:1px solid #ddd;padding:7px;vertical-align:top}</style>'
            "<h2>Seshat memory - " + str(len(notes)) + " notes</h2>\n<table>\n" + rows + "</table>\n")


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        #read only, and only under this computers own name, so an outside web page cant read the notes
        host = (self.headers.get("Host") or "").split(":")[0]
        if host not in ("127.0.0.1", "localhost") or self.path != "/":
            self.send_error(404)
            return
        body = page().encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        #only json, so a web page open in a browser cant write to the memory
        if self.headers.get("Content-Type") != "application/json":
            self.send_error(415)
            return
        try:
            req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            with lock:
                reply = run(req)
        except Exception as e:
            reply = {"error": type(e).__name__ + ": " + str(e)}
        body = json.dumps(reply).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class Server(ThreadingHTTPServer):
    allow_reuse_address = False   #on windows reuse would let a second server take the same port and overwrite the file
    request_queue_size = 64


if __name__ == "__main__":
    server = Server(("127.0.0.1", PORT), Handler)   #port first, so a second server stops before loading qwen
    print("loading qwen...", flush=True)
    import uno
    uno.load(os.environ.get("UNO_MEMORY"))
    print("ready on port", PORT, "-", len(uno.notes), "notes in", uno.MEMORY, flush=True)
    server.serve_forever()
