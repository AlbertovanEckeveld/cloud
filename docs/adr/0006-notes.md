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
- **Zoeken** gebruikt de volledige-tekstzoekfunctie van PostgreSQL. Dat komt
  als laatste stap. Mappen en tags komen later, of niet.
- **Datamodel** (migratie 020): `id`, `owner_id`, `title`, `body`,
  `revision`, `deleted_at`, `created_at` en `updated_at`.
  - De trigger `set_sync_columns` zet de revisie en de tijdstempels.
  - De titel is één regel van maximaal 200 tekens. De tekst is maximaal
    100.000 tekens, en tabs en regeleinden blijven behouden.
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

- De app weigert nu elk request boven 64 KB (`MAX_BODY_SIZE` in `app.py`).
  Een notitie van 100.000 tekens past daar niet in. Hoe de pagina's
  daarmee omgaan, wordt bij stap 2 besloten.
- Notities staan onversleuteld in PostgreSQL, net als de rest van de data.
  Versleuteling at rest is nog een open keuze voor de infrastructuur.
