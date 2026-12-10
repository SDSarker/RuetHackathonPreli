"""Build a Postman collection (v2.1) from night files, with tests that check every graded field.

python tests/make_postman.py  ->  postman/NightWatch.postman_collection.json
Out-of-order waves are sent in seq order (Postman's runner is sequential).
"""
import json
from pathlib import Path

ROOT = Path(__file__).parent.parent
FILES = [ROOT / "BYTECITY_AIHackathon_RUET_CSEFEST_2K27/problem_set/Night_Watch_Night_0.json"] + \
        sorted((ROOT / "tests/nights").glob("*.json"))

TEST = r"""
const exp = %s;
const expStatus = %d;
pm.test("status " + expStatus, () => pm.response.to.have.status(expStatus));
const got = pm.response.json();
if (exp.error) {
  pm.test("error " + exp.error, () => pm.expect(got.error).to.eql(exp.error));
} else {
  for (const f of ["decision","reason_codes","matched_rules","actions","balance_after"]) {
    if (f in exp) pm.test(f, () => pm.expect(got[f]).to.eql(exp[f]));
  }
  for (const [k, v] of Object.entries(exp.facts || {})) {
    pm.test("facts " + k, () => pm.expect((got.facts || {})[k]).to.eql(v));
  }
}
"""

def build():
    folders = []
    for f in FILES:
        night = json.loads(f.read_text(encoding="utf-8"))
        var = "sid_" + night["night"].replace("-", "_")
        dels = night["deliveries"]
        # put ooo blocks back into seq order for the sequential runner
        out, i = [], 0
        while i < len(dels):
            if dels[i].get("wave") == "ooo":
                j = i
                while j < len(dels) and dels[j].get("wave") == "ooo" and dels[j].get("block") == dels[i].get("block"):
                    j += 1
                out += sorted(dels[i:j], key=lambda d: d["event"]["seq"]); i = j
            else:
                out.append(dels[i]); i += 1
        items = []
        for k, d in enumerate(out):
            ev = dict(d["event"]); ev["session_id"] = "{{%s}}" % var
            label = d["body"].get("error") or d["body"].get("decision")
            events = [{"listen": "test", "script": {"type": "text/javascript",
                       "exec": (TEST % (json.dumps(d["body"], ensure_ascii=False), d["status"])).splitlines()}}]
            if k == 0:
                events.append({"listen": "prerequest", "script": {"type": "text/javascript", "exec": [
                    "pm.collectionVariables.set('%s', '%s-' + Date.now());" % (var, night["night"])]}})
            items.append({"name": f"seq {ev['seq']} {ev['type']} -> {d['status']} {label}", "event": events,
                          "request": {"method": "POST", "url": "{{baseUrl}}/decide",
                                      "header": [{"key": "Content-Type", "value": "application/json"}],
                                      "body": {"mode": "raw", "raw": json.dumps(ev, indent=1, ensure_ascii=False),
                                               "options": {"raw": {"language": "json"}}}}})
        folders.append({"name": night["night"], "item": items})
    health = {"name": "health", "request": {"method": "GET", "url": "{{baseUrl}}/health"},
              "event": [{"listen": "test", "script": {"exec": [
                  "pm.test('200 ok', () => { pm.response.to.have.status(200); pm.expect(pm.response.json()).to.eql({status:'ok'}); });"]}}]}
    coll = {"info": {"name": "Night Watch", "schema": "https://schema.getpostman.com/json/collection/v2.1.0/collection.json"},
            "variable": [{"key": "baseUrl", "value": "http://localhost:8000"}],
            "item": [health] + folders}
    p = ROOT / "postman" / "NightWatch.postman_collection.json"
    p.parent.mkdir(exist_ok=True)
    p.write_text(json.dumps(coll, indent=1, ensure_ascii=False), encoding="utf-8")
    print("wrote", p)

if __name__ == "__main__":
    build()
