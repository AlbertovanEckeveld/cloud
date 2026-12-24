# ADR-0005: Object storage via de S3-API van RustFS

**Status:** aangenomen (2026-12-21)

## Context

Drive en foto's slaan bestanden op in RustFS, via de S3-API (zie
`docs/overview.md`). RustFS staat op het privé-netwerk en is niet vanaf
internet bereikbaar (`docs/infrastructure.md`). Gebruikers mogen nooit
zelf bepalen waar iets wordt opgeslagen, en de opslag moet klaar zijn voor
synchronisatie (ADR-0002).

## Besluit

- **boto3 als client**, licentie Apache-2.0.
  - Er komen zes pakketten bij: boto3, botocore, s3transfer, jmespath,
    python-dateutil en tzdata.
  - Gekozen boven obstore (jong, binaire code) en een eigen client (zelf
    een ondertekeningsprotocol schrijven). boto3 is de referentie waartegen
    S3-compatibele servers testen.
  - boto3 is synchroon. Elke aanroep loopt in een thread, wat bij ~20
    gebruikers niets kost.
  - boto3 heeft geen type-informatie. Daarom staat er een mypy-uitzondering
    voor alleen `boto3` en `botocore`, en zet `core/storage.py` elk
    resultaat ter plekke om naar een gewoon type.
- **Alleen `core/storage.py` kent boto3.** De interface is klein:
  - `put` geeft grootte en sha256 terug.
  - `open` geeft een stream.
  - `exists` en `delete`.
  
  Overstappen op een andere client raakt zo maar één bestand.
- **Een sleutel is altijd een UUID van de server, een bucket altijd een
  `Bucket`.** Beide worden ook tijdens het draaien gecontroleerd. Een pad of
  bestandsnaam van een gebruiker kan zo nooit een plek in de opslag worden.
  Naam, eigenaar en type horen in de database van de module.
- **Data loopt via de app, niet via presigned URLs.** Daardoor:
  - blijft RustFS intern;
  - controleert de module bij elke download de autorisatie en zet hem in
    de audit-trail.
- **Een upload wordt eerst helemaal ontvangen.** Tot 8 MiB gebeurt dat in
  het geheugen, daarboven op schijf. Daarna:
  - zijn de grootte en de sha256 bekend voordat er iets naar RustFS gaat;
  - komt een te groot bestand nooit in de opslag;
  - verstuurt boto3 een groot object zelf in delen.
- **Fouten zonder details.** De aanroeper krijgt alleen `StorageError` (of
  `ObjectNotFoundError` / `ObjectTooLargeError`). In de log komt alleen de
  foutcode, nooit de melding van de server, die de bucket of de sleutel kan
  noemen.
  - boto3, botocore, s3transfer en urllib3 loggen niets onder WARNING.
    botocore logt de headers op DEBUG, inclusief de handtekening.
- **Configuratie** staat in `load_storage_config` en is los van `Config`
  tot een module opslag gebruikt (least privilege). De variabelen zijn
  `CLOUD_S3_ENDPOINT`, `CLOUD_S3_ACCESS_KEY` en `CLOUD_S3_SECRET_KEY`.
  - https is verplicht. Alleen in development mag http, en dan alleen naar
    een privé-IP-adres. Daarbuiten versleutelt NetBird het verkeer al.
  - De keys zijn een `Secret`.
- **Tests draaien tegen de echte RustFS**, maar alleen in buckets die op
  `-test` eindigen. Het achtervoegsel staat vast in de testcode, niet in de
  omgeving, en de tests maken die buckets zelf aan. De app maakt nooit
  buckets: dat doet een beheerder.

## Gevolgen

- Sinds N5a (notes) gebruikt de app opslag: `build_app` laadt
  `load_storage_config` en `create_app` krijgt de storage mee. Zonder
  geldige `CLOUD_S3_*` start de app niet (fail securely). Er is een derde
  bucket, `notes`, die een beheerder aanmaakt zoals de andere.

- Volgorde bij het opslaan: eerst het object, dan de rij in de database.
  Gaat het tussendoor mis, dan blijft er hooguit een object zonder rij over.
  Een rij zonder data kan niet ontstaan.
- Wezen opruimen (sinds N5c, notes): de database houdt een wachtrij bij van
  keys die weg mogen (`note_object_removals`), en een dagelijkse job
  verwijdert die objecten. Een upload zet zijn key vóór het object in de
  wachtrij; de rij haalt hem er in dezelfde transactie weer uit. Zo hoeft
  de app de bucket nooit te lijsten (geen `ListBucket`-recht) en wordt er
  nooit iets op een gok verwijderd. Drive volgt hetzelfde patroon.
- Een upload staat kort in het geheugen of in een tijdelijk bestand van de
  app. Dat bestand verdwijnt na de upload, ook bij een fout.
- Nog open:
  - Versleuteling at rest (SSE in RustFS of schijfversleuteling op de
    host). Dat is een aparte keuze over de infrastructuur.
  - Een eigen access key voor de app met een policy die alleen de
    app-buckets toestaat. Nu gebruikt dev de root-key van RustFS.
