# Refuses to let a rebuilt oecd.json be published unless it still makes sense.
#
#   python tools/build-oecd/check_oecd.py [previous_oecd.json] [notes.md]
#
# What changed, and every note, is also written to the second file when one is named. The
# monthly job puts it in the pull request: a warning that stays in a run log warns nobody.
#
# The monthly job runs with nobody watching, so this is the only thing standing between a bad
# API response and a public page. An earlier version of this file was adversarially tested by
# feeding it deliberately corrupted builds, and it PASSED eight of them: doubled headline
# figures, a missing latest year of channel data, channel parts halved, a negative NGO share,
# missing totals, altered measure metadata, and NaN, which is not even valid JSON. Every check
# below exists because one of those got through.
#
# Exits non-zero and says why, which stops the workflow before anything is committed.
import io, json, math, os, sys, time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PATH = os.path.join(ROOT, "oecd.json")
PREV = sys.argv[1] if len(sys.argv) > 1 else None
NOTES = sys.argv[2] if len(sys.argv) > 2 else None
fail = []
warn = []


def bad(m): fail.append(m)
def note(m): warn.append(m)


# ---------------------------------------------------------------- it must be valid JSON
if not os.path.exists(PATH):
    sys.exit("oecd.json is missing")
raw = io.open(PATH, encoding="utf-8").read()
size = len(raw.encode("utf-8"))
if size < 4000 or size > 400000:
    bad("file is %d bytes, outside anything this file has ever been" % size)
# NaN and Infinity are accepted by python and REJECTED by every browser, so a build that
# produced them would fail silently in the reader's browser and nowhere else
try:
    d = json.loads(raw, parse_constant=lambda c: (_ for _ in ()).throw(
        ValueError("the file contains " + c + ", which no browser will parse")))
except ValueError as e:
    sys.exit("oecd.json is not valid JSON for a browser: %s" % e)

REQUIRED = ("meta", "names", "oda", "oda_net", "sectors", "channels", "recipients",
            "crs_total", "sector_names", "channel_names", "recipient_names")
for k in REQUIRED:
    if k not in d:
        sys.exit("oecd.json has no %s, the shape changed" % k)

meta = d["meta"]
rep = meta.get("reporting", [])
if not rep:
    sys.exit("no reporting states at all")
if sorted(rep) != ["ARE", "KWT", "QAT", "SAU"]:
    bad("the set of reporting states changed to %s, which a person should see first" % rep)

# ---------------------------------------------------------------- the metadata must be true
q = meta.get("queries", {})
if q.get("headline", {}).get("measure") != "11010" or q.get("headline", {}).get("flow") != "1160":
    bad("the headline is no longer the grant equivalent measure 11010 flow 1160, which is the "
        "one the page says it is showing")
if q.get("composition", {}).get("measure") != "100" or q.get("composition", {}).get("flow") != "D":
    bad("the composition is no longer gross disbursements, measure 100 flow D")
for k in ("headline", "composition"):
    if q.get(k, {}).get("unit") != "USD":
        bad("%s is not in USD any more" % k)
if not str(meta.get("built", "")).startswith("20"):
    bad("the built timestamp is missing or malformed")

# ---------------------------------------------------------------- every number is a number
now = time.gmtime().tm_year


def numbers(obj, path):
    if isinstance(obj, dict):
        for k, v in obj.items():
            numbers(v, path + "." + str(k))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            numbers(v, path + "[%d]" % i)
    elif isinstance(obj, bool):
        bad("%s is a boolean where a number belongs" % path)
    elif isinstance(obj, (int, float)):
        if math.isnan(obj) or math.isinf(obj):
            bad("%s is not a finite number" % path)
        elif obj < 0 and not path.startswith("oda_net."):
            # aid figures are never negative in these series, and a negative share is
            # meaningless. A sign flip would otherwise draw a bar backwards. Net cash is the
            # exception: in a year when more old loans come back than new money goes out it
            # really is below zero. The page does not show that series.
            bad("%s is negative, %s" % (path, obj))


for k in ("oda", "oda_net", "sectors", "channels", "recipients", "crs_total"):
    numbers(d[k], k)

