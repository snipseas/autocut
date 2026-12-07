"""Decide which parts of a raw recording to keep, from a word-level transcript.

Rules:
  1. Speech is grouped into phrases (words closer than PHRASE_GAP seconds).
  2. Retakes: when a run of >= MIN_REPEAT words is said again shortly after,
     the earlier (abandoned) attempt is dropped and the later take is kept.
  3. Filler-only phrases ("okay", "there we go", "um") are dropped.
  4. Silences longer than MAX_SILENCE are shortened to KEEP_SILENCE.

Output: list of (start, end) source ranges in seconds, plus a log of what was cut and why.
"""
import json
import re
import sys
from difflib import SequenceMatcher

PHRASE_GAP = 0.6       # s between words that still counts as one phrase
PAD_BEFORE = 0.15      # s kept before first word of a phrase
PAD_AFTER = 0.30       # s kept after last word
MAX_SILENCE = 0.8      # pauses longer than this get shortened
MIN_REPEAT = 4         # words that must repeat to count as a retake
RETAKE_WINDOW = 12.0   # s: how far back a retake can reach
MAX_ABANDONED = 14     # words: abandoned attempts are short
FILLERS = {"okay", "ok", "um", "uh", "uhm", "erm", "alright", "there we go", "okay there we go",
           "so", "yeah", "hmm", "no", "wait", "sorry", "oops", "hold on", "one sec", "one second"}


def norm(w):
    return re.sub(r"[^a-z0-9']", "", w.lower())


def drop_retakes(words, log):
    """Remove abandoned attempts. Returns list of kept words."""
    keep = [True] * len(words)
    toks = [norm(w["word"]) for w in words]
    n = len(words)
    i = 0
    while i < n:
        # look for the same MIN_REPEAT-word run starting later at j
        best = None
        for j in range(i + 1, n):
            if words[j]["start"] - words[i]["start"] > RETAKE_WINDOW or j - i > MAX_ABANDONED:
                break
            # a finished sentence in between means it wasn't abandoned
            if any(re.search(r"[.?!]$", words[t]["word"]) and not words[t]["word"].endswith("...")
                   for t in range(i, j - 1)):
                break
            k = 0
            while j + k < n and i + k < j and toks[i + k] == toks[j + k] and toks[i + k]:
                k += 1
            if k >= MIN_REPEAT:
                best = j  # keep searching: later restarts win
        if best is not None:
            for t in range(i, best):
                keep[t] = False
            said = " ".join(w["word"] for w in words[i:best])
            log.append(("retake", words[i]["start"], words[best]["start"], said))
            i = best
        else:
            i += 1
    return [w for w, k in zip(words, keep) if k]


def phrases(words):
    out = []
    for w in words:
        if out and w["start"] - out[-1][-1]["end"] < PHRASE_GAP:
            out[-1].append(w)
        else:
            out.append([w])
    return out


HALLUCINATIONS = {"you", "thank you", "thanks for watching", "thank you for watching"}
RESTART_LOOKAHEAD = 2      # chunks after an attempt that may hold the retake
RESTART_WINDOW = 8.0       # s
ABANDONED_WINDOW = 20.0    # s: a cut-off phrase may be picked up again after a longer silent stretch
FILLER_WORDS = {"um", "umm", "uh", "uhh", "uhm", "erm", "hmm", "hm", "mm", "mhm", "ahem", "ah", "ahh", "ok", "okay", "so",
                "yeah", "no", "alright"}
CONNECTIVES = {"and", "so", "then", "now", "or", "but", "just"}   # "And then" alone says nothing
JOINERS = {"and", "so", "then", "to", "the", "a", "now", "just", "you", "click", "go", "or", "but"}


