# Proaktív hírszerző (intel registry)

> Óránkénti gyűjtő + napi brief, közös SQLite registry-vel -- a reggeli összefoglaló nem a session emlékezetéből, hanem felhalmozott, strukturált tényekből épül.

---

## 🎯 Mit tud / miért érdekes

A legtöbb "napi hírösszefoglaló" automatizáció ugyanabba a falba ütközik: a reggeli brief csak azt látja, ami épp a kontextusában van, ezért vagy üres, vagy minden nap ugyanazt ismétli. Az intel registry ezt választja szét két szerepre:

- **Gyűjtő (intel-collector)**: óránként fut, csendben. Átfésüli az általad megadott témákat (versenytársak, árfolyamok, jogszabályi határidők -- bármi), és minden releváns találatot beír egy SQLite registry-be. Telegramot CSAK riasztás-szintű eseménynél küld (pl. sávon kívüli árfolyam).
- **Brief (intel-daily-brief)**: reggel 07:00-kor fut, és a registry utolsó 14 napjából épít priorizált összefoglalót: top 3 döntési jel, domainenkénti bontás, watchlist.

Amit ettől kapsz:

- **Deduplikáció**: ugyanaz a hír óránként újra felbukkanhat -- a determinista fact-id és a tartalom-hash miatt update lesz belőle, nem 24 duplikátum.
- **Tény-életciklus**: egy tény `new` → `evolving` → `stable` → `closed` státuszon megy át; a lezárt és a 14 napnál régebbi tételek kiesnek a briefből.
- **Watchlist**: ami még nem tény, csak irány ("figyelni érdemes, merre mozdul"), külön listán él, és a brief végén jelenik meg.
- **Döntésnapló**: az ajánlásokat feltevéssel, bizonyítékkal és falszifikálási feltétellel együtt rögzíti -- utólag visszamérhető, mi jött be.

## 🛠 Hogyan működik

### Komponensek

| Darab | Hely | Szerep |
|-------|------|--------|
| Séma + Python API + CLI | `scripts/intel_db.py` | 4 tábla, olvasó/író függvények, argparse CLI |
| Adatbázis | `store/intel.db` (override: `INTEL_DB` env) | első használatkor magától létrejön |
| Gyűjtő sablon | `seed-scheduled-tasks/intel-collector/` | óránkénti heartbeat, alapból kikapcsolva |
| Brief sablon | `seed-scheduled-tasks/intel-daily-brief/` | napi task 07:00, alapból kikapcsolva |

### Táblák

- `known_facts_registry`: id, title, domain, source, source_tier (1-3), status (new/evolving/stable/closed), priority_score (0..1), content, fact_hash (UNIQUE), created/updated/expires_at, + (2026-07-25) published_at, data_as_of, verified_at, confidence_level (high/medium/low/unverified), validity, maslen_area
- `watchlist`: követendő irányok, amelyek még nem tények
- `decision_log`: recommendation, reasoning, assumption, evidence, what_would_falsify, owner_reaction, outcome, + (2026-07-25) headline_fact, conclusion, confidence_level, later_verdict (correct/incorrect/unclear, utólag stampelve `set-verdict`-tel), rule_to_amend
- `active_focus`: aktuálisan kiemelt témák, deep/transient móddal és lejárattal
- `unverified_claims_registry` (2026-07-25): claim_type (marketing_price/rumor/analyst_expectation/single_source/unofficial/social_media) + title/domain/source/published_at/content/maslen_area -- a known_facts_registry mérce alatti állítások, sosem kerülnek be tényként a briefbe
- `price_benchmark_registry` (2026-07-25): commodity (HRC/CRC/HDG/PPGI/Brent/TTF/electricity/diesel/EURHUF/EURRON, ...), value, unit, currency, region, incoterm, delivery_basis (exworks/delivered), price_type (offer/index/transaction), data_as_of, source
- `competitor_intelligence_registry` (2026-07-25): country, site, product, thickness, coating, price, vat_included, freight, warranty, date, source, verified

