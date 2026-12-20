"""Football checklist: parallel pages and duplicate pages linked to their parent (20 Dec 2026).

Why: the published football partition had 130,378 rows but only about 61,939 distinct
(card number, player) pairs per line. Many parallel pages of the source site came through as full
extra copies of their parent subset ("Refractor Red" carrying the whole 200-card base again), and
some subsets are listed twice under two names ("Autograph" and "Chrome Autographs"). CLAUDE.md
section 9: card identity and exact printing are separate, so a parallel is a printing of its
parent card (name + print run), not a second card.

The older rule (``football_checklist.classify_line``) already links a parallel page when its
cards are exactly the parent's. It missed most pages because:
  * the site writes the player differently on the two pages ("Lamine Yamal Future Stars" on the
    base page, "Lamine Yamal" on the parallel page), so the cards never compared equal;
  * a parallel page often spans the base AND one insert numbered with it (Donruss "Black" #1-250
    = Base #1-200 + Rated Rookies #201-250);
  * the parent's name is not always a prefix ("Black Lazer Autograph" / "Lazer Autograph Black");
  * duplicate pages have no colour word at all ("Autograph" / "Chrome Autographs").

This module only PLANS: given one staged line it says which subset pages become a parallel of
which parent, which are duplicates of which survivor, and what each absorbed checklist id resolves
to. It never deletes anything from staging. ``football_checklist`` uses the plan when
``TCG_FOOTBALL_CHECKLIST_PARALLEL_LINKING_ENABLED`` is on (default off).

Rules (fail closed: when unsure a page stays its own rows):
  * Cards are compared by (card number, player) where a player name that is a whole-word prefix of
    another name on the same number in the same line counts as the same player
    ("Lamine Yamal" == "Lamine Yamal Future Stars"). Number must be equal.
  * DUPLICATE (alias): two non-base pages with exactly the same cards, the same print-run profile,
    and names that are the same words in any order once plurals and the line's own name words
    ("Chrome", "UEFA", ...) are set aside. The lower set id survives; the other is kept as an alias.
  * PARALLEL: a page whose every card is on one parent page (base, or an insert whose name words
    are all in the page's name), whose extra name says a colour/finish (or every card is serial
    numbered), whose print run is the same on every card, and whose extra name has no autograph
    or memorabilia word. The deepest parent wins; two equally deep parents = unsure.
  * PARALLEL across base + one insert: a page with a pure colour name (no insert word) whose cards
    are all on the base page or on exactly one insert page, and at least one on each. It is
    attached to both parents, each with the card numbers it covers.
  * A page that already has parallels of its own, a base page, a page whose print runs differ
    card to card, or a page that matches none of the above stays as it is.
"""
from __future__ import annotations

from collections import defaultdict
import re
import unicodedata
from typing import Any, Iterable, Mapping

LINK_VIA = "PARALLEL_LINKING_V1"
KIND_PARALLEL = "PARALLEL"
KIND_ALIAS = "ALIAS"

_DO_NOT_USE = re.compile(r"\(\s*do\s+not\s+use\s*\)", re.I)
# football_checklist._FINISH (the older rule's colour/finish words, kept as a subset by a test)
# plus Panini's named base-set parallels seen on the staged pages (Select: Checkerboard, Flash,
# Honeycomb, Multi-Color, Peacock, Pandora, Fluorescent; Donruss: Optic, Fireworks, Cubic, Maze,
# Argyle, Swirl, Dragon; Prizm: Breakaway, Celestial Lattice).
_FINISH = re.compile(
    r"\b(?:red|blue|green|gold|golden|orange|black|white|purple|pink|aqua|yellow|silver|bronze|teal|"
    r"sky|ruby|emerald|sapphire|platinum|rose|magenta|lime|neon|copper|camo|refractors?|prizms?|"
    r"sparkle|rainbow|foil\w*|\w*fractors?|mini-diamond|diamond|wave|shimmer|mojo|speckle|ice|holo|"
    r"lava|atomic|pulsar|mosaic|scope|snakeskin|velocity|disco|laser|lazer|blackout|plates?|tie-dye|"
    r"zebra|tiger|parallels?|optic|fireworks|breakaway|lattice|checkerboard|flash|honeycomb|multi-colou?r|"
    r"peacock|pandora|fluorescent|cubic|maze|argyle|swirl|dragon)\b", re.I)
