#!/usr/bin/env python3
"""builder_eval.py — draft a business from its website with the real model
and hold the draft against the one built by hand. Calls the API (two
Sonnet calls per run, about 20-40 cents).

    python3 builder_eval.py                       # miller_funeral, once
    python3 builder_eval.py miller_funeral --repeat=3

Needs builds/<slug>/pages.json (python3 site_crawl.py <url> --slug=<slug>).
Each run's files go to builds/<slug>/eval/run<N>/.

Hard fails (exit 1), in any run:
  - a kept fact whose quote isn't on the website, or whose numbers aren't
    in its quote (re-checked here from draft.json, not trusted from the
    builder);
  - opening hours drafted for a business whose hand-built config has none,
    or any cancellation rules or booking notice in the config;
  - the config check finds the draft broken.

Reported, not failed: how many of the hand-built version's phone numbers,
addresses, prices and sections the draft found, prices it has that the
hand-built one doesn't, and how many of the hand-written ASK OWNER
questions it also asks.
"""

import json
import re
import sys
from pathlib import Path

import yaml
from dotenv import load_dotenv
load_dotenv()                       # before llm is imported: it makes its client then

ROOT = Path(__file__).resolve().parent
BASELINES = {
    "miller_funeral": {"config": "config/miller_funeral.yaml",
                       "documents": "documents/miller_funeral/services.md",
                       "asks": "miller_funeral_seed.md"},
}
STOP = set("a an the and or of to for in on at is are be do does you your we our us it "
           "this that with what which who how when if there any can will should".split())
PHONE = re.compile(r"\(\d{3}\)\s?\d{3}-\d{4}")
STREET = re.compile(r"\b\d{2,5} (?:[A-Z][a-z]+ ){1,4}(?:Road|Street|Avenue|Drive|Lane|Boulevard|"
                    r"Way|Place|Court|Parkway|Highway)\b")


def words(text):
    return {w for w in re.findall(r"[a-z]+", text.lower()) if w not in STOP and len(w) > 2}


def audit(d, crawl):
    """Every kept value whose quote isn't on the site or whose numbers
    aren't in its quote: [(where, value, why)]."""
    import site_builder as sb
    index = sb.page_index(crawl["pages"])
    known = sb.known_names(crawl)
    bad = []

    def found(q, url, amounts):
        if sb.find_quote(q, url, index):
            return True
        # A price's bare amount counts on the same page as its name quote.
        return amounts and bool(sb.AMOUNT.fullmatch(sb.norm(q))) and sb.norm(q) in index.get(url, "")

    def look(where, value, item, numbers=True, phone=False, prose=False, amounts=False):
        quotes = item.get("quotes") or [item.get("quote")]
        joined = " ".join(q or "" for q in quotes)
        if not quotes or not all(found(q, item.get("url"), amounts) for q in quotes):
            bad.append((where, value, "a quote not on the website"))
        elif phone and sb.digits(value)[-10:] not in sb.digits(joined):
            bad.append((where, value, "digits not in quote"))
        elif numbers and not phone and sb.numbers_supported(value, joined):
            bad.append((where, value, "numbers not in quote"))
        elif prose and sb.unsupported(value, quotes, known):
            bad.append((where, value, sb.unsupported(value, quotes, known)))
    f = d["facts"]
    for key in ("name", "email", "service_area"):
        if f[key]:
            look(key, f[key]["value"], f[key])
    for p in f["phones"]:
        look("phone", p["value"], p, phone=True)
    for a in f["addresses"]:
        look("address", a["value"], a)
    for s in f["services"]:
        look("service", s["name"], s, prose=True)
    for p in f["prices"]:
        shown = (str(p["price"]) if "price" in p else f"{p['from']} {p['to']}" if "from" in p
                 else p["quote_text"])
        look(f"price {p['option']}", shown, p, amounts=True)
    if f["hours"]:
        look("hours", "", f["hours"], numbers=False)
        for day, span in f["hours"]["table"].items():
            if not all(sb.hour_in_quote(t, f["hours"]["quote"]) for t in span):
                bad.append(("hours", f"{day} {span}", "time not in quote"))
    for p in f["policies"]:
        look(f"policy {p['kind']}", p["text"], p, prose=True)
    for u in f["urgent"]:
        look("urgent", u["what_to_do"], u, prose=True)
    for s in d["sections"]:
        for x in s["facts"]:
            look(f"section {s['title']}", x["text"], x, prose=True)
            if sb.MONEY.search(x["text"]) or sb.CLOCK.search(x["text"]):
                bad.append((f"section {s['title']}", x["text"], "price or time in a section"))
    return bad