def strip_hallucination(words):
    """Whisper invents 'You' / 'Thanks for watching!' after a cut-off word. Drop them.
    Also drops trailing words it gave ~0% confidence (echoes of script keywords)."""
    while len(words) > 1 and words[-1].get("p", 1) < 0.01:
        words = words[:-1]
    for n in (4, 3, 2, 1):
        tail = words[-n:]
        # invented words take no time; a real "...allows you" does
        if (len(words) > n and " ".join(norm(w["word"]) for w in tail) in HALLUCINATIONS
                and tail[-1]["end"] - tail[0]["start"] < 0.12):
            return words[:-n]
    return words


DASHES = ("-", "—", "–", "...")


def _alt_dash(chunk):
    """Index of the break-off dash in the primed hearing, if it sits at the very end
    (allowing a made-up word or two after it, like "- You" or "- space.")."""
    alt = chunk.get("alt_words") or []
    for k in range(len(alt) - 1, max(-1, len(alt) - 5), -1):
        if alt[k]["word"].strip().endswith(DASHES):
            after = alt[k + 1:]
            if not after or after[-1]["end"] - after[0]["start"] < 0.3:
                return k
    return None


def chunk_tokens(chunk):
    """Words of a chunk (no bare dashes), hallucinated tail removed.

    The plain hearing gives the words, but it tidies away a false start at the end
    ("...menu. It allows you-"). The primed hearing keeps it, so add what it heard after
    the plain hearing's last word."""
    words = [w for w in chunk["words"] if norm(w["word"])]
    alt = chunk.get("alt_words")
    if alt is not None and words:      # nothing heard plainly = nothing was said
        k = _alt_dash(chunk)
        last_end = words[-1]["end"] if words else chunk["start"] - 0.2
        if k is not None:
            # where does the plain hearing's last word sit in the primed one?
            pos = None
            if words:
                last = norm(words[-1]["word"])
                for idx in range(k - 1, -1, -1):
                    a = norm(alt[idx]["word"])
                    if a and (a == last or SequenceMatcher(None, a, last).ratio() >= 0.8):
                        pos = idx
                        break
            if pos is not None:
                extra = [w for w in alt[pos + 1:k] if norm(w["word"])]
                if extra:   # the plain hearing stretched its last word over the false start
                    words[-1] = dict(words[-1], end=min(words[-1]["end"], alt[pos]["end"]))
            else:
                extra = [w for w in alt[:k] if norm(w["word"]) and w["start"] >= last_end - 0.05
                         and w["end"] - w["start"] >= 0.08]
            words = words + extra
    return strip_hallucination(words)


def same(a, b, last=False):
    a, b = norm(a), norm(b)
    if a == b or (last and len(a) >= 2 and b.startswith(a)):        # "remo-" ~ "remove"
        return True
    return min(len(a), len(b)) >= 2 and SequenceMatcher(None, a, b).ratio() >= 0.75   # "no" ~ "now"


def cut_off(chunk):
    """Whisper marks a sentence you abandoned with a trailing '-' or '...'."""
    if "cut_off" in chunk:
        return chunk["cut_off"] or _alt_dash(chunk) is not None
    ws = strip_hallucination([w for w in chunk["words"] if w["word"].strip()])
    return bool(ws) and ws[-1]["word"].rstrip().endswith(("-", "...", "—"))


def text_of(ws):
    return " ".join(norm(w) for w in ws)


