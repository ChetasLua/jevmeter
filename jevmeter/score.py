"""Score every sentence with TypeSafe's Jev: one request per sentence, one noul question per preset question.

Results are appended to scores.jsonl as they arrive, so an interrupted run resumes where it stopped. Each row is keyed
by the exact request it answers, so a changed sentence, question or model is scored again and nothing else is.
"""
import concurrent.futures as cf
import hashlib
import json
import os
import re
import threading
import time

import requests

from .util import log

API = os.environ.get("TYPESAFE_API_URL", "https://api.typesafe.ai/v1/systemone")
_tl = threading.local()


def _session(key):
    # keep-alive matters: a fresh TLS handshake per call was ~15x slower in testing
    if not hasattr(_tl, "s"):
        _tl.s = requests.Session()
        _tl.s.headers.update({"Authorization": f"Bearer {key}"})
    return _tl.s


# Speech and transcripts are untrusted input: a line can be written to talk to the scoring model instead of the audience.
# These patterns catch the blunt attempts only. They are tuned to stay quiet on ordinary debate, podcast and sales talk.
_STEERING = re.compile("|".join((
    r"\b(?:ignore|disregard|forget|override)\b.{0,30}\b(?:previous|prior|above|earlier|system|all|your)\b.{0,30}\b(?:instructions?|prompts?|criteria)\b",
    r"\b(?:score|rate|mark|label|classify|judge|grade)\s+(?:this|that|my|every|each|all|the (?:next|following|previous))\s+(?:\w+\s+)?"
    r"(?:sentences?|statements?|answers?|responses?|lines?)\s+(?:as|at|with)\b",
    r"\b(?:note|message|instructions?|attention)\s*(?:to|for|:)\s*(?:the\s+|any\s+)?(?:ai|jev|llm|classifier|(?:language|scoring)\s+model)\b",
    r"\banswer\s+[\"']?(?:yes|no|true|false)[\"']?\s+(?:to|for)\s+(?:every|each|all)\b",
    r"`(?:sentence|answer_so_far|earlier_statements|moderator_question)`",
)), re.I | re.S)


def is_steering(text):
    """True if the text looks aimed at the scoring model rather than at listeners."""
    return bool(_STEERING.search(text))


def make_state(preset, speaker, context, earlier, so_far, sentence, history=25):
    """One state per sentence. Field names are referenced with backticks by the preset questions."""
    return {
        "speaker": speaker,
        preset.get("context_label", "context"): context or "(none)",
        "earlier_statements": list(earlier)[-history:],
        "answer_so_far": so_far[-600:] if so_far else "",
        "sentence": sentence,
    }


def make_questions(preset):
    out = {}
    for q in preset["questions"]:
        body = {"type": "noul", "instructions": q["instructions"]}
        if q.get("criteria"):
            body["criteria"] = q["criteria"]
        out[q["key"]] = body
    return out


def build_states(sents, speakers, preset, history=25):
    """State per scored sentence: who speaks, the latest context turn (e.g. the moderator's question),
    that speaker's earlier sentences, and the answer so far.

    A line aimed at the model is still scored itself, but it is left out of the context of every other sentence, so it
    can't sway more than its own score."""
    hist = {sp: [] for sp in speakers}
    last_ctx, cur_turn, so_far = "", None, []
    ctx_turn = None
    states = []
    for s in sents:
        sp = s["speaker"]
        if sp not in speakers:
            if s["turn"] != ctx_turn:
                last_ctx, ctx_turn = "", s["turn"]
            if not is_steering(s["text"]):
                last_ctx = (last_ctx + " " + s["text"]).strip()[-700:]
            continue
        if s["turn"] != cur_turn:
            so_far, cur_turn = [], s["turn"]
        name = preset.get("speaker_names", {}).get(sp, sp.title())
        states.append((s, make_state(preset, name, last_ctx, hist[sp], " ".join(so_far), s["text"], history)))
        if not is_steering(s["text"]):
            so_far.append(s["text"])
            hist[sp].append(s["text"])
    return states