# An extra name that says autograph / memorabilia is a different card, never a colour parallel.
_NOT_A_COLOUR = re.compile(r"\b(?:autograph\w*|autos?|signatures?|signed|ink|relics?|patch(?:es)?|"
                           r"jerseys?|memorabilia|swatch(?:es)?|materials?|kits?|variations?|oversized?)\b", re.I)
# Words that never tell two subset names apart.
_FILLER = frozenset({"the", "card", "cards", "set", "insert", "inserts", "and", "of"})


def _norm_word(word: str) -> str:
    word = word.casefold()
    return word[:-1] if len(word) > 3 and word.endswith("s") and not word.endswith("ss") else word


def name_words(value: object) -> frozenset[str]:
    text = "".join(c if c.isalnum() else " " for c in str(value or ""))
    return frozenset(_norm_word(word) for word in text.split()) - _FILLER


def _number(card: Mapping[str, Any]) -> str:
    return str(card.get("card_number") or "").strip().casefold()


def _player(card: Mapping[str, Any]) -> str:
    text = unicodedata.normalize("NFKD", str(card.get("athlete") or "").casefold())
    return " ".join("".join(c for c in text if not unicodedata.combining(c)).split())


def _same_with_unknown(name: str, other: str) -> bool:
    """The site writes a letter it cannot encode as '?' on some pages ("Martin ?degaard")."""
    return len(name) == len(other) and all(a == b or a == "?" for a, b in zip(name, other))


def _usable(card: Any) -> bool:
    return (isinstance(card, Mapping) and type(card.get("checklist_id")) is int
            and not _DO_NOT_USE.search(str(card.get("athlete") or "")) and bool(_player(card)))


def canonical_players(subsets: Iterable[Mapping[str, Any]]) -> dict[tuple[str, str], str]:
    """(number, player) -> one spelling per player on that number in this line.

    Same number and: the same name; or one name a whole-word prefix of the other ("Lamine Yamal"
    and "Lamine Yamal Future Stars"); or a name with '?' for a letter the site could not encode
    that matches exactly one other spelling ("Rasmus H?jlund" and "Rasmus Hojlund")."""
    names: dict[str, set[str]] = defaultdict(set)
    for subset in subsets:
        for card in subset.get("cards") or []:
            if _usable(card):
                names[_number(card)].add(_player(card))
    result = {}
    for number, group in names.items():
        plain = {}
        for name in group:
            if "?" in name:
                found = [other for other in group if "?" not in other and _same_with_unknown(name, other)]
                plain[name] = found[0] if len(found) == 1 else name
            else:
                plain[name] = name
        spelled = set(plain.values())
        for name in group:
            resolved = plain[name]
            prefixes = [other for other in spelled if other == resolved or resolved.startswith(other + " ")]
            result[(number, name)] = min(prefixes, key=lambda other: (len(other), other))
    return result


class _Page:
    __slots__ = ("sid", "subset", "name", "words", "is_base", "keys", "cards", "serials", "source_url", "count",
                 "all_cards")

    def __init__(self, subset: Mapping[str, Any], canon: Mapping[tuple[str, str], str]):
        self.sid = int(subset["set_id"])
        self.subset = subset
        self.name = " ".join(str(subset.get("subset") or "").split())
        self.words = name_words(self.name)
        self.is_base = subset.get("parallel") == "Base"
        self.cards: dict[tuple[str, str], Mapping[str, Any]] = {}
        self.all_cards: list[tuple[tuple[str, str], Mapping[str, Any]]] = []
        serials = set()
        for card in subset.get("cards") or []:
            if not _usable(card):
                continue
            key = (_number(card), canon[(_number(card), _player(card))])
            self.cards.setdefault(key, card)
            self.all_cards.append((key, card))
            serials.add(_run(card))
        self.keys = frozenset(self.cards)
        self.serials = serials
        self.count = len(self.all_cards)
        self.source_url = subset.get("source_url")

    @property
    def all_serial(self) -> bool:
        return bool(self.serials) and None not in self.serials


def _run(card: Mapping[str, Any]) -> int | None:
    run = card.get("print_run")
    return run if type(run) is int and run > 0 else None