# ---------------------------------------------------------------- the headline series
for c in rep:
    ys = [int(y) for y in d["oda"].get(c, {})]
    if not ys:
        bad("%s has no headline series" % c); continue
    if max(ys) > now:
        bad("%s reports %d, which is in the future" % (c, max(ys)))
    if max(ys) < now - 3:
        bad("%s stops at %d, too stale to publish unseen" % (c, max(ys)))
    for y, v in d["oda"][c].items():
        if v > 60000:
            # in USD millions. A units change to thousands or units shows up here first.
            bad("%s %s is %s, outside any plausible range in USD millions" % (c, y, v))

# ---------------------------------------------------------------- the composition
for c in rep:
    ch, ct = d["channels"].get(c, {}), d["crs_total"].get(c, {})
    if not ch or not ct:
        bad("%s has no composition data at all" % c); continue
    latest = max(int(y) for y in ct)
    if str(latest) not in ch:
        # the cards read the latest channel year; if it is missing the page silently drops
        # the one number this panel exists to show
        bad("%s has no channel data for its latest composition year %d" % (c, latest))
    elif ch[str(latest)].get("20000") is None:
        # the page prints a missing NGO figure as 0.0%, which is a claim about a state
        bad("%s has no NGO observation for %d, and the page would print it as zero" % (c, latest))
    if not d["recipients"].get(c, {}).get(str(latest)):
        bad("%s has no recipients for its latest composition year %d" % (c, latest))
    for y, split in ch.items():
        t = split.get("_T")
        if not t:
            bad("%s %s channel split has no total" % (c, y)); continue
        parts = sum(v for k, v in split.items() if k != "_T")
        r = parts / t
        # BOTH directions. The earlier version only caught over-counting, so a split that had
        # lost half its rows passed as though the money had simply gone somewhere unnamed.
        if r > 1.02:
            bad("%s %s channel parts are %.0f%% of the total" % (c, y, r * 100))
        if r < 0.9:
            bad("%s %s channel parts are only %.0f%% of the total, rows are missing"
                % (c, y, r * 100))

for c in d["sectors"]:
    for y, groups in d["sectors"][c].items():
        whole = d["crs_total"].get(c, {}).get(y)
        if whole is None:
            bad("%s %s has sector groups but no total to check them against" % (c, y)); continue
        if not whole:
            continue
        parts = sum(groups.values())
        if abs(parts - whole) / whole > 0.02:
            # this is the check that catches a dimension that stopped being pinned, which
            # multiplies every figure and looks entirely plausible on the page
            bad("%s %s sector parts %.1f do not sum to the total %.1f" % (c, y, parts, whole))

# and the other way round, because groups that never arrived have no sum to get wrong
for c in d["crs_total"]:
    for y, whole in d["crs_total"][c].items():
        if whole and not d["sectors"].get(c, {}).get(y):
            bad("%s %s has a total but no sector groups" % (c, y))

for c in d["recipients"]:
    for y, r in d["recipients"][c].items():
        t = d["crs_total"].get(c, {}).get(y)
        if t is None:
            bad("%s %s has recipients but no total, so every share would be wrong" % (c, y))
        elif t and r and max(r.values()) > t * 1.02:
            bad("%s %s has a recipient larger than that year's total" % (c, y))

# ---------------------------------------------------------------- names, or the page prints codes
if not d["channel_names"].get("20000"):
    bad("the channel names did not load, so the page would print bare codes")
if not d["sector_names"].get("700"):
    bad("the sector names did not load")
missing = [c for cc in d["recipients"].values() for yy in cc.values() for c in yy
           if c not in d["recipient_names"]]
if missing:
    bad("%d recipient codes have no name" % len(set(missing)))
# the build falls back to the code when a name is not found, so a list that did not load is
# still full. _T is the total and is never printed.
for k in ("recipient_names", "channel_names", "sector_names"):
    bare = [c for c, n in d[k].items() if n == c and c != "_T"]
    if bare:
        bad("%d of the %s are only codes, for example %s" % (len(bare), k, bare[0]))

