"""A memory challenge for testing that `agent reply` really continues an agent session.

Turn 1 gives a random code table (code -> bigram) and a password. Turn 2 gives only a ciphertext of codes:
the agent can decode it and repeat the password only if it still has turn 1 in its context.
"""
import random
import re
import string


def make(seed=None):
    rng = random.Random(seed)
    codes = rng.sample([f"{c}{d}" for c in "BCDFGHJKMNPQRTVWXZ" for d in "23456789"], 10)
    table = {c: "".join(rng.choice(string.ascii_uppercase) for _ in range(2)) for c in codes}
    password = f"{rng.choice(['falcon', 'harbor', 'quartz', 'meadow', 'cobalt', 'ember'])}-{rng.randint(1000, 9999)}"
    cipher = [rng.choice(codes) for _ in range(7)]
    return {"table": table, "password": password, "cipher": cipher,
            "plain": "".join(table[c] for c in cipher)}


def turn1_task(ch):
    rows = "\n".join(f"{c} = {b}" for c, b in ch["table"].items())
    return ("Memory test. Keep this code table and password in mind: you will need them in a later message, "
            "and they will not be repeated. Do not read or write any files.\n"
            f"TABLE:\n{rows}\nPASSWORD: {ch['password']}\n"
            "Reply only with the word stored and the STATUS line.")


def turn2_message(ch):
    return (f"CIPHERTEXT: {' '.join(ch['cipher'])}\n"
            f"Decode it with the code table from my first message: replace each of the {len(ch['cipher'])} codes with "
            "its bigram, in order, separated by spaces (repeated codes give repeated bigrams). Reply with exactly two "
            "lines, `PLAINTEXT: <bigram> <bigram> ...` and `PASSWORD: <password from my first message>`, "
            "then the STATUS line.")


def check(ch, text, min_share=0.7):
    """(ok, explanation). Proves memory, not transcription: the password must match exactly and at least
    `min_share` of the bigrams must line up. Without turn 1 in context each bigram is a 1-in-676 guess."""
    import difflib
    plain = re.search(r"PLAINTEXT:\s*([A-Za-z ]+)", text or "")
    pw = re.search(r"PASSWORD:\s*(\S+)", text or "")
    got = plain.group(1).replace(" ", "").upper() if plain else ""
    got_pw = pw.group(1).strip("`'\".") if pw else None
    want_bi = [ch["plain"][i:i + 2] for i in range(0, len(ch["plain"]), 2)]
    got_bi = [got[i:i + 2] for i in range(0, len(got), 2)]
    matched = sum(b.size for b in difflib.SequenceMatcher(None, want_bi, got_bi).get_matching_blocks())
    share = matched / len(want_bi)
    ok = got_pw == ch["password"] and share >= min_share
    exact = " (exact)" if got == ch["plain"] else ""
    return ok, (f"password {'ok' if got_pw == ch['password'] else 'WRONG'}, bigrams {matched}/{len(want_bi)}{exact}; "
                f"expected {ch['plain']} / {ch['password']}, got {got or None} / {got_pw}")


# used by the fake harnesses: decode turn 2 from the stored turn 1 text
def solve_from_history(first_prompt, message):
    table = dict(re.findall(r"^([A-Z]\d) = ([A-Z]{2})$", first_prompt, re.M))
    pw = re.search(r"^PASSWORD: (\S+)$", first_prompt, re.M)
    cipher = re.search(r"CIPHERTEXT: ([A-Z0-9 ]+)", message)
    if not (table and pw and cipher):
        return None
    plain = "".join(table.get(c, "??") for c in cipher.group(1).split())
    return f"PLAINTEXT: {plain}\nPASSWORD: {pw.group(1)}"