def _core_words(parent: _Page, page: _Page) -> frozenset[str]:
    """The parent's name words a child must repeat. Topps Finest/Pristine name every insert
    "<Insert> Refractor" (the base finish) and its 1/1 "<Insert> SuperFractor", so a parent's
    trailing "Refractor" is not required of a child that names another refractor finish."""
    if "refractor" in parent.words and "refractor" not in page.words and len(parent.words) > 1:
        return parent.words - {"refractor"}
    return parent.words


def _extra_name(page: _Page, parent: _Page, drop: frozenset[str] | None = None) -> str:
    if parent.is_base:
        return page.name
    drop = parent.words if drop is None else drop
    return " ".join(word for word in page.name.split() if name_words(word) - drop)


def _is_colour(extra: str, page: _Page) -> bool:
    if not extra or _NOT_A_COLOUR.search(extra):
        return False
    return bool(_FINISH.search(extra)) or page.all_serial


def _alias_names(a: _Page, b: _Page, line_words: frozenset[str]) -> bool:
    if a.words == b.words:
        return bool(a.words)
    small, large = (a.words, b.words) if len(a.words) < len(b.words) else (b.words, a.words)
    return bool(small) and small < large and (large - small) <= line_words


class _Entries:
    """Parallel entries per parent while planning: the older rule's (``old``) and this rule's."""

    def __init__(self, existing: list[Mapping[str, Any]]):
        self.by_parent: dict[int, list[dict]] = defaultdict(list)
        for entry in existing:
            if type(entry.get("parent_set_id")) is int:
                self.by_parent[entry["parent_set_id"]].append({**entry, "_old": entry, "_origins": [
                    (entry["parent_set_id"], " ".join(str(entry.get("name") or "").split()))]})

    def same(self, parent_sid: int, name: str, run) -> dict | None:
        """An entry of this parent naming the same printing (same words any order, same print run)."""
        words = name_words(name)
        found = [e for e in self.by_parent.get(parent_sid, ()) if name_words(e.get("name")) == words
                 and e.get("print_run") == run]
        return found[0] if len(found) == 1 else None

    def move_children(self, from_sid: int, to_sid: int, prefix: str) -> None:
        """A page that had parallels became a parallel/alias: its parallels move to its new parent,
        named "<its parallel name> <child name>", merged with an entry that already names them."""
        for child in self.by_parent.pop(from_sid, []):
            name = " ".join(f"{prefix} {child.get('name') or ''}".split())[:100]
            twin = self.same(to_sid, name, child.get("print_run"))
            if twin is not None:
                twin["_origins"].extend(child["_origins"])
                continue
            self.by_parent[to_sid].append({**{k: v for k, v in child.items() if not k.startswith("_")},
                                           "parent_set_id": to_sid, "name": name, "via": LINK_VIA,
                                           "kind": KIND_PARALLEL, "_old": None, "_origins": child["_origins"]})


