# Builds the public news feed.
#
# THE THREE LAYERS, and why they are three rather than one. A scheduled job rebuilds its
# output from upstream every run. If the public feed IS that output, then every manual
# correction, every removed false positive, every merged duplicate and every editorial
# exclusion is silently reverted on the next run, and the monitor behaves like an
# unreviewed aggregator no matter how disciplined the page looks.
#
#     provider responses
#       -> news-candidates.json     regenerated freely, never published
#       -> news-decisions.json      persistent, hand-editable, never overwritten here
#       -> news-feed.json           what the page reads, written atomically after the guard
#
# Publication decisions live in the middle file, keyed by the stable item id, so they
# survive every rebuild.
#
# IT ACCUMULATES. Each run merges what it just fetched into the feed that is already published,
# keyed on the stable item id, then applies the horizon to the union. A run that finds five new
# items therefore publishes a feed of two hundred and five, not a feed of five. This is the
# difference between a monitor and a snapshot, and it is what lets a scheduled job survive
# sources that answer thinly or not at all.
#
# Run:  python tools/news/build_news.py            (fetch live, merge, write candidates + feed)
#       python tools/news/build_news.py --offline  (rebuild the feed from existing candidates)
#       python tools/news/build_news.py --dry      (fetch and report, write nothing)
#       python tools/news/build_news.py --seed X   (merge into the feed at X, a file or a URL,
#                                                   for CI. If X cannot be read, decline.)
#       python tools/news/build_news.py --fresh    (do not merge: rebuild from this run alone)

import hashlib, io, json, os, sys, time
import datetime as dt

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
sys.path.insert(0, HERE)

import pipeline as P                                                    # noqa: E402
from registry import (enabled_sources, source_by_id, SOURCES, REGISTRY_VERSION,
                      PERIODIC_TITLE_TERMS, ADVOCACY_TITLE_TERMS,
                      COMMEMORATIVE_TERMS)  # noqa: E402
from providers import fetch_source                                      # noqa: E402

CANDIDATES = os.path.join(ROOT, "news-candidates.json")
DECISIONS = os.path.join(ROOT, "news-decisions.json")
FEED = os.path.join(ROOT, "news-feed.json")
REGISTER = os.path.join(ROOT, "data.json")

SCHEMA_VERSION = 2          # 2: a story whose source gives only a day says so in published_precision
FEED_LIMIT = 240          # what the page is served. Older items stay in candidates.
STALE_HOURS = 12          # beyond this the page says so rather than implying freshness

# THE HORIZON. ReliefWeb's ?search= returns relevance-ranked results rather than
# date-ranked ones, so a query for "waqf" happily returns a 2023 report. Measured on the
# first real run: median item age 66 days and an oldest of 1,244. A development is news, so
# anything past this horizon is dropped from the published feed. It stays in
# news-candidates.json, where it is still searchable evidence, and the number dropped is
# printed on every run so the horizon can never quietly discard everything.
HORIZON_DAYS = 180

# HOW LONG A SOURCE MAY SAY NOTHING before the owner hears about it. Counted in days and not in
# runs, because ReliefWeb refuses single runs all the time and answers the next one. The run is
# failed once when a source passes the first number and then once per the second number while it
# stays silent, never on every run: a red cross twelve times a day is a signal nobody reads.
SILENT_DAYS = 3
REMIND_DAYS = 7


def jload(path, default=None):
    if not os.path.exists(path):
        return default
    with io.open(path, encoding="utf-8") as f:
        return json.load(f)


def jwrite_atomic(path, obj):
    """Write to a sibling temp file and replace. A reader must never see half a feed, and
    a crashed run must never leave a truncated one behind."""
    tmp = path + ".tmp"
    with io.open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1, sort_keys=False)
        f.write("\n")
    os.replace(tmp, path)


def run_id():
    return "run-" + dt.datetime.now(P.UTC).strftime("%Y%m%dT%H%M%SZ")