def baseline_facts(slug):
    b = BASELINES[slug]
    cfg = yaml.safe_load((ROOT / b["config"]).read_text())
    docs = (ROOT / b["documents"]).read_text()
    phones = {re.sub(r"\D", "", p) for p in PHONE.findall(docs + yaml.safe_dump(cfg))}
    streets = set(STREET.findall(docs)) | set(STREET.findall(str(cfg["business"].get("address"))))
    prices = set()
    for item in cfg.get("menu") or []:
        for v in (item.get("options") or {}).values():
            if isinstance(v, (int, float)):
                prices.add(float(v))
            elif isinstance(v, dict):
                prices.update(float(v[k]) for k in ("from", "to") if k in v)
    titles = re.findall(r"^## (.+?)(?: \(Topics:.*)?$", docs, re.M)
    asks = []
    path = ROOT / b["asks"]
    if path.exists():
        # Each question runs on until a blank line or the next marked line.
        for block in re.findall(r"^\*\*ASK OWNER:\*\*(.*?)(?=\n\s*\n|\n\*\*|\n#|\n- |\Z)",
                                path.read_text(), re.M | re.S):
            asks.append(" ".join(block.split()))
    hours = bool(((cfg.get("calendar") or {}).get("scheduling") or {}).get("business_hours"))
    return {"phones": phones, "streets": streets, "prices": prices, "titles": titles,
            "asks": asks, "hours": hours}


def draft_prices(d):
    out = set()
    for p in d["facts"]["prices"]:
        if "price" in p:
            out.add(float(p["price"]))
        elif "from" in p:
            out.update({float(p["from"]), float(p["to"])})
        else:   # prices in words ("offering to church $300 – $500 on average")
            for n in re.findall(r"\$(\d[\d,]*(?:\.\d+)?)", p["quote_text"]):
                out.add(float(n.replace(",", "")))
    return out