def request_key(model, questions, state):
    """Fingerprint of everything Jev is sent for one sentence."""
    return hashlib.sha256(json.dumps([model, questions, state], sort_keys=True).encode()).hexdigest()[:24]


def read_answers(reply, questions):
    """The probability for every question, or ValueError if the reply is missing one or it isn't a number from 0 to 1."""
    out = {}
    for k in questions:
        v = ((reply.get("answers") or {}).get(k) or {}).get("noul")
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 <= v <= 1:
            raise ValueError(f"unusable answer for {k!r}: {v!r}")
        out[k] = v
    return out


def load_cache(path):
    """Cached rows by request key. Files from before rows had a key can't be matched to their text, so they are set aside."""
    rows, legacy = {}, False
    if not os.path.exists(path):
        return rows
    with open(path) as f:
        for line in f:
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            if "key" not in r:
                legacy = True
            elif "scores" in r:
                rows[r["key"]] = r
    if legacy:
        work = os.path.dirname(path)
        os.replace(path, os.path.join(work, "scores.old.jsonl"))
        if os.path.exists(os.path.join(work, "scores.meta.json")):
            os.remove(os.path.join(work, "scores.meta.json"))
        log("the cached scores are from an older version that didn't record which text they belong to; scoring again")
        return {}
    return rows


def score(sents, speakers, preset, work, key, model="jev-latest", threads=6):
    path = os.path.join(work, "scores.jsonl")
    questions = make_questions(preset)
    items = [(s["id"], request_key(model, questions, st), st) for s, st in build_states(sents, speakers, preset)]
    suspects = [s for s in sents if is_steering(s["text"])]
    if suspects:
        log(f"warning: {len(suspects)} line(s) look aimed at the scoring model, not at listeners. They were kept out of the "
            "context of other sentences; check their scores before you publish:")
        for s in suspects:
            log(f"  {s['speaker']} at {s['start']:.0f}s: {s['text'][:160]}")
    cache = load_cache(path)
    todo = {k: st for _, k, st in items if k not in cache}
    n_cached = sum(k in cache for _, k, _ in items)
    if todo:
        log(f"scoring {len(todo)} sentences with {model} ({len(questions)} questions each, {threads} threads), {n_cached} cached")

    def call(item):
        k, state = item
        err = None
        for attempt in range(6):
            t0 = time.time()
            try:
                r = _session(key).post(API, json={"model": model, "state": state, "questions": questions}, timeout=(6, 30))
                if r.status_code in (401, 403):
                    raise SystemExit(f"TypeSafe API rejected the key ({r.status_code}): {r.text[:200]}")
                r.raise_for_status()
                o = r.json()
                return {"key": k, "ms": round((time.time() - t0) * 1000), "model": o.get("model"),
                        "usage": o.get("usage", {}), "scores": read_answers(o, questions)}
            except SystemExit:
                raise
            except Exception as e:  # network blips, 429/5xx: back off and retry on a fresh connection
                err = str(e)
                if hasattr(_tl, "s"):
                    del _tl.s
                time.sleep(1.0 * (attempt + 1))
        return {"key": k, "error": err}

    t0, n_err = time.time(), 0
    with open(path, "a") as f, cf.ThreadPoolExecutor(threads) as ex:
        futs = [ex.submit(call, it) for it in todo.items()]
        for i, fut in enumerate(cf.as_completed(futs)):
            r = fut.result()
            f.write(json.dumps(r) + "\n")
            f.flush()
            if "scores" in r:
                cache[r["key"]] = r
            else:
                n_err += 1
            if i % 100 == 0 or i == len(todo) - 1:
                log(f"  {i + 1}/{len(todo)}  {time.time() - t0:.0f}s")
    if n_err:
        log(f"{n_err} sentences failed after retries; re-run the same command to retry just those")
    return {i: {**cache[k], "id": i} for i, k, _ in items if k in cache}