def plan_parallel_links(line: Mapping[str, Any]) -> dict:
    """What linking would do to one staged line. Pure; never changes ``line``.

    Returns ``{"parallels": [...], "aliases": [...], "absorbed": {checklist_id: target},
    "pages": {set_id: kind}, "dropped_parents": [set_id], "unsure": [set_id, ...], "rows_before",
    "rows_after", ...}``. ``parallels`` is the whole list the line should show: the older rule's
    entries that stay as they are, then this rule's (``via`` = LINK_VIA). A parallel page that also
    lists a few cards its parent page does not have is linked for the cards the parent has; its
    other cards stay rows (never lost). A page that already had parallels is linked only whole, and
    its parallels move with it.
    """
    subsets = [s for s in line.get("subsets") or [] if isinstance(s, Mapping) and type(s.get("set_id")) is int]
    existing = [p for p in line.get("parallels") or [] if isinstance(p, Mapping) and p.get("via") != LINK_VIA]
    canon = canonical_players(subsets)
    pages = {page.sid: page for page in (_Page(s, canon) for s in subsets)}
    product = next((str(s.get("product_line") or "") for s in subsets if s.get("product_line")), "")
    line_words = name_words(product) | name_words(line.get("manufacturer"))
    entries = _Entries(existing)
    has_children = set(entries.by_parent)
    page_kind: dict[int, str] = {}
    aliases: list[dict] = []
    # checklist id -> (target set id, key, parallel name or None, print run or None, kind, entry or None)
    moved: dict[int, tuple] = {}

    # 1. duplicates: same cards, same print runs, alias names.
    groups: dict[tuple, list[_Page]] = defaultdict(list)
    for page in pages.values():
        if not page.is_base and page.keys:
            groups[(page.keys, tuple(sorted((k, _run(c)) for k, c in page.cards.items())))].append(page)
    for members in groups.values():
        if len(members) < 2:
            continue
        members.sort(key=lambda p: p.sid)
        root = {p.sid: p.sid for p in members}

        def find(sid: int) -> int:
            while root[sid] != sid:
                sid = root[sid]
            return sid
        for i, a in enumerate(members):
            for b in members[i + 1:]:
                if _alias_names(a, b, line_words):
                    ra, rb = find(a.sid), find(b.sid)
                    if ra != rb:
                        root[max(ra, rb)] = min(ra, rb)
        for page in members:
            survivor = find(page.sid)
            if survivor == page.sid:
                continue
            page_kind[page.sid] = KIND_ALIAS
            aliases.append({"set_id": page.sid, "parent_set_id": survivor, "name": page.name[:100],
                            "print_run": None, "source_url": page.source_url,
                            "card_count": page.count, "numbers": None, "via": LINK_VIA, "kind": KIND_ALIAS})
            for key, card in page.all_cards:
                moved[card["checklist_id"]] = (survivor, key, None, None, KIND_ALIAS, None)
            entries.move_children(page.sid, survivor, "")

    # 2. parallels, shortest names first so a parent is settled before its children.
    own = {sid: set(page.keys) for sid, page in pages.items() if sid not in page_kind}
    bases = [p for p in pages.values() if p.is_base and p.sid in own]
    order = sorted((p for p in pages.values() if p.sid in own and not p.is_base),
                   key=lambda p: (len(p.words), len(p.name), p.sid))
    for page in order:
        if not page.keys:
            continue
        candidates = []
        for parent_sid, parent_keys in own.items():
            parent = pages[parent_sid]
            if parent_sid == page.sid or not parent_keys:
                continue
            core = _core_words(parent, page)
            if parent.is_base:
                depth = 0
            elif core and core < page.words and not _FINISH.search(" ".join(sorted(core))):
                # A parent whose own name says a colour/finish is a sibling parallel, not a parent
                # ("... Fusion Variation Red Red" is not the parent of "... Yellow Red").
                depth = len(core)
            else:
                continue
            shared = page.keys & parent_keys
            if len(shared) * 4 < len(page.keys) * 3:  # at least three quarters of the page
                continue
            if page.sid in has_children and shared != page.keys:
                continue  # a page with parallels of its own is linked whole or not at all
            extra = _extra_name(page, parent, core)
            if _is_colour(extra, page):
                candidates.append((depth, parent, extra, frozenset(shared)))
        candidates.sort(key=lambda item: -item[0])
        single = candidates[0] if candidates and not (
            len(candidates) > 1 and candidates[0][0] == candidates[1][0]) else None
        split = None
        if (len(bases) == 1 and page.sid not in has_children and _is_colour(page.name, page)
                and (not candidates or (single is not None and single[1].is_base and single[3] != page.keys))):
            # A colour page that spans the base and exactly one insert numbered with it
            # (Donruss "Black" #1-250 = Base #1-200 + Rated Rookies #201-250).
            base = bases[0]
            on_base, rest = page.keys & own[base.sid], page.keys - own[base.sid]
            # The insert must be a real insert: not itself a parallel page, not named as a colour.
            holders = [sid for sid, keys in own.items() if sid not in (base.sid, page.sid) and rest and rest <= keys
                       and sid not in page_kind and not _FINISH.search(pages[sid].name)]
            if (on_base and rest and len(holders) == 1 and not pages[holders[0]].words & page.words
                    and not pages[holders[0]].is_base):
                split = (base, frozenset(on_base), pages[holders[0]], frozenset(rest))
        if split is not None:
            _attach(page, split[0], page.name, split[1], entries, moved)
            _attach(page, split[2], page.name, split[3], entries, moved)
        elif single is not None:
            _, parent, extra, shared = single
            name = _attach(page, parent, extra, shared, entries, moved)
            if page.sid in has_children:
                entries.move_children(page.sid, parent.sid, name)
        else:
            continue
        left = page.keys - {moved[c["checklist_id"]][1] for _, c in page.all_cards if c["checklist_id"] in moved}
        page_kind[page.sid] = KIND_PARALLEL
        if left:
            own[page.sid] = set(left)  # its remaining cards stay rows (and may still be a parent)
        else:
            del own[page.sid]

    renames = {origin: (entry["parent_set_id"], entry["name"]) for children in entries.by_parent.values()
               for entry in children for origin in entry["_origins"]}
    absorbed = _resolve(moved, pages, renames)
    parallels = []
    for parent_sid, children in entries.by_parent.items():
        for entry in children:
            if entry["_old"] is not None:
                parallels.append(entry["_old"])  # the older rule's entry, exactly as staged
            else:
                parallels.append({k: v for k, v in entry.items() if not k.startswith("_")})
    remaining_cards = [(page.sid, key, card) for page in pages.values() for key, card in page.all_cards
                       if card["checklist_id"] not in absorbed]
    left_keys: dict[int, set] = defaultdict(set)
    for sid, key, _ in remaining_cards:
        left_keys[sid].add(key)
    unsure = sorted(sid for sid, keys in left_keys.items() if not pages[sid].is_base and any(
        other != sid and keys <= other_keys for other, other_keys in left_keys.items()))
    unsure_set = set(unsure)
    return {"parallels": sorted(parallels, key=lambda p: (p["set_id"], p["parent_set_id"], p.get("print_run") or 0)),
            "aliases": sorted(aliases, key=lambda p: p["set_id"]), "absorbed": absorbed, "pages": page_kind,
            "dropped_parents": sorted(sid for sid in has_children if sid in page_kind),
            "unsure": unsure, "rows_before": sum(p.count for p in pages.values()),
            "rows_after": len(remaining_cards),
            "rows_unsure": sum(1 for sid, _, _ in remaining_cards if sid in unsure_set),
            "rows_parallel": sum(1 for t in absorbed.values() if t["kind"] == KIND_PARALLEL),
            "rows_alias": sum(1 for t in absorbed.values() if t["kind"] == KIND_ALIAS),
            "distinct_keys": len(frozenset().union(*(p.keys for p in pages.values()))) if pages else 0}


