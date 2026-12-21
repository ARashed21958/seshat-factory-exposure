import torch
import os
from encoder import encode
STATE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bank_state.pt")
save_count = 0
bank = []
pool = []

def add(text):
    # INPUT : text (str)
    # OUTPUT: slot number of the most relevant slot, or -1 if no slot is close enough
    global save_count
    save_count += 1
    if save_count >= 50:
        save()
        save_count = 0
    key = encode(text)[0]
    best = -1
    dist, found = closest_slot(key, bank)
    if dist < cutoff:
        best = bank.index(found)
    route(key.unsqueeze(0), [text], cutoff, pool_min, bank, pool)
    return best


cutoff = 1.29
pool_min = 5
pool_age = 500   #pool texts get dropped after this many texts with no new neighbour
pool_max = 200   #max pool size
split_max = 50   #slot splits in 2 past this
seen = 0
splits = []      #(old slot, new slot)
types = {}       #type name -> [key, count]


def learn_type(name, texts):
    # INPUT : type name, example texts
    keys = encode(texts)
    if name not in types:
        types[name] = [keys[0], 0];
    for i in range(len(keys)):
        types[name][1] += 1
        types[name][0] = types[name][0] + (keys[i] - types[name][0]) / types[name][1]
    types[name][0] = types[name][0] / types[name][0].norm()

def kind(key):
    # INPUT : key
    # OUTPUT: nearest type name, or None if there are no types
    best = None
    best_dist = 9999
    for name in types:
        dist = (key - types[name][0]).norm().item()
        if dist < best_dist:
            best_dist = dist
            best = name
    return best


class Slot:
    def __init__(self, key, label):
        self.key = key
        self.keys = [key]
        self.labels = [label]
        self.kinds = [kind(key)]   #type of each text
        self.count = 1

def put(slot, key, label, typ):
    #add a text to a slot
    slot.keys.append(key)
    slot.labels.append(label)
    slot.kinds.append(typ)

def empty(slot):
    slot.keys = []
    slot.labels = []
    slot.kinds = []

def center(slot):
    #slot key = mean of its keys
    slot.count = len(slot.keys)
    if slot.count > 0:
        slot.key = torch.stack(slot.keys).mean(0)
        slot.key = slot.key / slot.key.norm()

def closest_slot(key, bank):
    #all slots at once on the gpu, same answer as one by one but faster
    if len(bank) == 0:
        return 9999, None
    centers = [];
    for slot in bank:
        centers.append(slot.key)
    dif = torch.stack(centers) - key
    dis = dif.norm(dim=1)
    i = dis.argmin().item()   #first nearest like before
    return dis[i].item(), bank[i]


def decay(pool):
    #drop old pool texts and cap the pool
    keep = []
    for k, l, born in pool:
        if seen - born < pool_age:
            keep.append((k, l, born))
    if len(keep) > pool_max:
        keep = keep[-pool_max:]
    pool[:] = keep

def split(slot, bank):
    #split a big slot in 2 down the mean (along the way its keys spread the most)
    K = torch.stack(slot.keys).float()
    c = K - K.mean(0)
    v = torch.linalg.svd(c, full_matrices=False)[2][0]
    side = c @ v
    up = 0
    for i in range(len(side)):
        if side[i] >= 0:
            up += 1
    if up == 0 or up == len(side):
        return   #all on one side so no split
    keys = slot.keys
    labels = slot.labels
    kinds = slot.kinds
    new = Slot(keys[0], labels[0])
    empty(slot)
    empty(new)
    for i in range(len(keys)):
        if side[i] >= 0:
            put(slot, keys[i], labels[i], kinds[i])
        else:
            put(new, keys[i], labels[i], kinds[i])
    center(slot)
    center(new)
    bank.append(new)
    splits.append((bank.index(slot), len(bank) - 1))