# --------------------------------------------------------------------------- decisions
def default_decisions():
    return {
        "_comment": [
            "The persistent editorial layer. Hand-edited, and never overwritten by the",
            "build. Keys are the stable item id from news-candidates.json.",
            "",
            "Per item, any of:",
            "  status      published | hidden | rejected   (hidden and rejected never ship)",
            "  is_top      true pins the item to Top Developments regardless of score",
            "  priority    integer, lower sorts first among pinned items",
            "  title       a corrected headline, used instead of the provider's",
            "  description a corrected or human-written factual line",
            "  country     a corrected primary_gcc_country",
            "  topic       a corrected primary_topic",
            "  event_type  a corrected event type",
            "  drop_orgs   list of register_ids whose match was wrong",
            "  cluster_id  force this item into a cluster, to merge coverage by hand",
            "  note        an editor's note, shown to nobody, kept for the record",
            "",
            "Blocked domains and blocked ids apply to every future run."
        ],
        "blocked_domains": [],
        "blocked_ids": [],
        "items": {}
    }


def apply_decisions(items, dec):
    """Returns (kept, stats). Corrections are recorded on the item so the run report can
    say how many were applied, which is the only way to notice that the decisions file has
    silently stopped matching anything."""
    blocked_domains = {d.lower() for d in dec.get("blocked_domains") or []}
    blocked_ids = set(dec.get("blocked_ids") or [])
    per_item = dec.get("items") or {}
    stats = {"blocked_domain": 0, "blocked_id": 0, "hidden": 0, "corrected": 0,
             "pinned": 0, "unmatched_decisions": 0}
    out = []
    for it in items:
        if it["publisher_domain"] in blocked_domains:
            stats["blocked_domain"] += 1
            continue
        if it["id"] in blocked_ids:
            stats["blocked_id"] += 1
            continue
        d = per_item.get(it["id"])
        if d:
            applied = False
            st = d.get("status")
            if st in ("hidden", "rejected"):
                stats["hidden"] += 1
                continue
            if st:
                it["editorial"]["status"] = st
            for src, dst in (("title", "title"), ("description", "description"),
                             ("country", "primary_gcc_country"),
                             ("topic", "primary_topic"),
                             ("event_type", "event_type")):
                if d.get(src):
                    it[dst] = d[src]
                    applied = True
            if d.get("is_top"):
                it["editorial"]["is_top"] = True
                it["editorial"]["priority"] = d.get("priority")
                stats["pinned"] += 1
            if d.get("drop_orgs"):
                drop = set(d["drop_orgs"])
                it["organisations"] = [o for o in it["organisations"]
                                       if o.get("register_id") not in drop]
                applied = True
            if d.get("cluster_id"):
                it["cluster_id"] = d["cluster_id"]
                applied = True
            if d.get("note"):
                it["editorial"]["editor_note"] = d["note"]
            it["editorial"]["reviewed"] = True
            if applied:
                stats["corrected"] += 1
        out.append(it)
    ids = {i["id"] for i in items}
    stats["unmatched_decisions"] = len([k for k in per_item if k not in ids])
    return out, stats


# --------------------------------------------------------------------------- the run
def load_previous(argv):
    """The feed to accumulate into: the seed if one was given, otherwise the local copy.

    The seed is how the scheduled job reaches the feed it published last time, which lives on a
    branch rather than in the checkout. Returns None when a seed was given and cannot be read,
    and the run then declines.

    IT USED TO FALL BACK TO THE COMMITTED COPY, and that is how two thirds of the published
    news was lost. On 25 November 2026 one read answered HTTP 429, the run merged into the
    August copy instead, and 33 items replaced 104. The guard compared 33 with the 43 in the
    August copy and saw nothing wrong. Only a 404 still falls back, because that is the very
    first run, when nothing has been published yet."""
    for i, a in enumerate(argv):
        if a == "--seed" and i + 1 < len(argv):
            src, is_url = argv[i + 1], "://" in argv[i + 1]
            for pause in ((10, 30, 0) if is_url else (0,)):
                try:
                    if is_url:
                        import urllib.request
                        req = urllib.request.Request(
                            src, headers={"User-Agent": "gccphilanthropy-build"})
                        with urllib.request.urlopen(req, timeout=45) as f:
                            d = json.loads(f.read().decode("utf-8"))
                    else:
                        d = jload(src) or {}
                    if not d.get("items"):
                        raise ValueError("it holds no items")
                    print("seed: read %d items from %s" % (len(d["items"]), src))
                    return d
                except Exception as e:
                    print("seed: could not read %s (%s)." % (src, e))
                    if getattr(e, "code", None) == 404:
                        break
                    if not pause:
                        return None
                    time.sleep(pause)
            break
    d = jload(FEED) or {}
    if d:
        print("seed: %d items from the local news-feed.json" % len(d.get("items") or []))
    return d