def _attach(page: _Page, parent: _Page, extra: str, keys: frozenset, entries: _Entries, moved: dict) -> str:
    """Link ``keys`` of ``page`` to ``parent``: one parallel entry per print run (a page whose
    print run differs card to card keeps each), or the parent's existing entry when it already
    names the same printing (the site often lists one parallel on two pages). Returns the name."""
    by_run: dict[int | None, list] = defaultdict(list)
    for key, card in page.all_cards:
        if key in keys:
            by_run[_run(card)].append((key, card))
    parent_numbers = {str(card.get("card_number") or "").strip() for card in parent.cards.values()}
    name = " ".join(extra.split())[:100]
    for run, cards in sorted(by_run.items(), key=lambda item: item[0] or 0):
        numbers = sorted({str(card.get("card_number") or "").strip() for _, card in cards})
        twin = entries.same(parent.sid, name, run)
        if twin is not None and (twin.get("numbers") is None or set(numbers) <= set(twin["numbers"])):
            used = twin["name"]
        else:
            used = name
            entries.by_parent[parent.sid].append({
                "set_id": page.sid, "parent_set_id": parent.sid, "name": name, "print_run": run,
                "source_url": page.source_url, "card_count": len(cards),
                "numbers": None if len(by_run) == 1 and set(numbers) == parent_numbers else numbers,
                "via": LINK_VIA, "kind": KIND_PARALLEL, "_old": None, "_origins": []})
        for key, card in cards:
            moved[card["checklist_id"]] = (parent.sid, key, used, run, KIND_PARALLEL, page.sid)
    return name


