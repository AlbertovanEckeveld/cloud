# ADR-0006: Notes

**Status:** aangenomen (2026-12-21)

## Context

Notes is de eerste module na identity en het voorbeeld voor de volgende
modules (`CLAUDE.md`). Volgens ADR-0002 is het de belangrijkste module om
offline te gebruiken. Het datamodel is daarom sync-klaar, en een conflict
wordt nooit stil overschreven.

## Besluit

- **Platte tekst.** Regels en witruimte blijven zoals ze zijn. Markdown mag,
  maar wordt niet opgemaakt. Jinja escapet alles, dus er is geen XSS-risico
  en geen dependency nodig.
  - Opmaak via Markdown (`markdown-it-py`) kan later als aparte stap.
    Bestaande notities hoeven daarvoor niet te worden omgezet.
- **Alleen de eigenaar ziet een notitie.** Voor iedereen anders bestaat ze
  niet: het antwoord is hetzelfde als bij een ontbrekende notitie (404).
  - Elke query in `repo.py` filtert ook op `owner_id` (defense in depth).
  - Delen is een eigen ontwerpstap.
- **Zoeken** gebruikt de volledige-tekstzoekfunctie van PostgreSQL, zonder
  dependency (migratie 021). Mappen en tags komen later, of niet.
  - PostgreSQL houdt de kolom `search` zelf bij. Een treffer in de titel
    weegt zwaarder dan een in de tekst.
  - De taalinstelling is `dutch`. Woorden als "de" en "het" tellen niet mee,
    en regelmatige vormen worden samengevoegd ("boeken" vindt "boek").
    Onregelmatige vormen niet: "huizen" vindt "huis" niet, en "fietsen"
    vindt "fiets" niet. Een half woord vindt niets.
  - De zoekterm gaat via `websearch_to_tsquery`. Die accepteert alles wat
    iemand typt (`"melk brood" -kaas`) en geeft nooit een syntaxfout. De
    zoekterm is een gewone SQL-parameter.
  - Er zijn geen gemarkeerde fragmenten (`ts_headline`): die geven
    HTML-achtige tekst terug, en dat is een onnodig XSS-risico.
- **Datamodel** (migratie 020): `id`, `owner_id`, `title`, `body`,
  `revision`, `deleted_at`, `created_at` en `updated_at`.
  - De trigger `set_sync_columns` zet de revisie en de tijdstempels.
  - De titel is één regel van maximaal 200 tekens. De tekst is maximaal
    15.000 tekens (ongeveer 6 A4), en tabs en regeleinden blijven behouden.
    De database laat tot 100.000 tekens toe, zodat de grens later omhoog
    kan zonder nieuwe migratie.
  - Stuurtekens worden geweigerd.
  - Een `\r\n` uit een tekstvak wordt opgeslagen als `\n`.
  - De database controleert de maximale lengtes ook zelf.
- **Wijzigen en verwijderen noemen de revisie** waarop ze gebaseerd zijn. Is
  de notitie intussen gewijzigd, dan gebeurt er niets. De service geeft dan
  de huidige versie terug, zodat de gebruiker kan kiezen. Dat geldt ook
  voor verwijderen: anders zou een verwijdering een wijziging wegvagen die
  de gebruiker nooit heeft gezien.
- **Verwijderen laat een tombstone achter.** De rij blijft bestaan zodat een
  offline client de verwijdering ook hoort, maar titel en tekst worden
  meteen gewist.
- **De lijst staat op revisie**, zodat het laatst gewijzigde bovenaan staat.
  Een revisie stijgt bij elke wijziging, ook binnen één transactie, en
  `updated_at` doet dat niet.
- **Audit:** aanmaken, wijzigen en verwijderen worden vastgelegd, met alleen
  het id van de notitie. Titel en tekst zijn persoonsgegevens en komen er
  niet in. Lezen wordt niet gelogd.
- **Nog geen JSON-API voor sync.** Die komt met de desktopclient, die nog een
  aparte beslissing is (ADR-0002). De service ondersteunt revisies al.

## Gevolgen

- **De grens van 64 KB per request (`MAX_BODY_SIZE`) blijft voor de hele
  app.** Het formulier is daarom `multipart/form-data`. Zo gaat de tekst
  als UTF-8 mee, in plaats van als `%C3%A9` (zes bytes voor een `é`).
  15.000 tekens van elk vier bytes passen dan nog onder 64 KB.
  - Gekozen boven een hogere grens per route of voor de hele app: geen
    extra code, en inloggen en de rest blijven even streng.
- **Gedeelde HTTP-helpers staan in `core/web.py`** (`checked_form`, `page`).
  Notes importeert niets uit identity. Identity heeft nog eigen kopieën in
  `identity/web.py`; die omzetten is een losse opruimstap.
- **Het menu** bestaat uit de modules op volgorde. Daarna komt
  `ADMIN_NAVIGATION` van identity, zodat Beheer altijd onderaan staat.
- Notities staan onversleuteld in PostgreSQL, net als de rest van de data.
  Versleuteling at rest is nog een open keuze voor de infrastructuur.
