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
  tényként): van forrás; tény és következtetés külön mezőben; gyorsváltozó
  (ár/FX/kvóta) adatnál van adat-időpont; ár/FX-jelnél legalább 2 FÜGGETLEN
  forrás (a `sources:[{{outlet,origin,is_syndication}}]` szerkezetből a
  különböző `origin`-eket számolja -- 3 URL egy Fastmarkets-szindikációból =
  1 forrás); érvényes ártípus; marketingár csak spec-cel; döntési jelnél a
  MASLEN-hatás `derived_from`-mal levezetve.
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