A séma idempotens (`CREATE TABLE IF NOT EXISTS`), minden CLI-hívás és import biztosítja -- friss telepítésen nincs külön migrációs lépés, de explicit is futtatható: `python3 scripts/intel_db.py init`. A 2026-07-25-i bővítés a két meglévő táblát (`known_facts_registry`, `decision_log`) `ALTER TABLE ADD COLUMN`-nal bővíti (idempotens, `pragma table_info` ellenőrzéssel, adatvesztés nélkül), a három új táblát pedig a szokásos `CREATE TABLE IF NOT EXISTS` hozza létre.

### CLI

```bash
# Tény beírása (a collector fő útvonala)
python3 scripts/intel_db.py add-fact \
  --title "Versenytárs árcsökkentés" --domain market \
  --source "https://example.com/cikk" --tier 2 \
  --content "X termék ára 12%-kal csökkent Y piacon" --priority 0.7

# Watchlist / fókusz / döntés
python3 scripts/intel_db.py add-watch --title "Alapanyag-ár" --domain market --direction "emelkedő trend"
python3 scripts/intel_db.py add-focus --topic "Q3 beszerzés" --mode deep --days 30
python3 scripts/intel_db.py log-decision --recommendation "..." --reasoning "..."

# Minden, amit a brief olvas (JSON)
python3 scripts/intel_db.py dump --days 14   # vagy: --dump

# Health check (sorszámlálók)
python3 scripts/intel_db.py
```

Fact-id: ha nem adsz `--id`-t, a CLI determinista azonosítót generál (`<domain>-<YYYYMMDD>-<hash8>`), így ugyanaz a találat ugyanazon a napon update-be fut. Azonos tartalom MÁS id alatt (UNIQUE `fact_hash`) tiszta no-op: `DUPLICATE content already in registry`, exit 0 -- a collector-promptnak nem kell hibaágat kezelnie.

### Publikálás előtti minőségi kapu (2026-07-25, `scripts/intel_quality_gate.py`)

A napi brief-nek szánt "signal"-eket (strukturált JSON, ld. a szkript
docstringjét) egy determinisztikus (LLM nélküli) kapu ellenőrzi, MIELŐTT
tényként megjelenhetnének a briefben:

- **Kritikus szabályok** (bármelyik bukása ⚪ + "Nem kellően ellenőrzött --
  vezetői döntésre nem használható" -- a signal SOHA nem jelenhet meg
  tényként): van forrás; tény és következtetés külön mezőben; **van
  adat-időpont (`data_as_of`) minden jelnél, amely döntést befolyásoló SZÁMOT
  hordoz** (`is_decision_signal` VAGY ár/FX-jel VAGY nem üres a `figures[]`) --
  függetlenül attól, hogy a `data_category` osztályozó felismerte-e; **a
  `figures[]` MINDEN elemének saját `data_as_of` kell**, egy jel-szintű dátum
  nem moshat össze több, eltérő időpontú számot -- fordítva viszont: ha MINDEN
  `figures[]` elem hoz saját dátumot, az ELÉG, jel-szintű `data_as_of` nem kell
  (ld. lentebb, miért); ár/FX-jelnél legalább 2 FÜGGETLEN
  forrás (a `sources:[{{outlet,origin,is_syndication}}]` szerkezetből a
  különböző `origin`-eket számolja -- 3 URL egy Fastmarkets-szindikációból =
  1 forrás); érvényes ártípus; marketingár csak spec-cel; döntési jelnél a
  MASLEN-hatás `derived_from`-mal levezetve.

  A dátum-szabály 2026-07-27-ig csak akkor volt kritikus, ha a heurisztikus
  `_data_category` osztályozó "gyorsváltozónak" ismerte fel a jelet -- vagyis
  pont a fel nem ismert jeleknél kapcsolta ki magát. Így ment át egy 6,25%-os
  MNB alapkamat (nem ár-jel, egyik commodity-kategória sem). Ez a szám
  2026-06-24-ig ÉRVÉNYES volt, és a 07-20-i gyűjtéskor már négy hete nem az.
  (Előbb "soha nem létezett" értékként írtam le, tévesen; helyesbítve
  2026-07-27 este. A javított példa a szigorúbb: `data_as_of` nélkül egy
  júniusban igaz szám megkülönböztethetetlen egy ma igaztól, tehát nem a
  kitalálás ellen véd elsősorban ez a kapu, hanem az idő ellen.)
  Az alapértelmezés meg van fordítva: az osztályozó már csak a frissességi
  HATÁRIDŐT választja ki, azt nem dönti el, hogy kell-e egyáltalán dátum.

  **Miért elég a per-figure dátum, és miért NEM kérünk fölé jel-szintűt is.**
  Ha egy jel eltérő napokról hoz számokat, és mégis megköveteljük tőle az egy
  darab jel-szintű `data_as_of`-ot, azzal arra kényszerítjük a gyűjtőt, hogy
  VÁLASSZON egy dátumot a több közül. Az így keletkező összevont időpontot
  senki nem mérte meg -- ez ugyanaz a fabrikáció, mint a visszamenőleg tippelt
  dátum, csak előre felé mutat. Ezért: minden szám hozza a saját dátumát, és
  ha mind hozza, a jel-szintű dátum elhagyható. A frissességet ilyenkor a
  LEGRÉGEBBI figure dátumához mérjük (egy jel annyira friss, amennyire a benne
  lévő legrégebbi szám), de ezt a legrosszabb-eset dátumot csak ellenőrzésre
  használjuk, sehova nem írjuk vissza a jel dátumaként.