def restart_point(cur, nxt, abandoned, adjacent):
    """Index in cur where an attempt begins that nxt says again (and completes), else None.

    Matches when the rest of cur is said again near the start of nxt
    ("there are two way-" -> "there are two ways to reset it", also "where should you upload-"
    -> "now, where should you upload this"), or, when cur was cut off, when nxt starts with
    the same 2+ words ("and remove the wo-" -> "and remove all the files").
    """
    nt = [w["word"] for w in nxt]
    for p in range(len(cur)):
        tail = [w["word"] for w in cur[p:]]
        for q in range(0, min(3, len(nt))):          # the retake may start with "now," / "so,"
            k = 0
            while k < len(tail) and q + k < len(nt) and same(tail[k], nt[q + k], k == len(tail) - 1):
                k += 1
            # "and then" on its own matches anything starting "and then...": it must be the very next
            # phrase, or a phrase said in between would be thrown away with it
            if k == len(tail) and not adjacent and all(norm(w) in CONNECTIVES for w in tail):
                continue
            # "...you can turn on offline mode." [another sentence] "Offline mode means...": a
            # finished sentence isn't an attempt, so a phrase further on only retakes an unfinished one
            if k == len(tail) and not adjacent and re.search(r"[.?!]$", tail[-1].strip()) and not tail[-1].strip().endswith("..."):
                continue
            # "if" ... "If your client can't...": a lone word or two that the next phrase starts with
            lone = adjacent and p == 0 and q == 0 and len(cur) <= 2
            if k == len(tail) and (k >= 2 or lone or (adjacent and abandoned and len(norm(tail[-1])) < len(norm(nt[q])))):
                return p
            # cut off, and a later phrase starts the same way: 2+ words if next, 3+ if one phrase later
            if abandoned and q == 0 and k >= (2 if adjacent else 3):
                return p
            # cut off, and said again with a different first word that is just a mishearing of the
            # same one ("Rooting guide is in the description bell -" -> "reading guide is in the
            # description down below"): 4+ words match after it, from the start of a sentence
            if abandoned and q == 1 and p >= 1 and k >= 4 and (p == 1 or re.search(r"[.?!]$", cur[p - 2]["word"].strip())):
                return p - 1
    # reworded restart of the last sentence ("...menu. It allows you -" -> "It lets you spawn vehicles")
    if adjacent and abandoned:
        for p in range(len(cur) - 1):
            if p and not re.search(r"[.?!]$", cur[p - 1]["word"].strip()):
                continue                              # only from the start of a sentence
            tail = [w["word"] for w in cur[p:]]
            if (len(tail) <= 6 and norm(tail[0]) == norm(nt[0])
                    and SequenceMatcher(None, text_of(tail), text_of(nt[:len(tail)])).ratio() >= 0.6):
                return p
    # short false start picked up again with a word added ("and add-" -> "and then add a double quotation")
    if adjacent and abandoned and 2 <= len(cur) <= 3:
        it = iter(norm(w) for w in nt[:len(cur) + 3])
        if all(any(norm(w["word"]) == x for x in it) for w in cur):
            return 0
    # garbled attempt right before the retake ("already I have a worthy p-" -> "do you already have a world")
    tail = [w["word"] for w in cur]
    if adjacent and abandoned and len(tail) >= 3:
        for q in range(0, min(3, len(nt))):
            if SequenceMatcher(None, text_of(tail), text_of(nt[q:q + len(tail)])).ratio() >= 0.6:
                return 0
    return None


REDO_GAP = 3.0         # s: a sentence said again this soon after is a redo, even if it sounded finished
REDO_SIMILAR = 0.65    # how alike the two attempts must sound (letters, 0-1)
OPENING_WINDOW = 12.0  # s: same opening words said again within this long


def redo_point(cur, nxt, gap):
    """Index in cur where a sentence starts that the very next phrase says again, else None.
    Catches retakes Whisper heard as complete sentences, so they carry no break-off dash:
      "...recognize each other's."  -> "...recognize each player's real IP"
      "Here's the fixing."          -> "Here are the fixes in order."
      "...its port. Usually that one" -> "Usually, that is one of three things"
      "If you do see this better"   ... "If you do see the error"   (same opening, longer pause)
    """
    words = [w["word"] for w in cur]
    for q in range(min(3, len(nxt))):                  # the retake may start with "now," / "so,"
        if q and norm(nxt[q - 1]["word"]) not in JOINERS | FILLER_WORDS:
            break
        p = _redo_at(words, [w["word"] for w in nxt[q:]], gap)
        if p is not None:
            return p
    return None