# ---------------------------------------------------------------- against the previous file
# THE ONLY THING THAT CATCHES A UNIFORM SHIFT. Every figure doubled is individually plausible:
# it stays inside the range, the parts still sum, the shares are unchanged. Nothing inside a
# single file contradicts it. Against last month's file it is obvious, and a whole series
# moving at once is the signature of a changed measure or unit rather than of news.
changed = "The comparison with the published file did not run, so what changed is not known."
BIG = "rose by half or more, or fell by a third or more"
if PREV and os.path.exists(PREV):
    try:
        p = json.load(io.open(PREV, encoding="utf-8"))
        # the breakdown totals as well as the headline: they come from a different query, so one
        # can be halved while the other is right
        for key, what in (("oda", "headline figure"), ("crs_total", "breakdown total")):
            moved, compared = [], []
            for c in p.get(key, {}):
                for y, o in p[key][c].items():
                    v = d[key].get(c, {}).get(y)
                    if v is None:
                        # a published year does not disappear. A short response does this.
                        bad("%s %s has lost its %s, which was %s" % (c, y, what, o))
                        continue
                    compared.append((c, y))
                    # a ratio, so that halving counts the same as doubling, written without a
                    # division so that a figure which became zero counts as well
                    if v != o and max(v, o) >= 1.5 * min(v, o):
                        moved.append((c, y, o, v))
            named = lambda c, y: "%s %s" % (d["names"].get(c, c), y)
            # every one of them, old and new, because the file is a single line of text and its
            # diff cannot be read
            diff = [(c, y, p[key][c][y], d[key][c][y]) for c, y in compared
                    if d[key][c][y] != p[key][c][y]]
            if diff:
                note("%d of the %d %ss already published changed: %s"
                     % (len(diff), len(compared), what, "; ".join(
                         "%s from %s to %s%s" % (named(c, y), o, v, " (%+.1f%%)" % ((v / o - 1) * 100) if o else "")
                         for c, y, o, v in diff)))
            new = [named(c, y) + " is %s" % v for c in d[key] for y, v in d[key][c].items()
                   if y not in p.get(key, {}).get(c, {})]
            if new:
                note("new %ss, with nothing published to compare them with: %s"
                     % (what, "; ".join(new)))
            if not moved:
                note("none of the %d %ss already published %s" % (len(compared), what, BIG))
                continue
            before = len(fail)
            # a genuine revision touches a year or two. Half the series moving is a defect.
            if len(moved) >= 0.35 * len(compared):
                bad("%d of %d %ss already published %s, for example %s %s went from %s to %s. "
                    "A whole series moving at once is a changed measure or unit, not news."
                    % ((len(moved), len(compared), what, BIG) + moved[0]))
            # the same for half of one state's figures, and for three states in four in one year,
            # where a defect is too small a share of all the figures to show above. One figure
            # alone is never refused: preliminary figures are replaced every December, and one
            # of them may move a lot. It goes in the note instead.
            for i, limit in ((0, 0.5), (1, 0.75)):
                for k in sorted({m[i] for m in moved}):
                    n, of = sum(m[i] == k for m in moved), sum(x[i] == k for x in compared)
                    if n > 1 and n >= limit * of:
                        bad("%d of the %d %ss for %s %s" % (n, of, what, k, BIG))
            if len(fail) == before:
                note("%d of the %d %ss already published %s: %s"
                     % (len(moved), len(compared), what, BIG,
                        "; ".join(named(c, y) + " went from %s to %s" % (o, v)
                                  for c, y, o, v in moved)))
        # a short response also empties what stands beside those figures
        for c in p.get("oda_net", {}):
            gone = sorted(set(p["oda_net"][c]) - set(d["oda_net"].get(c, {})))
            if gone:
                bad("%s has lost its net cash figures for %s" % (c, ", ".join(gone)))
        for key in ("recipients", "channels", "sectors"):
            for c in p.get(key, {}):
                for y, o in p[key][c].items():
                    n = len(d[key].get(c, {}).get(y, {}))
                    if n < 0.5 * len(o):
                        bad("%s %s has %d %s where %d are published" % (c, y, n, key, len(o)))
        same = all(p.get(k) == d[k] for k in
                   ("oda", "oda_net", "channels", "sectors", "crs_total", "recipients"))
        changed = ("No figure changed, only the names or the details kept beside the figures."
                   if same else "The OECD returned different figures from the published ones.")
    except Exception as e:
        note("could not compare with the previous file: %s" % e)
elif PREV:
    note("no previous file at %s to compare against" % PREV)

for w in warn:
    print("   note: " + w)
if fail:
    print("REFUSING the rebuilt oecd.json:")
    for f in fail:
        print("   " + f)
    sys.exit(1)
if NOTES:
    io.open(NOTES, "w", encoding="utf-8", newline="\n").write(
        changed + "\n\n" + "".join("- " + w + "\n" for w in warn))
print("oecd.json passes: %d states, headline to %s, %d bytes"
      % (len(rep), max(max(int(y) for y in d["oda"][c]) for c in rep), size))