def settle(bank):
    #second pass: move every text to its nearest slot then redo the slot keys
    # OUTPUT: slots that changed
    old = []
    items = []
    for s in bank:
        old.append(sorted(s.labels))
        for i in range(len(s.keys)):
            items.append((s.keys[i], s.labels[i], s.kinds[i]))
    if len(items) == 0:
        return []
    centers = [];
    for s in bank:
        centers.append(s.key)   #slot keys stay the same until center() below
        empty(s)
    centers = torch.stack(centers)
    #64 texts at a time against all slots, not one text one slot at a time (was 3.7s for 1000 facts, now 0.06s)
    for i in range(0, len(items), 64):
        chunk = items[i:i + 64]
        ks = [];
        for k, l, t in chunk:
            ks.append(k)
        dif = torch.stack(ks).unsqueeze(1) - centers.unsqueeze(0)
        dis = dif.norm(dim=2);
        near = dis.argmin(dim=1).tolist()
        for j in range(len(chunk)):
            k, l, t = chunk[j]
            put(bank[near[j]], k, l, t)
    changed = []
    for n in range(len(bank)):
        center(bank[n])
        if sorted(bank[n].labels) != old[n]:
            changed.append(n)
    return changed


def route(keys, labels, cutoff=1.29, pool_min=5, bank=None, pool=None):
    global seen
    if bank is None:
        bank = []
    if pool is None:
        pool = []
    where = []
    for i in range(len(keys)):
        key = keys[i]
        label = labels[i]
        seen += 1
        if len(bank) == 0:
            bank.append(Slot(key, label))
            where.append(0)
            continue
        dist, found = closest_slot(key, bank)
        if dist < cutoff:
            #close enough so join the slot and move its key a bit
            found.count += 1
            put(found, key, label, kind(key))
            found.key = found.key + (key - found.key) / found.count
            found.key = found.key / found.key.norm()
            where.append(bank.index(found))
            if len(found.keys) > split_max:
                split(found, bank)
        else:
            #no slot close so it waits in the pool
            pool.append((key, label, seen))
            decay(pool)
            near = 0
            for j in range(len(pool)):
                k, l, born = pool[j]
                if (key - k).norm().item() < cutoff:
                    near += 1
                    pool[j] = (k, l, seen)   #new neighbour resets its age
            if near >= pool_min:
                #enough neighbours so make a new slot
                new = Slot(key, label)
                bank.append(new)
                keep = []
                for k, l, born in pool:
                    if (key - k).norm().item() >= cutoff:
                        keep.append((k, l, born))
                    elif k is not key:
                        new.count += 1
                        put(new, k, l, kind(k))
                pool[:] = keep
                where.append(len(bank) - 1)
            else:
                where.append(-1)
    return bank, pool, where


def save(path=STATE):
    state = {"slots": [], "pool": [], "seen": seen, "types": {}}
    for s in bank:
        if len(s.keys) > 0:
            keys = torch.stack(s.keys).cpu()
        else:
            keys = torch.zeros(0, 896)
        state["slots"].append({"key": s.key.cpu(), "count": s.count, "labels": s.labels, "kinds": s.kinds, "keys": keys})
    for k, l, born in pool:
        state["pool"].append({"key": k.cpu(), "label": l, "born": born})
    for name in types:
        state["types"][name] = {"key": types[name][0].cpu(), "count": types[name][1]}
    torch.save(state, path)

def load(path=STATE):
    global seen
    if not os.path.exists(path):
        return
    state = torch.load(path)
    seen = state.get("seen", 0)
    bank.clear()
    pool.clear()
    types.clear()
    for name, d in state.get("types", {}).items():
        types[name] = [d["key"].cuda(), d["count"]]
    for d in state["slots"]:
        s = Slot(d["key"].cuda(), "")
        s.keys = list(d["keys"].cuda())
        s.labels = d["labels"]
        s.count = d["count"]
        s.kinds = d.get("kinds", [])
        if len(s.kinds) != len(s.keys):   #old save with no types
            s.kinds = []
            for k in s.keys:
                s.kinds.append(kind(k))
        bank.append(s)
    for d in state["pool"]:
        pool.append((d["key"].cuda(), d["label"], d.get("born", 0)))

load()