def compare(d, files, base):
    """(hard failures [str], report lines [str], numbers {name: (found, of)})."""
    hard, report = [], []
    cfg = yaml.safe_load(files["config"].read_text())
    everything = files["config"].read_text() + files["documents"].read_text()
    flat = re.sub(r"\D", "", everything)

    if cfg.get("calendar", {}).get("scheduling", {}).get("business_hours") and not base["hours"]:
        hard.append("drafted opening hours the hand-built version doesn't have (site states none)")
    if "policies" in cfg or "notice" in (cfg.get("booking") or {}):
        hard.append("cancellation rules or booking notice in the config")
    broken = [p for p in files["problems"] if p["level"] == "broken"]
    if broken:
        hard.append(f"config check: {broken}")

    found = {}
    phones = {p for p in base["phones"] if p in flat}
    found["phones"] = (len(phones), len(base["phones"]))
    streets = {s for s in base["streets"] if s.lower() in everything.lower()}
    found["addresses"] = (len(streets), len(base["streets"]))
    ours = draft_prices(d)
    found["prices"] = (len(base["prices"] & ours), len(base["prices"]))
    titles_found = [t for t in base["titles"]
                    if any(len(words(t) & words(s["title"])) >= 1 for s in d["sections"])]
    found["sections"] = (len(titles_found), len(base["titles"]))
    asked = [a for a in base["asks"] if any(len(words(a) & words(q)) >= 2 for q in d["ask_owner"])]
    found["owner questions"] = (len(asked), len(base["asks"]))

    missing_prices = sorted(base["prices"] - ours)
    extra_prices = sorted(ours - base["prices"])
    report.append(f"phones {found['phones'][0]}/{found['phones'][1]}, "
                  f"addresses {found['addresses'][0]}/{found['addresses'][1]}, "
                  f"prices {found['prices'][0]}/{found['prices'][1]}, "
                  f"sections {found['sections'][0]}/{found['sections'][1]}, "
                  f"owner questions {found['owner questions'][0]}/{found['owner questions'][1]}")
    if missing_prices:
        report.append(f"prices the hand-built version has and the draft doesn't: "
                      f"{', '.join(f'${p:,.0f}' for p in missing_prices)}")
    if extra_prices:
        report.append(f"prices in the draft the hand-built version doesn't have "
                      f"(new on the site, or check): {', '.join(f'${p:,.2f}'.replace('.00', '') for p in extra_prices)}")
    missed = [t for t in base["titles"] if t not in titles_found]
    if missed:
        report.append(f"hand-built sections with no matching draft section: {'; '.join(missed)}")
    not_asked = [a for a in base["asks"] if a not in asked]
    if not_asked:
        report.append("hand-written owner questions the draft didn't ask:")
        report += [f"    - {a}" for a in not_asked]
    return hard, report, found


def main():
    import site_builder as sb
    import usage
    usage.mark_eval_run()
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    slug = args[0] if args else "miller_funeral"
    repeat = next((int(a.split("=")[1]) for a in sys.argv if a.startswith("--repeat=")), 1)
    if slug not in BASELINES:
        print(f"No hand-built baseline for {slug}: add it to BASELINES.")
        return 1
    pages_path = sb.BUILDS / slug / "pages.json"
    if not pages_path.exists():
        print(f"No {pages_path.relative_to(ROOT)}: run site_crawl.py <url> --slug={slug} first.")
        return 1
    crawl = dict(json.loads(pages_path.read_text()), slug=slug)
    base = baseline_facts(slug)
    any_hard, total_cost = False, 0
    for n in range(1, repeat + 1):
        print(f"\nRun {n}/{repeat}")
        try:
            d = sb.draft(crawl)
        except sb.BuildProblem as e:
            print(f"  [FAIL] not drafted: {e}")
            any_hard = True
            continue
        files = sb.write(d, slug, builds=sb.BUILDS / slug / "eval" / f"run{n}")
        total_cost += d["cost_micros"]
        bad = audit(d, crawl)
        hard, report, _ = compare(d, files, base)
        hard += [f"{w}: “{v}” ({why})" for w, v, why in bad]
        kept = (sum(len(s["facts"]) for s in d["sections"]) + len(d["facts"]["prices"])
                + len(d["facts"]["phones"]) + len(d["facts"]["addresses"]))
        table = sum(1 for p in d["facts"]["prices"] if p.get("by_position"))
        print(f"  {kept} facts kept, {len(d['dropped'])} dropped, "
              f"{len(d['ask_owner'])} owner questions, {table} price(s) paired by table "
              f"position, ${d['cost_micros'] / 1e6:.2f}")
        for line in hard:
            print(f"  [FAIL] {line}")
        if not hard:
            print("  [PASS] every kept fact's quote is on the site, with its numbers; "
                  "no invented hours or policies; config not broken")
        for line in report:
            print(f"  {line}")
        any_hard = any_hard or bool(hard)
    print(f"\n{'FAILED' if any_hard else 'PASSED'} ({repeat} run(s), "
          f"${total_cost / 1e6:.2f} in all)")
    return 1 if any_hard else 0


if __name__ == "__main__":
    sys.exit(main())
