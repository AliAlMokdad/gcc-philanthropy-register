# Checks flows.json against the register and against itself. No network, no output file.
#
#   python tools/check_flows.py
#
# flows.json is matched to data.json BY NAME, by hand, and nothing held the two together: two
# register names were reworded and both funders quietly lost their type and website on the page.
# The counts in meta are printed as facts, so they are recounted here rather than trusted.
import io, json, os, sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
fail = []
note = []


def load(rel):
    return json.load(io.open(os.path.join(ROOT, rel), encoding="utf-8"))


reg = load("data.json")
flows = load("flows.json")
K = reg["keys"]
ni, ti, ci, wi = (K.index(k) for k in ("name", "type", "country", "website"))
byname = {}
for r in reg["rows"]:
    byname.setdefault(r[ni], []).append(r)

matched = [r for r in flows["rows"] if r["reg"]]
for r in matched:
    hit = byname.get(r["reg"], [])
    if len(hit) != 1:
        fail.append("%r is matched to %r, which is %d rows of the register"
                    % (r["fts"], r["reg"], len(hit)))
        continue
    if r["why"]:
        fail.append("%r is matched and also carries a reason for not matching" % r["fts"])
    for key, i in (("reg_type", ti), ("reg_country", ci), ("reg_site", wi)):
        if (r[key] or "") != (hit[0][i] or ""):
            note.append("%r: %s is %r here and %r in the register"
                        % (r["reg"], key, r[key], hit[0][i]))

cand = [r for r in flows["rows"]
        if not r["reg"] and not r["why"] and r["orgtype"] != "Governments"]
want = {
    "register_rows": len(reg["rows"]),
    "distinct_source_orgs": len(flows["rows"]),
    "matched_rows": len(matched),
    "register_matched": len(set(r["reg"] for r in matched)),
    "candidates": len(cand),
    "reportable_funders": len(matched) + len(cand),
    "other_reporters": len(flows["rows"]) - len(matched) - len(cand),
    "countries_reached": len(flows["dest_country"]),
    "sectors_count": len(flows["sector_all"]),
}
for k, v in want.items():
    if flows["meta"][k] != v:
        fail.append("meta.%s says %s, the data says %s" % (k, flows["meta"][k], v))

# a region is not a country, and the page prints the length of this list as a count of countries
for name, _ in flows["dest_country"]:
    if name.startswith("Region"):
        fail.append("%r is in the country list" % name)
if flows["dest_country"] != sorted(flows["dest_country"], key=lambda x: -x[1]):
    fail.append("the country list is not in order of amount, and its position is printed as a rank")
# a dollar or two of rounding per line is expected, a missing line is not
held = sum(v for _, v in flows["dest_country"]) + sum(v for _, v in flows["dest_other"])
if abs(held - flows["meta"]["total_usd"]) > 50:
    fail.append("the destinations add up to %s and the total is %s"
                % (held, flows["meta"]["total_usd"]))

for m in note:
    print("NOTE  " + m)
for m in fail:
    print("FAIL  " + m)
if fail:
    sys.exit(1)
print("flows.json agrees with the register: %d reporting rows, %d matched to %d organisations"
      % (len(flows["rows"]), len(matched), want["register_matched"]))