def _redo_at(words, nt, gap):
    # same opening words, and little else said: an attempt given up on
    k = 0
    while k < len(words) and k < len(nt) and same(words[k], nt[k]):
        k += 1
    if gap <= OPENING_WINDOW and k >= 4 and len(words) - k <= 2 and len(nt) > k:
        return 0
    # a few words that trail off with no punctuation ("until then you go"), picked up again a
    # little later as "and tell them you get...": Whisper didn't mark the break-off, but it didn't
    # end the sentence either. Allowed a longer pause and a different first word, if it sounds alike.
    unfinished = len(words) <= 5 and not re.search(r"[.?!,;:]$", words[-1].strip())
    if gap > REDO_GAP and not (unfinished and gap <= ABANDONED_WINDOW):
        return None
    nxt_text = " ".join(norm(w) for w in nt)
    for p in range(len(words)):
        # from the start of a sentence, or of a clause ("...a lighter pack or turn down the setting."
        # -> "Or turn down the shader settings by going to...")
        clause = p and norm(words[p]) in {"or", "and", "but", "so"} and len(words) - p >= 3
        if p and not re.search(r"[.?!]$", words[p - 1].strip()) and not clause:
            continue
        tail = words[p:]
        loose = unfinished and p == 0 and (gap > REDO_GAP or not same(tail[0], nt[0]))
        if not 2 <= len(tail) <= 16:
            continue
        a = text_of(tail)
        sim = SequenceMatcher(None, a, nxt_text[:len(a) + 2]).ratio()
        # a misheard first word ("As bone protection only..." -> "And spawn protection only...")
        # or a long sentence: only when the two attempts are clearly the same words
        strict = len(tail) > 10 or not (same(tail[0], nt[0]) or loose)
        if strict and sim < 0.75:
            continue
        # "...and restart, to clear it up." then "To clear it on the player side": Whisper heard the
        # first as the end of a sentence and the second as a new one, so they are two sentences
        if tail[0][:1].islower() and nt[0][:1].isupper() and p == 0:
            continue
        if len(a) >= 10 and sim >= (0.7 if loose else REDO_SIMILAR):
            return p
    return None


PAIR_SIMILAR = 0.8     # a whole sentence said again one phrase later must be this alike


def pair_redo(cur, mid, nxt, after, gap):
    """A sentence and the phrase after it, both said again:
      "Wanna play this mod with friends?" "Sparked Host Minecraft hosting is in the description."
      "Want to play these mods with friends?" "Sparked Host is in the link down below."
    Returns 0 (drop cur, and mid with it) or None. The phrase in between must be short or match
    the one after the retake, so two different steps that start alike ("Click Save Content.")
    are never taken for a retake."""
    if gap > OPENING_WINDOW or len(cur) < 5 or norm(cur[0]["word"])[:2] != norm(nxt[0]["word"])[:2]:   # "wanna" ~ "want"
        return None
    a, b = text_of([w["word"] for w in cur]), text_of([w["word"] for w in nxt])
    if SequenceMatcher(None, a, b[:len(a) + 2]).ratio() < PAIR_SIMILAR:
        return None
    m, f = text_of([w["word"] for w in mid]), text_of([w["word"] for w in after])
    # "...whitelist server -" "But do keep in mind -" "But do keep in mind, when you start...":
    # the middle one is just another try at the retake
    tries_again = SequenceMatcher(None, m, b[:len(m) + 2]).ratio() >= 0.7
    if len(mid) <= 4 or tries_again or (f and SequenceMatcher(None, m, f[:len(m) + 2]).ratio() >= 0.5):
        return 0
    return None


def is_filler(toks):
    """Says nothing: "okay", "um", "there we go", or only connecting words ("And then...")."""
    text = " ".join(norm(w["word"]) for w in toks).strip()
    return text in FILLERS or all(norm(w["word"]) in FILLER_WORDS | CONNECTIVES for w in toks)