def source_health(statuses, prev_feed, now_iso):
    """When each enabled source last returned a record. Carried from run to run in the feed.

        last_ok     the last run in which it returned at least one record, or null if that has
                    never been seen
        count_from  where the silence is counted from
        reported    the run that was failed because of this silence, or null

    THE FIRST RUN AFTER THIS WAS ADDED reads a feed with no such block. It takes the last
    published feed as the starting line: a source that had answered in it is known to have
    answered then, and one that had not starts its count there instead of being reported at once
    for a silence nobody had measured."""
    now = P.parse_iso(now_iso)
    old = prev_feed.get("source_health") or {}
    start = prev_feed.get("feed_updated_at")
    start = start if P.parse_iso(start) else now_iso

    def answered(sts):
        return {s.get("source_id") for s in sts or [] if s.get("ok") and s.get("records")}
    now_ok, then_ok = answered(statuses), answered(prev_feed.get("provider_status"))

    def days(iso):
        return (now - P.parse_iso(iso)).total_seconds() / 86400.0
    out = {}
    for s in enabled_sources():
        sid = s["id"]
        h = dict(old.get(sid) or {"last_ok": start if sid in then_ok else None,
                                  "count_from": start, "reported": None})
        if sid in now_ok:
            h = {"last_ok": now_iso, "count_from": now_iso, "reported": None}
        elif days(h["count_from"]) >= SILENT_DAYS and (
                not h["reported"] or days(h["reported"]) >= REMIND_DAYS):
            h["reported"] = now_iso
        out[sid] = h
    return out


def merge_items(previous, fresh, schema=SCHEMA_VERSION):
    """Union by stable id, oldest state preserved. `schema` is the one `previous` was written in.

    The id is a hash of the canonical URL alone, so a corrected headline does not create a
    second copy of the same article. An item already known keeps the record it already had,
    including any editorial decision recorded against it; only genuinely new ids are added."""
    by_id, was_timed = {}, set()
    for it in previous:
        if not isinstance(it, dict) or not it.get("id"):
            continue
        # REHYDRATE. The public feed does not carry the pipeline's scratch fields, so an item
        # read back from it has to have them re-derived before deduplicate() can compare it.
        # All three come from the title, so nothing is guessed and nothing internal has to be
        # published to every reader in order to make this work.
        t = it.get("title") or ""
        # read from the text again, so a better rule also reaches the stories already published
        it["description"] = P.strip_post_tail(it.get("description"), t)
        # Since schema 2 the countries can come from more of the text than is stored, so they are not
        # read again here. Below, a story its source still carries gets them fresh.
        if schema < 2:
            it["destination_countries"] = P.destinations_in(
                P.fold(t + " " + (it["description"] or "")), it.get("primary_gcc_country"))
        # before schema 2, exactly midnight was nearly always a date that had been taken for a
        # time. Since then it is a story that really came out at that minute.
        if schema < 2 and it.get("published_precision") == "datetime" \
                and str(it.get("published_at") or "").endswith("T00:00:00Z"):
            it["published_precision"] = "date"
            was_timed.add(it["id"])
        it.setdefault("_title_key", P.title_key(t))
        it.setdefault("_title_letters", P.title_key_letters(t))
        it.setdefault("_periodic", bool(P.any_phrase(P.fold(t), PERIODIC_TITLE_TERMS)))
        it.setdefault("_advocacy", bool(P.any_phrase(P.fold(t), ADVOCACY_TITLE_TERMS)))
        it.setdefault("_commemorative",
                      bool(P.any_phrase(P.fold(t), COMMEMORATIVE_TERMS)))
        by_id[it["id"]] = it
    added = 0
    for it in fresh:
        if not it.get("id"):
            continue
        if it["id"] in by_id:
            old = by_id[it["id"]]
            old["destination_countries"] = it.get("destination_countries") or []
            # the source still carries the story and gives that very minute, so it was a time
            if it["id"] in was_timed and it.get("published_precision") == "datetime" \
                    and it.get("published_at") == old.get("published_at"):
                old["published_precision"] = "datetime"
            continue
        by_id[it["id"]] = it
        added += 1
    return list(by_id.values()), added


