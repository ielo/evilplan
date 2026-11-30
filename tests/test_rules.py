import json, shutil, pathlib, pytest
from ruleforge import extract_rules, skeleton, score, llm

ROOT = pathlib.Path(__file__).resolve().parents[1]
needs_opa = pytest.mark.skipif(shutil.which("opa") is None, reason="opa not installed")

def _inputs():
    secs = json.load(open(ROOT / "runs/sections.json")) if (ROOT / "runs/sections.json").exists() else None
    if secs is None:
        from ruleforge import intake
        secs = intake.sections(str(ROOT / "inputs/ACME_Bank_Wealth_Management_Policy.pdf"))
    from ruleforge import contract
    con = contract.build(open(ROOT / "key/wealth_policy.rego").read())
    return secs, con

def fake_factory(calls):
    def fake(model, messages, max_tokens=0, temperature=0.0):
        user = messages[-1]["content"]
        first = [m for m in messages if m["role"] == "user"][0]["content"]
        rid = first.split("rule id: ")[1].split("\n")[0].strip()
        calls.append((rid, len([m for m in messages if m["role"] == "user"])))
        good = {
            "G-01": '```rego\nfindings contains {"rule_id": "G-01", "kind": "hold", "detail": "No instruction"} if { not truth("client_instruction_valid") }\n```',
            "M-02": '```rego\nrequired contains {"rule_id": "M-02", "role": "L2"} if { action == "external_transfer"; value("amount_usd", 0) > 100000 }\n```',
        }
        if rid in good: text = good[rid]
        elif rid == "I-01":  # wrong id first, fixed after the retry message
            text = ('```rego\nrequired contains {"rule_id": "I-02", "role": "L1"} if { action == "listed_order" }\n```' if len(calls_for(calls, rid)) == 1
                    else '```rego\nrequired contains {"rule_id": "I-01", "role": "L1"} if { action == "listed_order" }\n```')
        elif rid == "E-01": text = "I cannot do that, sorry."
        elif rid == "C-01": text = '```rego\nresult := 1\n```'
        else: text = '```rego\n```\n```json\n[{"kind": "assumption", "note": "periodic duty"}]\n```'
        return {"text": text, "seconds": 0.1, "cost_usd": 0.0, "prompt_tokens": 10, "completion_tokens": 5}
    return fake

def calls_for(calls, rid):
    return [c for c in calls if c[0] == rid]

def test_skeleton_reads_policy_header():
    secs, con = _inputs()
    assert skeleton.policy_meta(secs) == ("WM-DOA-001", "1.0")

def test_validate_rejects_foreign_heads_and_wrong_ids():
    secs, con = _inputs()
    sk = skeleton.build(con, "WM-DOA-001", "1.0")
    ok, _ = extract_rules.validate('result := 1', "G-01", sk)
    assert not ok
    ok, msg = extract_rules.validate('findings contains {"rule_id": "G-02", "kind": "hold", "detail": "x"} if { true }', "G-01", sk)
    assert not ok and "G-01" in msg

@needs_opa
def test_per_rule_flow_with_fake_model(tmp_path, monkeypatch):
    secs, con = _inputs()
    calls = []
    monkeypatch.setattr(llm, "complete", fake_factory(calls))
    path, meta = extract_rules.run_once("fake", secs, con, str(tmp_path / "run"))
    assert meta["compiles"] is True
    st = json.load(open(tmp_path / "run/rule_status.json"))
    assert st["G-01"]["state"] == "ok" and st["M-02"]["state"] == "ok"
    assert st["I-01"]["state"] == "ok" and len(calls_for(calls, "I-01")) == 2   # retried once, then accepted
    assert st["E-01"]["state"] == "failed" and st["C-01"]["state"] == "failed"  # dropped, not silently kept
    assert "E-01" in meta["rules_dropped"] and meta["rules"] == 34
    assert "A-02" in meta["rules_empty"] or st["A-02"]["state"] == "empty"
    key = str(ROOT / "key/wealth_policy.rego")
    cases = [json.loads(l) for l in open(ROOT / "runs/cases.jsonl")][:60] if (ROOT / "runs/cases.jsonl").exists() else []
    if cases:
        r = score.score(key, path, cases, str(ROOT / "key/rule_inventory.csv"))
        assert r["compiles"] and 0 < r["rule_coverage"] < 0.2     # only 3 rules were produced
