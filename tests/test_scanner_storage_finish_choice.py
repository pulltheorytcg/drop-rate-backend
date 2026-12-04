"""Plan 23 WP-S: the scanner page asks for a finish; it never picks one."""
import json
from pathlib import Path
import subprocess

SCANNER = Path(__file__).resolve().parents[1] / "backend" / "app" / "static" / "scanner-flow.js"
KEYS = {finish: "x:" + letter * 64 for finish, letter in (("etched", "a"), ("foil", "b"), ("nonfoil", "c"))}
PRINTING = {"id": "cand-1", "source_kind": "PROVIDER", "catalogue_id": None, "candidate_snapshot": {
    "source": "STORAGE_CATALOGUE", "name": "Lightning Bolt", "variant": None, "reference_key": None,
    "needs_choice": ["finish"], "choices": {"finish": [
        {"value": finish, "reference_key": key, "catalogue_id": None} for finish, key in KEYS.items()]}}}
SINGLE = {"id": "cand-2", "source_kind": "PROVIDER", "catalogue_id": None, "candidate_snapshot": {
    "source": "STORAGE_CATALOGUE", "variant": "nonfoil", "reference_key": "x:" + "d" * 64,
    "needs_choice": [], "choices": {}}}

SCRIPT = r"""
const fs=require('fs');const src=fs.readFileSync(process.argv[1],'utf8');
const start=src.indexOf('const storageCandidate ='),end=src.indexOf('const unlistedReady =');
if(start<0||end<start) throw new Error('storage helpers not found');
const api=new Function(src.slice(start,end)+';return {storageCandidate,storageFinishes,storageOption,storageNeedsFinish};')();
const edits=JSON.parse(process.argv[2]);
console.log(JSON.stringify(edits.map(edit=>({candidate:api.storageCandidate(edit.selected),
  finishes:api.storageFinishes(edit.selected).map(o=>o.value),option:api.storageOption(edit),
  needs:api.storageNeedsFinish(edit)}))));
"""


def run(edits):
    out = subprocess.run(["node", "-e", SCRIPT, str(SCANNER), json.dumps(edits)],
                         check=True, capture_output=True, text=True).stdout
    return json.loads(out)


def test_no_finish_is_preselected_and_only_the_printings_own_finishes_can_be_chosen():
    nothing, chosen, foreign, single, catalogue, search, linked = run([
        {"selected": PRINTING},
        {"selected": PRINTING, "storageFinishKey": KEYS["foil"]},
        {"selected": PRINTING, "storageFinishKey": "x:" + "f" * 64},  # another printing's key
        {"selected": SINGLE},
        {"selected": {"id": "c", "catalogue_id": "id-1", "candidate_snapshot": {"name": "Pikachu"}}},
        {"selected": {**PRINTING, "browser_key": "x:" + "e" * 64}},     # a manual search result
        {"selected": {**PRINTING, "catalogue_id": "id-9"}},             # already confirmed
    ])
    assert nothing == {"candidate": True, "finishes": ["etched", "foil", "nonfoil"], "option": None, "needs": True}
    assert chosen["option"] == {"value": "foil", "reference_key": KEYS["foil"], "catalogue_id": None}
    assert chosen["needs"] is False
    assert foreign["option"] is None and foreign["needs"] is True
    assert single == {"candidate": True, "finishes": [], "needs": False,
                      "option": {"reference_key": "x:" + "d" * 64, "value": "nonfoil"}}
    assert catalogue == {"candidate": False, "finishes": [], "option": None, "needs": False}
    assert search["candidate"] is False and search["needs"] is False
    assert linked["needs"] is False


def test_confirm_links_exactly_the_chosen_finish_through_the_catalogue_route():
    source = SCANNER.read_text(encoding="utf-8")
    confirm = source[source.index("async confirmDetails()"):source.index("    remove(item) {")]
    # Every other unlinked suggestion is linked by linkCandidate (also used when a choice is saved at pick time).
    branch = confirm[confirm.index("storageCandidate(edit.selected)"):confirm.index("this.linkCandidate(")]
    assert 'throw new Error("Choose the finish of this card before adding it.")' in branch
    assert '"/api/v1/catalogue-browser/select"' in branch
    assert "JSON.stringify({key: option.reference_key, confirmed: true})" in branch
    assert "edit.searchSelected = true;" in branch
    # The storage branch runs before the provider shortcut, which would refuse it.
    assert confirm.index("storageCandidate(edit.selected)") < confirm.index("this.linkCandidate(")
    link = source[source.index("async linkCandidate("):source.index("renderPickState(item) {")]
    assert '"/materialize"' in link and '"/materialize"' not in confirm
    # A choice saved at pick time never links a storage printing before its finish is chosen.
    pick = source[source.index("    recordPick(item, candidate"):source.index("async savePick(")]
    assert "storageCandidate(candidate)" in pick
    save = source[source.index("updateDetailsSave() {"):source.index("async confirmDetails()")]
    assert "const needsFinish = storageNeedsFinish(edit);" in save
    assert "edit.selected && allowedSealed && !needsFinish" in save
    assert "A photo cannot show it, so it is never guessed." in save
    details = source[source.index('const finishOptions = storageCandidate(edit.selected)'):]
    assert '[["", "Choose finish"], ...finishOptions.map(' in details
    assert 'finish.value = storageOption(edit)?.reference_key || "";' in details
    assert "Card image: Scryfall (scryfall.com)" in source
