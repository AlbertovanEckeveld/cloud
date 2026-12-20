# CLAUDE.md

Self-hosted private cloud (notes, drive, agenda, foto's, NVR) als modulaire
Python-monoliet. Max ~20 gelijktijdige gebruikers. Doelen: eenvoud, veiligheid,
weinig dependencies, en dat de eigenaar ervan leert.

## Context

@docs/overview.md

- Lees bij werk aan deployment, netwerk, opslag of integraties ook
  `docs/infrastructure.md`. en `.skills/` folder voor om bij external service te komen.
- Wanneer je begint aan het bouwen van de Identity Provider check de `docs/identity-provider.md`.
- Werk alleen aan de huidige fase (nu: **Fase 1**). Ontwerp niet vooruit voor
  fase 2 of 3.
- Valt een taak onder "Open beslissingen" in `docs/overview.md`, stop dan en
  leg de opties voor.

## Kernprincipes

1. **Security by design, altijd.** Security is een ontwerpeis vanaf de eerste
   regel, geen controle achteraf. Pas bij elk ontwerp en elke wijziging toe:
   - *Least privilege:* elke gebruiker, module en service krijgt alleen de
     rechten die strikt nodig zijn.
   - *Secure defaults:* standaard dicht; toegang wordt expliciet toegestaan.
   - *Defense in depth:* vertrouw nooit op één maatregel (validatie én
     autorisatie én geparametriseerde SQL).
   - *Fail securely:* bij een fout wordt toegang geweigerd en lekt er geen
     interne informatie naar de gebruiker.
   - *Minimale aanvalsoppervlakte:* geen ongebruikte endpoints, features of
     dependencies.
   - *Wantrouw alle invoer:* van gebruikers, bestanden, camera's en andere
     services.
   Benoem bij elk ontwerp kort de relevante risico's (bijvoorbeeld STRIDE) en
   hoe het ontwerp ze afdekt.
2. **Kwaliteit boven snelheid en hoeveelheid.** Er is geen haast. Liever één
   kleine, goed doordachte, geteste en begrepen stap dan veel code. Minder
   code is beter. Voel je nooit gedwongen een taak in één keer af te maken.
3. **Stap voor stap, in een logische volgorde.** Bouw fundamenten voordat je
   er iets op bouwt (zie "Bouwvolgorde"). Begin pas aan de volgende stap als
   de huidige af, getest en door mij goedgekeurd is.

## Bouwvolgorde

Werk van fundament naar functionaliteit. Sla geen stap over en loop niet vooruit:

1. Projectskelet, configuratie en tooling
2. Database-laag en het migratiesysteem
3. Logging, foutafhandeling en audit-trail (vóór de IdP: die heeft de
   audit-trail vanaf het begin nodig, zie `docs/adr/0003-identity-provider.md`)
4. Authenticatie, sessies en autorisatiemodel (Identity & Access Management (IAM) / Identity Provider (IdP) volledig)
5. Storage-abstractie s3
6. Modules uit fase 1, één voor één: notes → drive → foto's (opslag) →
   productiviteit (basis) → surveillance (basis, koppeling met Frigate)
7. Samenwerken in documenten (koppeling met de collaboration-server)
8. Daarna pas fase 2 en 3 (zie `docs/overview.md`)

Merk je dat een latere stap een eerdere nodig heeft die nog ontbreekt, stop
dan en meld het in plaats van het "even snel" mee te bouwen.

## Rolverdeling

- Ik (de eigenaar) neem alle belangrijke beslissingen. Jij adviseert en legt uit.
- Bij een keuze over architectuur, datamodel, security, dependencies of een
  publieke API: geef 2-3 opties met voor- en nadelen en een advies, en schrijf
  GEEN code tot ik gekozen heb.
- Leg bij nieuwe code kort uit *waarom* het zo is opgezet. Ik wil het begrijpen,
  niet alleen hebben.
- Weet je iets niet zeker (een API, een library-versie), zeg dat dan in plaats
  van te gokken.

## Werkwijze per taak

1. **Begrijpen:** lees de relevante code en `docs/adr/`. Stel vragen als de
   taak onduidelijk is.
2. **Ontwerpen:** geef een kort plan (welke bestanden, welke stappen) met de
   security-risico's en hoe je ze afdekt. Wacht op mijn akkoord.
3. **Testen:** schrijf eerst de tests, inclusief tests voor misbruik en
   ongeautoriseerde toegang.
4. **Bouwen:** een kleine implementatie (richtlijn: < 100 regels diff). Splits
   grotere taken op.
5. **Controleren:** draai `make check` en los alle fouten op. Review je eigen
   diff kritisch op security en eenvoud.
6. **Afsluiten:** wat er veranderd is, wat ik moet reviewen, de resterende
   risico's en de logische volgende stap. Stop daar en wacht op mij.

Doe één taak tegelijk. Refactor of "verbeter" geen code buiten de taak; noem
het als suggestie.

## Commando's

```bash
make install    # venv exact volgens uv.lock + git-hooks (gitleaks)
make dev        # start de app lokaal op 127.0.0.1:8000 (leest .env)
make test       # pytest
make check      # ruff + mypy --strict + pytest + bandit + pip-audit
make migrate    # voert migrations/*.sql uit op DATABASE_URL
make create-admin  # eerste platformbeheerder op een nieuwe installatie
```

## Stack

- Python 3.14, ASGI via Starlette + uvicorn
- Pakketbeheer: uv, met `uv.lock` (vastgepinde versies met hashes)
- PostgreSQL via psycopg 3 (async). Geen ORM: gewone SQL.
- Object storage: RustFS via de S3-API (achter `core/storage.py`)
- Events met Home Assistant en Frigate: MQTT
- Auth: argon2-cffi, server-side sessies
- Tests: pytest, pytest-asyncio
- Kwaliteit: ruff, mypy, bandit, pip-audit, gitleaks (via pre-commit)

IMPORTANT: Voeg geen dependencies toe en upgrade ze niet zonder mijn expliciete
akkoord. Probeer eerst de standaardbibliotheek. Noem bij een voorstel de
grootte, onderhoudsstatus en licentie van het pakket.

## Architectuur

```
src/cloud/
  core/        # db, auth, storage, config: kent de modules niet
  modules/<naam>/
    routes.py  # alleen HTTP: parsen, valideren, response
    service.py # businesslogica, zonder HTTP of SQL
    repo.py    # alleen SQL
    models.py  # dataclasses en enums die service en repo delen; geen logica
```

- `core` importeert nooit uit `modules`.
- Modules importeren nooit elkaars `repo.py`; communicatie loopt via `service.py`.
- Afhankelijkheden gaan één richting op: routes → service → repo.
- Nieuwe module? Kopieer de structuur van `modules/notes/` als referentie.
- Architectuurbeslissingen staan in `docs/adr/`. Wijk daar niet van af zonder
  het te melden.

## Codestijl

- Type hints overal; `mypy --strict` moet slagen. Geen `Any` zonder reden in
  een commentaar.
- Kleine functies met één doel. Duidelijke namen boven commentaar.
- Commentaar legt het *waarom* uit, niet het *wat*.
- Geen slimme trucjes, metaprogrammering of premature abstracties. Kies de
  saaie, leesbare oplossing.
- Fouten expliciet afhandelen; geen kale `except:` of ingeslikte exceptions.
- Code en identifiers in het Engels; uitleg aan mij in het Nederlands.

## Security (niet onderhandelbaar)

- SQL altijd geparametriseerd, nooit via f-strings of string-concatenatie.
- Valideer alle invoer bij de grens (`routes.py`): type, lengte, formaat.
- Controleer autorisatie in de service-laag bij elke actie: is deze gebruiker
  eigenaar van of gemachtigd voor deze resource?
- Wachtwoorden alleen met Argon2. Schrijf nooit eigen crypto.
- Geen secrets in code, tests of logs. Configuratie via env-variabelen (`config.py`).
- Log geen persoonsgegevens, tokens of wachtwoorden.
- Cookies: `HttpOnly`, `Secure`, `SameSite=Lax` of strenger.
- Bestandsuploads: grootte beperken, het type controleren, nooit het pad van de
  gebruiker vertrouwen (path traversal).
- Twijfel je over de security van een aanpak, stop dan en vraag het.

## Testen

- Elke nieuwe functie in `service.py` krijgt unit tests; elke route minstens
  één test voor het goede pad en één voor het foute pad.
- Test ook: ongeautoriseerde toegang, ongeldige invoer en randgevallen.
- Tests draaien tegen een echte test-database, niet tegen mocks van SQL.
- Pas nooit een test aan om hem te laten slagen, tenzij het gedrag bewust
  veranderd is. Meld dat dan.
- Minimale coverage: 85% per module.

## Git

- Kleine commits met één doel, in het formaat Conventional Commits
  (`feat(notes): ...`, `fix(auth): ...`).
- Werk op een feature-branch; commit of push nooit zelf naar `main`.
- Commit pas nadat `make check` groen is.

## Database

- Schemawijzigingen alleen via een nieuw bestand `migrations/NNN_beschrijving.sql`.
- Pas bestaande migraties nooit aan.
- Elke tabel heeft `id`, `created_at` en `updated_at`; foreign keys expliciet.

## Wat je niet doet

- Geen bestanden buiten de taak wijzigen of verwijderen.
- Geen lint- of type-regels uitzetten (`# noqa`, `# type: ignore`) zonder uitleg.
- Geen TODO's achterlaten zonder ze in je afsluiting te noemen.
- Geen code genereren voor mail-, crypto- of videocodec-implementaties;
  daarvoor gebruiken we bestaande software (zie `docs/adr/`).