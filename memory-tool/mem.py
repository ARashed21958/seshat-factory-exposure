import os
import sys
import json
import urllib.request

#command line client for the memory server (no torch, starts fast)
#python mem.py add "note" / search "query" / replace <id> "note" / forget <id> / list

URL = "http://127.0.0.1:" + os.environ.get("UNO_PORT", "8765")
USE = 'use: mem.py add "note" | search "query" | replace <id> "note" | forget <id> | list'
direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))   #never through a proxy


def send(req):
    # INPUT : request
    # OUTPUT: the servers reply
    post = urllib.request.Request(URL, json.dumps(req).encode("utf-8"), {"Content-Type": "application/json"})
    with direct.open(post, timeout=120) as r:
        return json.load(r)


def request(args):
    # INPUT : command line words
    # OUTPUT: the request, or None if the command is wrong
    if len(args) == 0:
        return None
    cmd = args[0]
    if cmd == "list" and len(args) == 1:
        return {"cmd": cmd}
    if (cmd == "add" or cmd == "search") and len(args) == 2:
        return {"cmd": cmd, "text": args[1]}
    if cmd == "forget" and len(args) == 2 and args[1].isdecimal():
        return {"cmd": cmd, "id": int(args[1])}
    if cmd == "replace" and len(args) == 3 and args[1].isdecimal():
        return {"cmd": cmd, "id": int(args[1]), "text": args[2]}
    return None


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    req = request(sys.argv[1:])
    if req is None:
        sys.exit(USE)
    try:
        reply = send(req)
    except OSError as e:
        #an agent must not start the server from its own shell, the command never returns
        sys.exit("cant reach the memory server at " + URL + ": carry on without the memory, do not start the server yourself - " + str(e))
    if "error" in reply:
        sys.exit("error: " + reply["error"])
    cmd = req["cmd"]
    if cmd == "add":
        print("added", reply["id"])
    elif cmd == "replace":
        print("replaced", reply["id"])
    elif cmd == "forget":
        print("forgot", reply["id"])
    elif len(reply["notes"]) == 0:
        print("no notes yet")
    else:
        for n in reply["notes"]:
            if cmd == "search":
                print("id " + str(n["id"]) + "  distance " + format(n["distance"], ".3f") + "  " + n["note"])
            else:
                print("id " + str(n["id"]) + "  " + n["note"])