def compute_chunks(transcript):
    """Cut list from pause-separated speech chunks: drop abandoned attempts, keep the complete retake."""
    log = []
    duration = transcript["duration"]
    chunks = [dict(c, toks=chunk_tokens(c)) for c in transcript["chunks"]]
    pieces = []
    skip = set()
    for i, c in enumerate(chunks):
        if i in skip:
            log.append(("retake", c["start"], c["end"], f'"{c["text"]}" -> rest of an abandoned attempt'))
            continue
        toks = c["toks"]
        text = " ".join(norm(w["word"]) for w in toks).strip()
        # spelled-out letters ("C F G") and "dot" are quick to say; don't count them
        rate = sum(1 for w in toks if len(norm(w["word"])) > 1 and norm(w["word"]) != "dot") / max(0.1, c["end"] - c["start"])
        lone_invention = text in HALLUCINATIONS and (c["no_speech"] > 0.3 or i < len(chunks) - 1)
        if not text or lone_invention or (rate > 8 and len(toks) >= 6):
            # nothing said, a stray "Thank you." Whisper hears in a click, or it echoing its prompt
            log.append(("noise", c["start"], c["end"], c["text"]))
            continue
        if is_filler(toks):
            log.append(("filler", c["start"], c["end"], c["text"]))
            continue
        end = c["end"]
        # the next phrases with words in them (a click or breath heard as nothing doesn't count)
        # ("Okay." between an attempt and its retake doesn't count either: it gets cut anyway)
        ahead = [k for k in range(i + 1, len(chunks)) if chunks[k]["toks"] and not is_filler(chunks[k]["toks"])][:RESTART_LOOKAHEAD]
        for n, k in enumerate(ahead):
            nxt = chunks[k]
            gap = nxt["start"] - c["end"]
            window = ABANDONED_WINDOW if (cut_off(c) and n == 0) else RESTART_WINDOW
            p = redo_point(toks, nxt["toks"], gap) if n == 0 else None
            if n == 1 and p is None:
                p = pair_redo(toks, chunks[ahead[0]]["toks"], nxt["toks"],
                              next((chunks[j]["toks"] for j in range(k + 1, len(chunks)) if chunks[j]["toks"]), []), gap)
            if p is None:
                if gap > window:
                    break
                p = restart_point(toks, nxt["toks"], cut_off(c), n == 0)
            if p is not None:
                skip.update(range(i + 1, k))   # chunks between attempt and retake
                said = " ".join(w["word"] for w in toks[p:])
                if p == 0:
                    log.append(("retake", c["start"], c["end"], f'"{said}" -> said again'))
                    end = None
                else:
                    end = toks[p]["start"] - 0.05
                    log.append(("retake", end, c["end"], f'"{said}" -> said again'))
                break
        if end is None:
            continue
        # retakes said without a pause, inside this chunk
        inner_log = []
        kept = drop_retakes(toks, inner_log) if len(toks) > MIN_REPEAT else toks
        log += inner_log
        s = c["start"]
        if len(kept) < len(toks):
            dropped = [w for w in toks if w not in kept]
            first_bad = dropped[0]
            nxt_kept = next((w for w in kept if w["start"] >= dropped[-1]["end"]), None)
            if first_bad["start"] - s > 0.3:
                pieces.append([max(0.0, s - PAD_BEFORE), first_bad["start"] - 0.05, None])
            s = nxt_kept["start"] - 0.05 if nxt_kept else end
        if end - s > 0.15:
            # no padding after a mid-chunk cut, or the start of the abandoned attempt leaks in
            pad = PAD_AFTER if end == c["end"] else 0.0
            lo = c["start"] - 0.3 if s == c["start"] else s - 0.06   # words can start a hair before the phrase
            inside = [w for w in kept if lo <= w["start"] < end]
            meta = {"first": inside[0], "last": inside[-1], "cut": cut_off(c) or end != c["end"]} if inside else None
            pieces.append([max(0.0, s - PAD_BEFORE), min(duration, end + pad), meta])
    pieces.sort(key=lambda p: p[0])
    # "...the three dots and-" + "And click Visit..." : don't say the joining word twice
    for a, b in zip(pieces, pieces[1:]):
        if a[2] and b[2] and len(norm(a[2]["last"]["word"])) and \
                norm(a[2]["last"]["word"]) == norm(b[2]["first"]["word"]) and \
                (a[2]["cut"] or norm(a[2]["last"]["word"]) in JOINERS):
            log.append(("stutter", a[2]["last"]["start"], a[1], f'"{a[2]["last"]["word"]}" said twice across a pause'))
            a[1] = a[2]["last"]["start"] - 0.03
    pieces = [p[:2] for p in pieces if p[1] - p[0] > 0.2]
    merged = []
    for s, e in pieces:
        # close short pauses, but never across something that was cut ("...vanilla. Okay. So how...")
        cut_between = merged and any(merged[-1][1] <= a < s and b > a for _, a, b, _ in log)
        if merged and s - merged[-1][1] <= MAX_SILENCE and not cut_between:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    return merged, log


