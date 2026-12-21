import os
import json
import time
import torch
import bank
from encoder import encode

#adlsca uno, memory tool copy of nightingale (v1.3.2)
#add(text) stores one note, answer(text) returns the 3 to 6 nearest notes, replace(id, text) / forget(id) change them
#save() / load() so it all lasts after a restart
#uno writes no answers here: qwen only makes the keys, the agent that asked reads the notes
#search uses nightingale's normal key (not the joined key), flat over all notes, no gate
#add never deletes a note, only replace and forget do

K = 3      #notes per search, more when the next one is about as near as the last
GAP = 0.01 #the next note comes too if its distance is at most this much more than the one before it
MOST = 6   #never more than this, or a run of close distances would return everything

key_of = {}   #key of every note already worked out
#the normal key (encoder.py): the whole sentence. on short coding notes it beat the joined key (compare.py)

def keys_for(texts):
    # INPUT : texts
    # OUTPUT: their keys, only texts not seen before go through qwen
    #one at a time, in a batch the key comes out a little different
    out = [];
    for t in texts:
        if t not in key_of:
            key_of[t] = encode(t)[0]
        out.append(key_of[t])
    return torch.stack(out)

MEMORY = os.path.join(os.path.dirname(os.path.abspath(__file__)), "memory.json")
notes = {}    #id -> note
next_id = 1   #ids are never used twice


def store(texts):
    #put texts in the bank, the second pass settles them (slots use the same normal key)
    keys = [];
    for i in range(0, len(texts), 50):
        keys.append(encode(texts[i:i + 50]))
    keys = torch.cat(keys)
    bank.route(keys, texts, bank.cutoff, bank.pool_min, bank.bank, bank.pool)
    bank.settle(bank.bank)
    bank.splits.clear();


def rebuild():
    #the bank again from the notes (after replace, forget and load)
    bank.bank.clear();
    bank.pool.clear();
    bank.splits.clear();
    bank.seen = 0;
    if len(notes) > 0:
        store(list(notes.values()))
        keys_for(list(notes.values()))


def add(text):
    # INPUT : one note
    # OUTPUT: its id (the same words again get the id they already have, so copies cant fill a search)
    global next_id
    for i in notes:
        if notes[i] == text:
            return i
    keys_for([text])
    store([text])
    old = dict(notes)
    i = next_id
    notes[i] = text
    next_id += 1
    commit(old, i)
    return i


def replace(i, text):
    # INPUT : id, new note
    # OUTPUT: True if the id was there
    if i not in notes:
        return False
    old = dict(notes)
    notes[i] = text
    rebuild()
    commit(old, next_id)
    return True


def forget(i):
    # INPUT : id
    # OUTPUT: True if the id was there
    if i not in notes:
        return False
    old = dict(notes)
    del notes[i]
    rebuild()
    commit(old, next_id)
    return True


def commit(old, old_next):
    #save, if the file cant be written put the notes back as they were, so memory and file never differ
    global next_id
    try:
        save()
    except OSError:
        notes.clear()
        notes.update(old)
        next_id = old_next
        rebuild()
        raise

def answer(text):
    # INPUT : what to look for
    # OUTPUT: [(id, distance, note)] of the K nearest notes and the ones about as near, nearest first
    #flat search over all notes, no gate
    if len(notes) == 0:
        return []
    ids = list(notes)
    dist = (keys_for(list(notes.values())) - encode(text)[0]).norm(dim=1)
    out = [];
    for i in dist.argsort().tolist()[:MOST]:
        d = dist[i].item()
        if len(out) >= K and d - out[-1][1] > GAP:
            break
        out.append((ids[i], d, notes[ids[i]]))
    return out


def save():
    #written to a second file first then swapped in, so a crash cant leave half a file
    state = {"next_id": next_id, "notes": notes}
    with open(MEMORY + ".tmp", "w", encoding="utf-8") as f:
        json.dump(state, f, indent=1)
        f.flush()
        os.fsync(f.fileno())
    #windows refuses the swap while something else has the file open, so wait for it (up to 5 s)
    for i in range(50):
        try:
            os.replace(MEMORY + ".tmp", MEMORY)
            return
        except PermissionError:
            if i == 49:
                raise
            time.sleep(0.1)


def load(path=None):
    # INPUT : file (default memory.json next to uno.py)
    global MEMORY, next_id
    if path:
        MEMORY = path
    notes.clear()
    next_id = 1
    if os.path.exists(MEMORY):
        with open(MEMORY, encoding="utf-8") as f:
            state = json.load(f)
        next_id = state["next_id"]
        for i in state["notes"]:
            notes[int(i)] = state["notes"][i]
    rebuild()
