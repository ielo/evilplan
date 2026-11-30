"""One model call per policy rule. The model writes only rule fragments for the fixed engine in skeleton.py.
Every fragment is checked alone, retried once with the compiler error, and dropped if it still fails.
Dropped rules show up as missing coverage in the score, never as silent success."""
import json, os, re, tempfile, time
from . import llm, opa, skeleton

RULE_ID = re.compile(r"^[A-Z]-\d{2}$")
HEAD_OK = re.compile(r"^(findings contains|required contains|\}|\)|\]|#|else)")

SYSTEM = """You translate ONE rule of a bank policy into Rego fragments for a fixed engine. The engine already exists.
Write only fragments of these two forms, using Rego v1 syntax (`if`, `contains`, `in`):

  findings contains {"rule_id": "<RULE ID>", "kind": "deny", "detail": "<short text>"} if { <conditions> }
  findings contains {"rule_id": "<RULE ID>", "kind": "hold", "detail": "<short text>"} if { <conditions> }
  required contains {"rule_id": "<RULE ID>", "role": "<ROLE>"} if { <conditions> }

Meaning: deny = the action is prohibited. hold = the action is blocked until a missing or unverified condition is resolved.
required = this approval role is needed. Several required rules for one request all apply.

The `or` keyword is available between conditions inside braces. Helpers you may use inside conditions: action (the action name), truth("flag") is true when that boolean field is true,
value("field", default) reads a field with a default. Conditions are separated by `;` or new lines.
Use only field names, action names and role names from the contract. Map the policy's wording to the closest contract name
(for example L+1 to L1). Use the exact rule id given for "rule_id" in every fragment.
When a needed fact must be verified and the contract has a flag for it, hold if the flag is not true.
Never write a package line, imports, helpers or other rule names.

Generic example for an invented rule X-99, not part of any real policy:
  required contains {"rule_id": "X-99", "role": "L2"} if { action == "demo_action"; value("amount_usd", 0) > 5000 }
  findings contains {"rule_id": "X-99", "kind": "hold", "detail": "Evidence missing"} if { action == "demo_action"; not truth("evidence_ready") }

If the rule cannot be checked per request (for example a periodic duty), return an empty rego block and say why in doubts.
Reply with exactly two fenced blocks: ```rego ...``` with the fragments, then ```json ...``` with a list of
{"kind": "ambiguity"|"conflict"|"assumption", "note": str}."""

def parse(text):
    rego = re.search(r"```rego\s*(.*?)```", text or "", re.S)
    js = re.search(r"```json\s*(.*?)```", text or "", re.S)
    doubts = []
    if js:
        try: doubts = json.loads(js.group(1))
        except Exception: pass
    return (rego.group(1).strip() if rego else None), doubts

def clean(fragment):
    return "\n".join(l for l in fragment.splitlines() if not re.match(r"\s*(package|import)\b", l)).strip()

def _check_text(src):
    d = tempfile.mkdtemp(prefix="rf_")
    p = os.path.join(d, "c.rego")
    open(p, "w").write(src)
    return opa.check(p)

def validate(fragment, rule_id, skel):
    """Return (ok, message). Fragments must only define findings and required, tagged with this rule's id."""
    for line in fragment.splitlines():
        if line and not line[0].isspace() and not HEAD_OK.match(line):
            return False, f"Only `findings contains` and `required contains` rules are allowed. Offending line: {line[:80]}"
    ids = set(re.findall(r'"rule_id"\s*:\s*"([^"]*)"', fragment))
    if ids and ids != {rule_id}:
        return False, f'Every fragment must use "rule_id": "{rule_id}". Found: {sorted(ids)}'
    if not ids:
        return False, "No fragment found with a rule_id."
    return _check_text(skel + "\n" + fragment + "\n")

def prompt_for(sec, contract, roles_text):
    return (f"INPUT CONTRACT (json):\n{json.dumps(contract, indent=1)}\n\n"
            f"ROLE DESIGNATIONS IN THE POLICY:\n{roles_text}\n\n"
            f"RULE TO TRANSLATE\nrule id: {sec['id']}\n[{sec['id']}] {sec['title']}\n{sec['text']}")

def run_once(model, sections, contract, out_dir, repair=1):
    os.makedirs(os.path.join(out_dir, "fragments"), exist_ok=True)
    pid, ver = skeleton.policy_meta(sections)
    skel = skeleton.build(contract, pid, ver)
    roles = next((s["text"] for s in sections if re.search(r"role", s["title"], re.I)), "")
    rules = [s for s in sections if RULE_ID.match(s["id"])]
    total = {"seconds": 0.0, "cost_usd": 0.0, "prompt_tokens": 0, "completion_tokens": 0}
    status, doubts, parts, attempts = {}, [], [], 0
    for sec in rules:
        msgs = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": prompt_for(sec, contract, roles)}]
        frag, state, last_err = None, "failed", ""
        for attempt in range(repair + 1):
            attempts += 1
            try:
                r = llm.complete(model, msgs, max_tokens=2000)
            except Exception as e:
                state, last_err = "error", str(e)[:200]; break
            for k in total: total[k] += (r.get(k) or 0)
            raw, d = parse(r["text"])
            for x in d:
                if isinstance(x, dict): x["rule_id"] = sec["id"]; doubts.append(x)
            if raw is None:
                ok, err, frag = False, "Reply must contain a ```rego block.", None
            elif raw.strip() == "":
                state, frag = "empty", ""; break
            else:
                frag = clean(raw)
                ok, err = validate(frag, sec["id"], skel)
            if ok:
                state = "ok"; break
            last_err = err
            msgs += [{"role": "assistant", "content": r["text"]},
                     {"role": "user", "content": f"That fragment was rejected:\n{err}\nFix it. Same two block format."}]
        status[sec["id"]] = {"state": state, "error": last_err if state not in ("ok", "empty") else ""}
        open(os.path.join(out_dir, "fragments", sec["id"] + ".rego"), "w").write(frag or "")
        if state == "ok":
            parts.append(f"\n# ---- {sec['id']}: {sec['title']}\n{frag}\n")
    path = os.path.join(out_dir, "candidate.rego")
    open(path, "w").write(skel + "".join(parts))
    ok, err = opa.check(path)
    dropped = sorted(k for k, v in status.items() if v["state"] in ("failed", "error"))
    empty = sorted(k for k, v in status.items() if v["state"] == "empty")
    json.dump(doubts, open(os.path.join(out_dir, "doubts.json"), "w"), indent=2)
    json.dump(status, open(os.path.join(out_dir, "rule_status.json"), "w"), indent=2)
    meta = {"model": model, "mode": "rules", "compiles": ok, "compile_error": "" if ok else err[:300],
            "rules": len(rules), "rules_ok": sum(v["state"] == "ok" for v in status.values()),
            "rules_dropped": dropped, "rules_empty": empty, "attempts": attempts, **total}
    json.dump(meta, open(os.path.join(out_dir, "meta.json"), "w"), indent=2)
    return path, meta