- **Jelzések** (nem blokkolnak, de látszanak): frissességi határ adattípusonként
  (FX/energia 24h, acél spot/index 5 munkanap, dízel 7 nap, versenytárs-ár 30
  nap -- lejáratkor külön "Elavult referencia -- trendösszehasonlításra"
  címke, NEM a kritikus bukás); jogi tény elsődleges forrás nélkül (EUR-Lex/EU
  Bizottság/EU Tanács) -> bizalmi szint sapkázva "medium"-ra; több szám közös,
  nem bontható forrással; eltérő időpontú árak összehasonlítása jelölés
  nélkül; FX nem-ECB/MNB forrásnál hiányzó módszertani megjegyzés; tiltott
  túlzó szóhasználat; duplikátum (a valódi `known_facts_registry.fact_hash`
  ellen ellenőrizve); hiányzó publikálási dátum; hiányzó ellentétes-bizonyíték
  jelölés.

**A `freshness_status` NÉGY állapotú, és ez nem egyszerűsíthető háromra.**
`ok` / `stale` / `undated` / `na`. A csábítás az, hogy az `undated` beolvadjon
a `stale`-be ("úgyis mindkettő rossz"), vagy az `na`-ba ("úgyis nem tudjuk
mérni"). Egyik sem igaz. Az "Elavult referencia -- trendösszehasonlításra"
felirat egy HASZNÁLHATÓSÁGI ENGEDÉLY: azt állítja, hogy a szám régi, de a kora
ismert, ezért trendhez még jó. Egy ismeretlen korú számról ugyanezt állítani
pontosan az a fabrikáció, ami miatt ez a kapu létezik. Az `na` viszont
átengedő -- oda ejteni a dátumtalan döntési számot visszahozná a fail-open
viselkedést. Tehát: `stale` = tudjuk hogy régi; `undated` = nem tudjuk mennyi
idős, és ez bukás, ha döntési számot hordoz; `na` = tényleg nincs mit mérni
(nincs szám, vagy nincs a kategóriához határidő). Aki ezt háromra vonja össze,
az egyik irányban hazudik, a másikban vakká teszi a kaput.

### Futásnapló: mit engedett át a kapu (2026-07-27, `store/intel-gate-log.jsonl`)

A `validate_batch()` futásonként EGY sort fűz a `store/intel-gate-log.jsonl`
fájlhoz (felülírás: `INTEL_GATE_LOG=<path>`, kikapcsolás: `INTEL_GATE_LOG=off`;
a `store/` gitignore-olt, tehát a napló nem kerül a repóba). Tartalma: a futás
időpontja, jelenként az azonosító, a verdikt, a bukott ellenőrzések és az ALAK
(hány figure, hánynak van saját forrása, hánynak saját dátuma, van-e jel-szintű
dátum, hány független forrás, kategória).

Miért kellett: 2026-07-27-ig a kapu bemenetei a brief-promptban készültek, be
lettek adva, és elszálltak -- **nulla futás volt rögzítve**, tehát visszamenőleg
nem lehetett megmondani, mit engedett át. Emiatt egy olyan egyszerű kérdés sem
volt megválaszolható, mint hogy "hány jel bukna el, ha a `figures_have_sources`
kritikussá válna", és szabályt mérés nélkül átállítani pont az a hiba, amit ez
a rendszer ki akar irtani.

Két dolog, amit szándékosan NEM csinál:
- **Nem tárol tartalmat.** Csak alak és azonosító. Ha egy jelnek nincs
  `dup_key`-e, a `claim`-je HASH-elve kerül be, nem szövegként -- a napló
  legyen visszaköthető a briefhez anélkül, hogy a brief második példánya lenne.
- **Nem tud elhasítani egy futást.** A `_log_batch_run` mindent elnyel. Ez
  szándékos: a napi brief fail-safe-je a kapu bármely hibájára azt mondja, hogy
  ne menjen ki brief, tehát egy íráshiba (tele lemez, csak olvasható könyvtár)
  némaságot okozna. A napló hiányozhat; a brief nem hiányozhat amiatt, hogy a
  napló hiányzott.

A napló MÉRÉSI ÁTHIDALÁS, nem végállapot. Ha a számok a
`price_benchmark_registry`-be kerülnek -- saját forrással és saját dátummal,
ahogy a séma szánta --, a forrás és a dátum sorszinten lesz ott, nem egy efemer
JSON-ban, és ez a kérdés nagyrészt megszűnik.

### Grandfathering: gépi kényszer, nem csak prompt-szabály (2026-07-27)

A `get_active_registry()` minden sorhoz ad egy `citable_as_number` mezőt
(`data_as_of IS NULL` -> `False`), és a `False` sorok mellé egy `citation_limit`
magyarázatot. A `--dump` kimenet külön `registry_number_citation_blocked`
kulcsban is összesíti (darabszám + id-lista), hogy ne egy hosszú lista 37.
sorában kelljen észrevenni. Jelentése: a sor TÉMAKÉNT hivatkozható a briefben,
SZÁM-FORRÁSKÉNT nem.

Miért kód és nem prompt: a `data_as_of` kitöltése is "csak prompt-szabály" volt,
és 172 sorból 172-ben üresen maradt. Egy szabály, ami csak egy prompt-fájlban
él, pontosan addig él, amíg valaki elolvassa. A prompt-szabály megmarad, de nem
ez az egyetlen védelmi vonal -- és a kapu a kimenet felől is fogja ugyanezt: egy
dátum nélküli szám DEGRADED lesz, akármelyik úton próbál a briefbe jutni.
Visszamenőleg tippelt dátummal feltölteni továbbra is TILOS.

```bash
python3 scripts/intel_quality_gate.py --file signals.json   # batch: JSON + emberi összefoglaló
python3 scripts/intel_quality_gate.py --selftest             # beépített tesztesetek
```

### Bekapcsolás

1. A telepítő a két sablont a `~/.claude/scheduled-tasks/` alá seedeli (`{{INSTALL_DIR}}`, `{{MAIN_AGENT_ID}}`, `{{OWNER_NAME}}` behelyettesítéssel), **kikapcsolt** állapotban.
2. Írd át az `intel-collector/SKILL.md` DOMAIN blokkjait a saját figyelt témáidra (a "FUTÁS VÉGE" registry-írás rész a fix kontraktus, azt hagyd meg).
3. Kapcsold be mindkét taskot (dashboard → Ütemezés, vagy `task-config.json` → `"enabled": true`).

### Python API

A brief (vagy bármely más fogyasztó) importálhatja is:

```python
import sys; sys.path.insert(0, "scripts")
from intel_db import get_active_registry, get_watchlist, get_active_focus
```

*Kapcsolódó: [Ütemezett feladatok](scheduled-tasks.md), [Heartbeat + autonómia](heartbeat-autonomy.md), [Dream-engine](dream-engine.md)*