def main(argv):
    offline = "--offline" in argv
    dry = "--dry" in argv
    fresh_only = "--fresh" in argv
    rid = run_id()
    started = time.time()

    reg = jload(REGISTER)
    if not reg or "rows" not in reg or "keys" not in reg:
        print("FATAL: data.json is missing or malformed. The register is the matching source.")
        return 2
    index, skipped = P.build_register_index(reg)
    print("register: %d rows, %d names indexed for matching, %d skipped as too generic"
          % (len(reg["rows"]), len(index), skipped))

    statuses, raws = [], []
    if offline:
        cand = jload(CANDIDATES) or {}
        items = cand.get("items") or []
        print("offline: %d candidates read from news-candidates.json" % len(items))
        statuses = cand.get("provider_status") or []
    else:
        srcs = enabled_sources()
        print("fetching %d enabled sources (%d defined, %d disabled with a stated reason)"
              % (len(srcs), len(SOURCES), len(SOURCES) - len(srcs)))
        for s in srcs:
            got, st = fetch_source(s)
            raws.extend(got)
            statuses.extend(st)
            for x in st:
                print("  %-18s %-28s http=%-5s records=%-4s %s"
                      % (s["id"], (x.get("query") or "-")[:28], x.get("http"),
                         x.get("records"), x.get("error") or ""))

        # normalise
        items, rejects = [], {}
        for r in raws:
            it, why = P.normalise(r, index, source_by_id)
            if it is None:
                rejects[why] = rejects.get(why, 0) + 1
                continue
            it["provenance"]["ingestion_run_id"] = rid
            items.append(it)
        print("\nnormalised: %d admitted of %d raw candidates" % (len(items), len(raws)))
        print("rejected, by reason:")
        for why, n in sorted(rejects.items(), key=lambda kv: -kv[1])[:14]:
            print("  %-4d %s" % (n, why))

    # ACCUMULATE. What this run found is merged into what was already published, so a thin run
    # adds to the record instead of replacing it.
    newly_found = len(items)
    prev_items_for_guard = []
    prev_feed = {}
    if fresh_only:
        print("accumulate: --fresh, so this run stands alone")
        added = newly_found
    else:
        prev_feed = load_previous(argv)
        if prev_feed is None:
            print("\nNOT PUBLISHED: the feed published last time could not be read, and merging "
                  "into anything older would delete what is only held there.")
            return 3
        prev_items_for_guard = prev_feed.get("items") or []
        items, added = merge_items(prev_items_for_guard, items,
                                   prev_feed.get("schema_version") or 1)
        print("accumulate: %d already known, %d new this run, %d in the union"
              % (len(prev_feed.get("items") or []), added, len(items)))

    # THE HORIZON IS A FLAG HERE, NOT A DELETION. Marked before deduplication so that a
    # fresh item is never dropped as the duplicate of one that will not be published, and
    # kept in the candidates file either way, because that file is the record of what the run
    # actually saw. Only the feed is pruned.
    cutoff = dt.datetime.now(P.UTC) - dt.timedelta(days=HORIZON_DAYS)
    stale_n = 0
    for it in items:
        t = P.parse_iso(it.get("published_at"))
        it["beyond_horizon"] = bool(t and t < cutoff)
        if it["beyond_horizon"]:
            stale_n += 1
    # deduplication prefers a publishable item over one that is past the horizon, so the
    # survivor of a pair is the one that can actually ship
    items.sort(key=lambda x: (x.get("beyond_horizon", False),))
    print("horizon: %d of %d items are older than %d days. They stay in candidates and are "
          "not published." % (stale_n, len(items), HORIZON_DAYS))

    # deduplicate and cluster
    kept, dropped, notes = P.deduplicate(items)
    print("\ndeduplication: %s" % "; ".join(notes))

    # LAST RUN'S SELECTION IS NOT A PIN. is_top is saved in the feed, read back on the next run,
    # and apply_decisions uses the same field for a manual pin, so a story chosen once stayed a
    # Top Development until it was 180 days old. Only news-decisions.json can pin.
    for it in kept:
        it["editorial"].update({"is_top": False, "top_rank": None, "priority": None})

    # the persistent editorial layer
    dec = jload(DECISIONS)
    if dec is None:
        dec = default_decisions()
        if not dry:
            jwrite_atomic(DECISIONS, dec)
            print("created news-decisions.json (empty, hand-editable)")
    kept, dstats = apply_decisions(kept, dec)
    print("decisions applied: %s" % ", ".join("%s=%s" % kv for kv in dstats.items()))
    if dstats["unmatched_decisions"]:
        print("  NOTE: %d decisions reference ids not in this run. Expected as items age "
              "out; investigate if it grows." % dstats["unmatched_decisions"])

    # rank
    now = dt.datetime.now(P.UTC)
    top = P.pick_top([i for i in kept if not i.get("beyond_horizon")], now)
    rank = {t["id"]: n + 1 for n, t in enumerate(top)}
    for it in kept:
        it["is_top"] = it["id"] in rank
        it["editorial"]["is_top"] = it["id"] in rank
        # the ORDER, carried explicitly. The page must not re-derive the ranking from the
        # feed's date sort, which is what made the newest top item the lead.
        it["editorial"]["top_rank"] = rank.get(it["id"])

    kept.sort(key=lambda x: (x["published_at"] or "", x["id"]), reverse=True)

    # candidates: everything, with the working fields, for debugging and for the decisions
    # file to be written against
    if not dry and not offline:
        jwrite_atomic(CANDIDATES, {
            "schema_version": SCHEMA_VERSION, "generated_at": P.now_iso(),
            "ingestion_run_id": rid, "registry_version": REGISTRY_VERSION,
            "provider_status": statuses,
            "items": [strip_working(dict(i), keep_debug=True) for i in kept],
        })

    # the public feed: inside the horizon, trimmed, with the working fields removed
    publishable = [i for i in kept if not i.get("beyond_horizon")]
    feed_items = [strip_working(dict(i)) for i in publishable[:FEED_LIMIT]]
    counts = {}
    for i in feed_items:
        counts[i["discovered_via"]] = counts.get(i["discovered_via"], 0) + 1
    publishers = sorted({i["publisher"] for i in feed_items})
    # THE FRESHNESS TIMESTAMP IS WHEN A SOURCE WAS LAST CONTACTED, not when this script ran.
    # --offline reads candidates from disk and previously stamped feed_updated_at = now, which
    # cleared the stale notice and told readers the feed had just refreshed when nothing had
    # been fetched at all.
    #
    # THE SAME GOES FOR A RUN IN WHICH NO SOURCE ANSWERED. It used to stamp the time of the run,
    # so a total outage looked like a feed refreshed a minute ago. The old stamp stays. The feed
    # is still published, because that is where the days of silence are counted.
    stamp = P.now_iso()
    ok_sources = len([s for s in statuses if s.get("ok") and s.get("records")])
    if offline:
        cand_meta = jload(CANDIDATES) or {}
        contacted = cand_meta.get("generated_at") or (jload(FEED) or {}).get("feed_updated_at")
        if not contacted:
            print("FATAL: --offline cannot establish when a source was last contacted, so it "
                  "cannot honestly stamp the feed.")
            return 4
        print("offline: feed_updated_at stays at %s, when the sources were last contacted"
              % contacted)
    elif not ok_sources and prev_feed.get("feed_updated_at"):
        contacted = prev_feed["feed_updated_at"]
        print("NO SOURCE ANSWERED: feed_updated_at stays at %s" % contacted)
    else:
        contacted = stamp

    feed = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": stamp,
        "feed_updated_at": contacted,
        "ingestion_run_id": rid,
        "registry_version": REGISTRY_VERSION,
        "stale_after_hours": STALE_HOURS,
        "horizon_days": HORIZON_DAYS,
        "coverage": {
            "items": len(feed_items),
            "publishers": len(publishers),
            "sources_enabled": len([s for s in SOURCES if s.get("enabled")]),
            "sources_defined": len(SOURCES),
            "by_discovery": counts,
            "register_names_indexed": len(index),
        },
        "provider_status": [{k: v for k, v in s.items() if k != "url"} for s in statuses],
        "source_health": (prev_feed.get("source_health") or {}) if offline
                         else source_health(statuses, prev_feed, stamp),
        "items": feed_items,
    }

    # THE PUBLICATION GUARD, now that the feed accumulates. The union can only shrink through
    # the horizon, so a real collapse means something went wrong with the merge rather than
    # with the news, and that is what this checks. A run that simply found nothing new is
    # normal and publishes the unchanged union.
    prev_n = len(prev_items_for_guard)
    refuse = None
    if not feed_items:
        refuse = "the union is empty, which cannot be right if anything was ever published."
    elif prev_n >= 20 and len(feed_items) < prev_n * 0.6 and not fresh_only:
        refuse = ("the union fell from %d to %d, which the horizon alone should not do. "
                  "Something is wrong with the merge rather than with the news."
                  % (prev_n, len(feed_items)))
    elif not offline and ok_sources == 0 and added == 0 and not prev_n:
        refuse = ("no provider answered and there is nothing already published to stand on.")

    if refuse:
        print("\nNOT PUBLISHED: " + refuse)
        print("news-candidates.json was still written, so the run can be inspected.")
        # NAME THE LIKELY CAUSE rather than leaving it to be worked out from a log. A source
        # that normally carries most of the feed and returned nothing is a blocked source, not
        # a quiet news day, and saying which one turns a red cross into an instruction.
        dead = [s for s in statuses if not s.get("records")]
        by_src = {}
        for s in dead:
            by_src.setdefault(s["source_id"], []).append(s.get("http"))
        for sid, codes in sorted(by_src.items()):
            src = source_by_id(sid) or {}
            print("   %s returned nothing on %d request(s), status %s"
                  % (src.get("name", sid), len(codes),
                     ", ".join(sorted({str(c) for c in codes}))))
        if any(sid == "reliefweb_rss" for sid in by_src):
            print("   ReliefWeb blocks datacentre addresses, so a scheduled run cannot read "
                  "its RSS. The supported route is its v2 API, which needs an appname: request "
                  "one at https://apidoc.reliefweb.int/parameters#appname and set it as the "
                  "RELIEFWEB_APPNAME repository secret. The adapter is already written.")
        # exit 3 is a DELIBERATE decline, and the workflow reports it as a notice rather than a
        # failure. A red cross twelve times a day for a known cause is a signal nobody reads.
        return 3

    if dry:
        print("\n--dry: nothing written. %d items would ship, %d top developments."
              % (len(feed_items), len(top)))
    else:
        jwrite_atomic(FEED, feed)
        print("\nwrote news-feed.json: %d items, %d publishers, %d top developments, %d bytes"
              % (len(feed_items), len(publishers), len(top), os.path.getsize(FEED)))

    print("\nTOP DEVELOPMENTS chosen (score is internal and never rendered):")
    for t in top:
        print("  %5.1f  %-22s %-26s %s" % (t["_score"], t["primary_gcc_country"][:22],
                                           t["primary_topic"][:26], t["title"][:70]))
    if len(top) < 4:
        print("  (%d of 4 slots filled. Weak positions are left empty by design.)" % len(top))
    print("\naccumulated: %d new this run, %d published in total" % (added, len(feed_items)))
    print("run %s finished in %.1fs" % (rid, time.time() - started))
    return 0


WORKING = ("_title_key", "_title_letters", "_periodic", "_dupes", "_also", "_sig",
           "_score", "_score_parts", "is_top")


def strip_working(it, keep_debug=False):
    if keep_debug:
        it["_also"] = sorted(it.get("_also") or [])
        it.pop("_sig", None)
        return it
    for k in WORKING:
        it.pop(k, None)
    return it


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
