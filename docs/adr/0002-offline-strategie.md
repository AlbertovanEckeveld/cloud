# ADR-0002: Offline-strategie

- **Status:** Geaccepteerd (optie B)
- **Datum:** 2026-12-20

## Context

`docs/overview.md` stelt twee eisen die vaak door elkaar lopen:

1. **Lokaal blijven werken:** de server en de gekoppelde services werken ook
   als de internetverbinding wegvalt en je via het lokale netwerk verbindt.
2. **Offline clients:** clients blijven bruikbaar zonder verbinding en
   synchroniseren daarna.

Fase 1 is web + desktop. Deze keuze moet vóór bouwstap 2 (de database)
vallen, omdat ze het datamodel bepaalt: hoe id's ontstaan, hoe verwijderingen
worden bewaard en hoe een client vraagt "wat is er veranderd sinds X?".
Sync achteraf in een bestaand datamodel inbouwen is duur en foutgevoelig.

## Eis 1: lokaal blijven werken

Dit is vooral een ontwerpregel en kost weinig. **Voorstel: altijd zo doen.**

- Geen runtime-afhankelijkheid van internet: geen CDN's, externe fonts of
  scripts, geen externe identity provider, geen externe API voor
  kernfunctionaliteit.
- De app, PostgreSQL, RustFS, MQTT en Frigate zijn lokaal bereikbaar. Tijd
  komt van de lokale NTP-server.
- Aandachtspunt voor later (infrastructuur, niet voor nu): TLS-certificaten
  moeten zonder internet geldig blijven tot ze vernieuwd kunnen worden, en
  lokale DNS moet de interne namen kennen.

## Eis 2: offline clients — opties

### Optie A: online-only in fase 1, offline later

De webclient en de desktopclient werken alleen met verbinding. Offline wordt
later toegevoegd.

