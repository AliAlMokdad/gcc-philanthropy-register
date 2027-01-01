# Feeds the guard deliberately corrupted builds and requires it to refuse each one.
#
#   python tools/build-oecd/test_guard.py
#
# Every mutation below is one that an earlier version of check_oecd.py accepted and would
# therefore have published. A guard nobody attacks is a guard nobody has tested.
import io, json, os, shutil, subprocess, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
LIVE = os.path.join(ROOT, "oecd.json")
CHECK = os.path.join(HERE, "check_oecd.py")
good = json.load(io.open(LIVE, encoding="utf-8"))


PREV = os.path.join(tempfile.gettempdir(), "oecd_prev_for_test.json")
NOTES = os.path.join(tempfile.gettempdir(), "oecd_notes_for_test.md")


def run():
    """The guard is given the previous file, exactly as the scheduled job gives it, because
    a uniform shift is invisible without history and that is the whole point of the check."""
    r = subprocess.run([sys.executable, CHECK, PREV, NOTES],
                       capture_output=True, text=True, cwd=ROOT)
    return r.returncode, (r.stdout + r.stderr).strip()


def mutate(name, fn, expect_reject=True, says=""):
    """says is text the owner must find in the pull request when the build is accepted."""
    backup = LIVE + ".bak"
    if os.path.exists(NOTES):
        os.remove(NOTES)
    shutil.copy(LIVE, backup)
    try:
        d = json.loads(json.dumps(good))
        out = fn(d)
        text = out if isinstance(out, str) else json.dumps(d, ensure_ascii=False,
                                                           separators=(",", ":"), sort_keys=True)
        io.open(LIVE, "w", encoding="utf-8", newline="\n").write(text)
        code, msg = run()
        rejected = code != 0
        notes = io.open(NOTES, encoding="utf-8").read() if os.path.exists(NOTES) else ""
        ok = rejected == expect_reject and says in notes
        first = [l.strip() for l in msg.splitlines() if l.strip().startswith(("the ", "SAU", "ARE",
                 "QAT", "KWT", "file", "no ", "oecd", "%d" % 0 if False else "zz"))]
        why = ""
        if rejected:
            lines = [l.strip() for l in msg.split("REFUSING", 1)[-1].splitlines()[1:] if l.strip()]
            why = lines[0][:78] if lines else ""
        print("  %-4s %-46s %s" % ("PASS" if ok else "FAIL", name,
              ("refused: " + why) if rejected else "ACCEPTED"))
        return ok
    finally:
        shutil.move(backup, LIVE)


shutil.copy(LIVE, PREV)          # the known good file stands in for last month's
print("attacking the guard with builds that must never be published")
results = []

results.append(mutate("the file is unchanged and correct",
                      lambda d: None, expect_reject=False))
results.append(mutate("every headline figure doubled", lambda d: d["oda"].update(
    {c: {y: v * 2 for y, v in d["oda"][c].items()} for c in d["oda"]})))
results.append(mutate("headline figures in thousands, not millions", lambda d: d["oda"].update(
    {c: {y: v * 1000 for y, v in d["oda"][c].items()} for c in d["oda"]})))
results.append(mutate("the latest year of channel data is missing",
    lambda d: [d["channels"]["SAU"].pop(max(d["channels"]["SAU"], key=int))]))
results.append(mutate("half the channel rows lost",
    lambda d: [d["channels"]["SAU"][y].update({k: (0 if i % 2 else v)
        for i, (k, v) in enumerate(d["channels"]["SAU"][y].items()) if k != "_T"})
        for y in d["channels"]["SAU"]]))
results.append(mutate("a negative NGO share",
    lambda d: d["channels"]["QAT"][max(d["channels"]["QAT"], key=int)].update({"20000": -5.0})))
results.append(mutate("a CRS total removed",
    lambda d: d["crs_total"]["ARE"].pop(max(d["crs_total"]["ARE"], key=int))))
results.append(mutate("the measure quietly changed to net cash",
    lambda d: d["meta"]["queries"]["headline"].update({"measure": "1010", "flow": "1140"})))
results.append(mutate("NaN in a figure",
    lambda d: json.dumps(d, separators=(",", ":")).replace(
        '"' + max(d["oda"]["SAU"], key=int) + '":' + repr(d["oda"]["SAU"][max(d["oda"]["SAU"], key=int)]),
        '"' + max(d["oda"]["SAU"], key=int) + '":NaN', 1)))
results.append(mutate("a sector group that no longer sums to its total",
    lambda d: [d["sectors"]["SAU"][y].update({"100": d["sectors"]["SAU"][y].get("100", 0) + 900})
               for y in list(d["sectors"]["SAU"])[:1]]))
results.append(mutate("a recipient larger than the whole year",
    lambda d: d["recipients"]["KWT"][max(d["recipients"]["KWT"], key=int)].update(
        {"IRQ": d["crs_total"]["KWT"][max(d["crs_total"]["KWT"], key=int)] * 3})))