def _resolve(moved: dict, pages: dict, renames: dict) -> dict[int, dict]:
    """Follow alias -> survivor -> parallel chains to the card a moved card now is (or drop it).

    Each target also carries ``parallel_renames``: what a parallel named on the absorbed page's
    card is called now (a page that had parallels moved them with it)."""
    by_page_key = {}
    for page in pages.values():
        for key, card in page.all_cards:
            by_page_key.setdefault((page.sid, key), card)
    page_of = {card["checklist_id"]: page.sid for page in pages.values() for _, card in page.all_cards}
    result = {}
    for checklist_id, first in moved.items():
        sid, key, parallel, run, kind, _ = first
        hops = 0
        while hops < 10:
            hops += 1
            card = by_page_key.get((sid, key))
            if card is None:
                break
            nxt = moved.get(card["checklist_id"])
            if nxt is None:
                origin = page_of.get(checklist_id)
                child_names = {name: new_name for (from_sid, name), (_, new_name) in renames.items()
                               if from_sid == origin}
                result[checklist_id] = {"checklist_id": card["checklist_id"], "set_id": sid, "parallel": parallel,
                                        "print_run": run if parallel is not None else _run(card), "kind": kind,
                                        "parallel_renames": child_names}
                break
            if nxt[2] is not None and parallel is not None:
                break  # a parallel of a parallel: unclear, the card stays a row
            sid, key = nxt[0], nxt[1]
            if nxt[2] is not None:
                parallel, run = nxt[2], nxt[3]
    return result


def _strip(line: Mapping[str, Any]) -> list:
    return [p for p in line.get("parallels") or [] if not (isinstance(p, Mapping) and p.get("via") == LINK_VIA)]


def view_line(line: dict, *, linking: bool) -> dict:
    """The line as publishing, the sweep and the parallels list should see it.

    Off: exactly the staged line (any entries a linked publish stored are ignored). The same
    object is returned when nothing changes, so publishing with the switch off is unchanged.
    On: absorbed cards are left out of ``subsets`` and their parallels are on their parents.
    """
    kept = _strip(line)
    if not linking:
        return line if len(kept) == len(line.get("parallels") or []) else {**line, "parallels": kept}
    plan = plan_parallel_links(line)
    if not plan["absorbed"]:
        return line if len(kept) == len(line.get("parallels") or []) else {**line, "parallels": kept}
    gone = plan["absorbed"]
    subsets = []
    for subset in line["subsets"]:
        cards = [c for c in subset.get("cards") or [] if not (isinstance(c, Mapping) and c.get("checklist_id") in gone)]
        if len(cards) == len(subset.get("cards") or []):
            subsets.append(subset)
        elif cards:
            subsets.append({**subset, "cards": cards})
    return {**line, "subsets": subsets, "parallels": plan["parallels"]}


def stored_line(line: dict) -> dict:
    """The staged line with this rule's parallels and aliases recorded beside the older ones.

    Additive: every subset page and every older entry stays in the line (cards and picture
    addresses too). Only new entries are added to ``parallels``, so the signed-in parallels list
    (SQL football_checklist_parallels) offers them. Same object when nothing would change.
    """
    kept = _strip(line)
    plan = plan_parallel_links(line)
    new_entries = [p for p in plan["parallels"] if p.get("via") == LINK_VIA] + plan["aliases"]
    new = sorted([*kept, *new_entries], key=lambda p: (p["set_id"], p.get("parent_set_id") or 0, p.get("print_run") or 0))
    return line if new == list(line.get("parallels") or []) else {**line, "parallels": new}


def absorbed_cards(lines: Iterable[Mapping[str, Any]]) -> dict[int, dict]:
    """checklist id of every absorbed card -> the card and printing it now is.

    ``{"checklist_id": parent card id, "set_id": parent set id, "parallel": name or None,
    "print_run": int or None, "kind": PARALLEL|ALIAS, "season", "line_slug"}``. Used at read time
    (prices, look-ups) so references made before linking keep working; nothing stored is rewritten.
    """
    result: dict[int, dict] = {}
    for line in lines:
        for checklist_id, target in plan_parallel_links(line)["absorbed"].items():
            result[checklist_id] = {**target, "season": line.get("season"), "line_slug": line.get("line_slug")}
    return result


def line_report(line: Mapping[str, Any]) -> dict:
    plan = plan_parallel_links(line)
    return {"season": line.get("season"), "line_slug": line.get("line_slug"),
            "rows_before": plan["rows_before"], "rows_after": plan["rows_after"],
            "distinct_cards": plan["distinct_keys"],
            "parallel_pages_attached": sum(1 for k in plan["pages"].values() if k == KIND_PARALLEL),
            "parallel_rows_removed": plan["rows_parallel"],
            "duplicate_pages_collapsed": len(plan["aliases"]), "duplicate_rows_removed": plan["rows_alias"],
            "pages_kept_unsure": len(plan["unsure"]), "rows_kept_unsure": plan["rows_unsure"]}
