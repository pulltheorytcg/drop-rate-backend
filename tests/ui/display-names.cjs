/* Video review 4 Dec 2026, item E: internal codes never reach sellers in names
   or subtitles. Runs the real display-names.js; no browser needed. */
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const context = {window: {}};
vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../../backend/app/static/display-names.js'), 'utf8'), context);
const d = context.window.DropRateDisplay;
let checks = 0;
const eq = (actual, expected) => { assert.equal(actual, expected); checks++; };
// Names seen in the 4 Dec recording.
eq(d.name({name: '(Duplicate) Vegeta, Rival Seeker', card_number: 'BT31-077'}), 'Vegeta, Rival Seeker');
eq(d.name({name: 'Monkey.D.Luffy (109)', card_number: 'OP07-109'}), 'Monkey.D.Luffy');
eq(d.name({name: 'Jewelry Bonney (108)', card_number: 'OP13-108'}), 'Jewelry Bonney');
eq(d.name({name: 'Gol.D.Roger (064)', card_number: 'OP13-064'}), 'Gol.D.Roger');
eq(d.name({name: 'Sabo - OP04-083 (Reprint)', card_number: 'OP04-083'}), 'Sabo (Reprint)');
eq(d.name({name: 'Sabo (Parallel)', card_number: 'OP07-118'}), 'Sabo (Parallel)');
eq(d.name({name: 'Pikachu (25)', card_number: '58/102'}), 'Pikachu (25)', 'a different number is real text');
eq(d.name({name: 'Capone"Gang"Bege (101)', card_number: 'OP11-101'}), 'Capone"Gang"Bege');
// Provider ids are never shown as a variant.
eq(d.variant({variant: '428031:BT31-077.png'}), '');
eq(d.variant({variant: 'kayou-t4-w8:nrz08-se-001-naruto-uzumaki'}), '');
eq(d.variant({variant: 'PRB02-008_p1'}), '');
eq(d.variant({variant: 'Anything', source_kind: 'REFERENCE'}), '');
eq(d.variant({variant: 'Foil'}), 'Foil');
eq(d.variant({variant: 'Reverse Holofoil'}), 'Reverse Holofoil');
// Rarity and language.
eq(d.rarity('mythic'), 'Mythic');
eq(d.rarity('SR'), 'SR');
eq(d.rarity('Rare[R]'), 'Rare[R]');
eq(d.language('Unknown'), '');
eq(d.language('Japanese'), 'Japanese');
// The scanner and the catalogue browser use it.
const scanner = fs.readFileSync(path.join(__dirname, '../../backend/app/static/scanner-flow.js'), 'utf8');
const browser = fs.readFileSync(path.join(__dirname, '../../backend/app/static/catalogue-browser.js'), 'utf8');
const owner = fs.readFileSync(path.join(__dirname, '../../backend/app/static/owner.html'), 'utf8');
assert.match(scanner, /shownName\(snapshot\(selected\(item\)\)\)/);
assert.match(browser, /printingMarker\(row\)\|\|shownVariant\(row\)/);
assert.ok(owner.indexOf('display-names.js') < owner.indexOf('scanner-flow.js'));
console.log(`Display names (video review 4 Dec, item E): ${checks} name, variant, rarity and language cases passed.`);