def compute(transcript, duration=None):
    if transcript.get("chunks"):
        return compute_chunks(transcript)
    words = [w for w in transcript["words"] if norm(w["word"])]
    duration = duration or transcript["duration"]
    log = []
    words = drop_retakes(words, log)
    ranges = []
    for ph in phrases(words):
        text = " ".join(norm(w["word"]) for w in ph).strip()
        if text in FILLERS:
            log.append(("filler", ph[0]["start"], ph[-1]["end"], text))
            continue
        s = max(0.0, ph[0]["start"] - PAD_BEFORE)
        e = min(duration, ph[-1]["end"] + PAD_AFTER)
        ranges.append([s, e])
    # cut real (loudness-based) silences that fall inside a phrase
    for qs, qe in transcript.get("silences", []):
        a, b = qs + PAD_AFTER, qe - PAD_BEFORE   # leave breathing room either side
        if b - a < MAX_SILENCE - PAD_AFTER - PAD_BEFORE:
            continue
        nxt = []
        for s, e in ranges:
            if a < e and b > s:
                if a > s:
                    nxt.append([s, a])
                if b < e:
                    nxt.append([b, e])
                log.append(("pause", a, b, f"{b - a:.1f}s mid-phrase"))
            else:
                nxt.append([s, e])
        ranges = nxt
    ranges = [r for r in ranges if r[1] - r[0] > 0.3]
    # merge ranges separated by short silences; long silences get cut
    merged = []
    for s, e in ranges:
        if merged and s - merged[-1][1] <= MAX_SILENCE:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            if merged:
                log.append(("silence", merged[-1][1], s, f"{s - merged[-1][1]:.1f}s"))
            merged.append([s, e])
    return merged, log


def total(r):
    return sum(e - s for s, e in r)


def overlap(a, b):
    o = 0.0
    for s1, e1 in a:
        for s2, e2 in b:
            o += max(0.0, min(e1, e2) - max(s1, s2))
    return o


def compare(auto, manual):
    """How close the automatic keep-list is to a hand edit (both in source seconds)."""
    o = overlap(auto, manual)
    return {
        "auto_kept": round(total(auto), 1),
        "manual_kept": round(total(manual), 1),
        "agree": round(o, 1),
        "precision": round(o / total(auto), 3) if auto else 0,   # of what I kept, how much you kept
        "recall": round(o / total(manual), 3) if manual else 0,  # of what you kept, how much I kept
    }


if __name__ == "__main__":
    t = json.load(open(sys.argv[1]))
    r, log = compute(t)
    for kind, s, e, info in log:
        print(f"CUT {kind:8s} {s:7.2f}-{e:7.2f}  {info}")
    for s, e in r:
        print(f"KEEP {s:7.2f}-{e:7.2f}")
    print(f"kept {total(r):.1f}s of {t['duration']:.1f}s")