results.append(mutate("the channel names failed to load",
    lambda d: d.update({"channel_names": {}})))
results.append(mutate("a headline year in the future",
    lambda d: d["oda"]["QAT"].update({"2031": 900.0})))
results.append(mutate("units switched so a figure is absurd",
    lambda d: d["oda"]["SAU"].update({max(d["oda"]["SAU"], key=int): 95000.0})))
results.append(mutate("every headline figure halved", lambda d: d["oda"].update(
    {c: {y: v / 2 for y, v in d["oda"][c].items()} for c in d["oda"]})))


def halve(o):
    return {k: halve(v) for k, v in o.items()} if isinstance(o, dict) else o / 2


results.append(mutate("every breakdown figure halved",
    lambda d: d.update({k: halve(d[k]) for k in
                        ("channels", "sectors", "crs_total", "recipients")})))
results.append(mutate("the latest headline year is missing",
    lambda d: d["oda"]["SAU"].pop(max(d["oda"]["SAU"], key=int))))
results.append(mutate("the latest NGO observation is missing",
    lambda d: d["channels"]["SAU"][max(d["channels"]["SAU"], key=int)].pop("20000")))
results.append(mutate("all recipients are missing",
    lambda d: d.update({"recipients": {}})))

# ONE STATE OR ONE YEAR, which the share of all the figures together is too blunt to see
SPLIT = ("channels", "sectors", "crs_total", "recipients")
shared = max(y for y in good["oda"]["SAU"] if all(y in s for s in good["oda"].values()))


def times(o, n):
    return {k: times(v, n) for k, v in o.items()} if isinstance(o, dict) else round(o * n, 1)


results.append(mutate("one state doubled in every year",
    lambda d: d["oda"].update({"SAU": times(d["oda"]["SAU"], 2)})))
results.append(mutate("one state ten times too high",
    lambda d: d["oda"].update({"KWT": times(d["oda"]["KWT"], 10)})))
results.append(mutate("one state reported as zero in every year",
    lambda d: d["oda"].update({"QAT": times(d["oda"]["QAT"], 0)})))
results.append(mutate("one state doubled in its breakdown only",
    lambda d: [d[k].update({"SAU": times(d[k]["SAU"], 2)}) for k in SPLIT]))
results.append(mutate("one year doubled for every state",
    lambda d: [s.update({shared: s[shared] * 2}) for s in d["oda"].values()]))
results.append(mutate("all sector groups are missing",
    lambda d: d.update({"sectors": {}})))
results.append(mutate("one state's latest sector groups are missing",
    lambda d: d["sectors"]["SAU"].pop(max(d["sectors"]["SAU"], key=int))))
for block in ("recipient_names", "channel_names", "sector_names"):
    results.append(mutate("%s replaced by bare codes" % block,
        lambda d: d.update({block: {k: k for k in d[block]}})))


results.append(mutate("every recipient list cut to one name",
    lambda d: [yy.update({y: dict(list(yy[y].items())[:1]) for y in yy}) for yy in d["recipients"].values()]))
results.append(mutate("all net cash figures are missing",
    lambda d: d.update({"oda_net": {}})))
results.append(mutate("only the latest year of channels came back",
    lambda d: d.update({"channels": {c: {max(yy, key=int): yy[max(yy, key=int)]}
                                     for c, yy in d["channels"].items()}})))


def december(d):
    """A real release, which must NOT be refused: every state gains a year, and one figure
    published earlier in the year as preliminary turns out to be half what it was."""
    for k in ("oda", "oda_net") + SPLIT:
        for s in d[k].values():
            s[str(int(max(s, key=int)) + 1)] = json.loads(json.dumps(s[max(s, key=int)]))
    d["oda"]["ARE"][shared] = round(d["oda"]["ARE"][shared] / 2, 1)


results.append(mutate("a new year, and one earlier figure halved", december, expect_reject=False,
    says="United Arab Emirates %s went from" % shared))
results.append(mutate("a new year is named as one nothing can check", december, expect_reject=False,
    says="new headline figures"))
results.append(mutate("a small revision is named, old and new",
    lambda d: d["oda"]["KWT"].update({shared: round(d["oda"]["KWT"][shared] * 1.1, 1)}),
    expect_reject=False, says="Kuwait %s from %s to" % (shared, good["oda"]["KWT"][shared])))
results.append(mutate("net cash below zero, which can really happen",
    lambda d: d["oda_net"]["KWT"].update({shared: -12.5}), expect_reject=False))
results.append(mutate("only a name changed, and the notes say so",
    lambda d: d["recipient_names"].update({"EGY": "Arab Republic of Egypt"}),
    expect_reject=False, says="No figure changed"))

print("")
if all(results):
    print("all %d attacks handled" % len(results))
    sys.exit(0)
print("%d of %d NOT handled, the guard would publish corrupt data"
      % (results.count(False), len(results)))
sys.exit(1)