- **Voor:** het eenvoudigst, het minste code nu.
- **Tegen:** de must-have offline-eis wordt pas later ingelost. Het datamodel
  moet dan alsnog worden omgebouwd (id's, verwijderingen, wijzigingsvolgorde),
  met migraties op bestaande data.

### Optie B: datamodel nu sync-klaar, offline per module als die gebouwd wordt (advies)

Het datamodel krijgt vanaf de eerste tabel wat sync nodig heeft. De webclient
blijft in fase 1 online. Offline gedrag wordt per module gebouwd, in de
desktopclient, met een eenvoudige en voorspelbare conflictafhandeling.

- **Voor:** weinig extra werk nu (een paar kolommen en één regel per
  tabel), geen herbouw later. Elke module krijgt de conflictstrategie die bij
  haar data past.
- **Tegen:** iets meer kolommen en regels per tabel. De conflictafhandeling
  moet per module worden ontworpen en getest.

### Optie C: volledig local-first met CRDT's (zoals Automerge of Yjs)

Elke client heeft een volledige kopie. Wijzigingen worden automatisch
samengevoegd zonder conflicten.

- **Voor:** de beste offline-ervaring, ook bij gelijktijdig bewerken.
- **Tegen:** veel complexiteit en grote dependencies. De bibliotheken zijn
  vooral JavaScript of Rust; de Python-ondersteuning is beperkter (dat moet ik
  nog verifiëren). Dit botst met "eenvoud" en "weinig dependencies".
  Samenwerken in documenten regelt Collabora al.

## Advies: optie B

### Wat optie B vastlegt voor het datamodel (bouwstap 2)

Voor elke tabel met data die een client offline kan wijzigen:

| Kolom | Waarom |
|---|---|
| `id uuid` (UUIDv7) | Een client kan offline een record aanmaken zonder de server te vragen om een id. UUIDv7 is tijd-geordend, dus de index blijft compact. Python 3.14 heeft `uuid.uuid7()` in de standaardbibliotheek. |
| `revision bigint` | Wordt **door de server** gezet, uit één database-sequence, bij elke insert, update en verwijdering. Een client vraagt "alles met een revisie hoger dan N". Klokken van clients worden nooit vertrouwd. |
| `deleted_at timestamptz` | Een tombstone: een verwijdering moet ook bij een client aankomen die offline was. Opruimen van oude tombstones regelen we later. |
| `created_at`, `updated_at` | Al verplicht volgens `CLAUDE.md`; door de server gezet. |

### Conflictstrategie: optimistic concurrency, nooit stil overschrijven

Een client stuurt bij elke wijziging de revisie mee waarop die gebaseerd is.
Is het record intussen gewijzigd, dan weigert de server de wijziging en
beslist de client of de gebruiker wat er gebeurt. *Last writer wins* wijzen
we af: dat gooit stilletjes het werk van iemand weg.

Per module (de details volgen bij de bouw van die module):

| Module | Offline? | Conflictafhandeling |
|---|---|---|
| Notes | Ja, de belangrijkste | Bij een conflict komt er een conflictkopie naast de note; de gebruiker voegt ze samen. |
| Drive | Ja, via de desktopclient | Bestanden: een conflictkopie, zoals bij Nextcloud of Dropbox. Samen bewerken via Collabora is alleen online. |
| Foto's | Ja: een uploadwachtrij | Alleen toevoegen, dus geen conflicten. |
| Productiviteit | Ja | Kleine records; een conflict wordt aan de gebruiker getoond. |
| Surveillance | Nee | Live beelden hebben offline geen zin; via het lokale netwerk werkt het wel (eis 1). |

### Aanvulling bij de implementatie: commitvolgorde

*Toegevoegd bij bouwstap 2 (migratie `001`).*

Een revisie uit een sequence wordt uitgedeeld bij het schrijven, niet bij het
committen. Krijgt transactie A revisie 10 en B revisie 11, en commit B eerst,
dan kan een client die tot 11 heeft gesynchroniseerd revisie 10 nooit meer
zien.

**Besluit:** de trigger `set_sync_columns` neemt een transaction-level
advisory lock (`pg_advisory_xact_lock`) voordat hij een revisie uitdeelt.
Schrijvende transacties op gesynchroniseerde tabellen committen daardoor na
elkaar, en de commitvolgorde is gelijk aan de revisievolgorde.

- **Prijs:** schrijfacties op gesynchroniseerde tabellen wachten op elkaar.
  Voor ~20 gebruikers met korte transacties is dat verwaarloosbaar; houd
  transacties die gesynchroniseerde tabellen raken daarom kort.
- **Alternatief, als dit ooit te traag wordt:** synchroniseren op
  transactie-id's (`pg_current_xact_id()` en `pg_snapshot_xmin`). Dat is correct
  zonder te wachten, maar lastiger te begrijpen.

## Security-risico's (STRIDE) en hoe ze worden afgedekt

- **Information disclosure:** offline kopieën staan op apparaten, en een
  apparaat kan kwijtraken. Afdekking: alleen data synchroniseren waarvoor de
  gebruiker gemachtigd is, sessies kunnen worden ingetrokken, en volledige
  schijfversleuteling op clients is een vereiste (beleid, geen code). De
  wijzigingsfeed filtert per gebruiker in de service-laag, zodat een globale
  `revision` nooit records van een ander laat zien.
- **Tampering:** een client kiest zelf het id. Een kwaadwillende client kan
  het id van andermans record proberen. Afdekking: een insert met een bestaand
  id is een fout en nooit een update; elke update controleert eigenaarschap.
  Id's worden bij de grens gevalideerd als UUID. `revision` en de tijdstempels
  zet altijd de server.
- **Repudiation:** wijzigingen via sync gaan door dezelfde audit-trail als
  gewone wijzigingen (bouwstap 4).
- **Denial of service:** een client stuurt een enorme sync-batch. Afdekking:
  limieten op de batchgrootte en paginering van de wijzigingsfeed.
- **Elevation of privilege:** sync is geen achterdeur. Dezelfde
  autorisatiecontrole in `service.py` geldt voor sync en voor de gewone API.

## Gevolgen

- Bouwstap 2 (migraties) neemt deze kolommen op als vaste standaard voor
  tabellen met data die een client kan wijzigen.
- Tabellen die alleen de server beheert (zoals sessies en auditlog) hebben
  `revision` en `deleted_at` niet nodig. Die keuze maken we per tabel en
  leggen we vast in de migratie.
- De desktopclient en de technologie daarvan zijn een aparte beslissing en
  vallen buiten dit ADR.
- `docs/overview.md` verwijst onder "Genomen beslissingen" naar dit ADR.
