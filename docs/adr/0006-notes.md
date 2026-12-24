# ADR-0006: Notes

**Status:** aangenomen (2026-12-21)

## Context

Notes is de eerste module na identity en het voorbeeld voor de volgende
modules (`CLAUDE.md`). Volgens ADR-0002 is het de belangrijkste module om
offline te gebruiken. Het datamodel is daarom sync-klaar, en een conflict
wordt nooit stil overschreven.

## Besluit

- **Markdown, opgemaakt op de server** (N1b, `notes/markdown.py`). Het doel
  is een notitie-app in de stijl van Obsidian; de opbouw gaat in stappen
  (N1 fundament, N2 editor, N3 links, ...).
  - `markdown-it-py` met `mdit-py-plugins` (beide MIT, getypeerd): de
    CommonMark-basis plus tabellen, doorhalen, takenlijsten en voetnoten.
  - Ruwe HTML staat uit: `<script>` of `<img onerror>` in een notitie wordt
    tekst. Links mogen alleen `http:`, `https:`, `mailto:` of relatief zijn;
    `javascript:`, `data:` en de rest worden gewone tekst. Externe links
    krijgen `rel="noopener noreferrer nofollow"`.
  - De bron blijft platte tekst in de database. Opmaak gebeurt bij het
    tonen, dus een betere renderer vraagt geen omzetting.
- **Mappen** (N1a, migratie 022): een boom van `note_folders`, maximaal 10
  diep en 1.000 per gebruiker. Een map kan niet in zichzelf of in een map
  daaronder. Een map gaat met alles erin naar de prullenbak (N4e).
  - Een foreign key op `(owner_id, parent_id)` en `(owner_id, folder_id)`:
    de database laat een map of notitie nooit naar de map van een ander
    wijzen.
- **Een titel is verplicht en uniek per map** (hoofdletters tellen niet),
  zonder `[ ] # ^ | \ /`. Die tekens horen bij wikilinks (`[[titel|alias]]`,
  `#kop`, `^blok`) en paden, die in N3 komen. Bestaande titels zijn in
  migratie 022 daarop aangepast.
- **Alleen de eigenaar ziet een notitie.** Voor iedereen anders bestaat ze
  niet: het antwoord is hetzelfde als bij een ontbrekende notitie (404).
  - Elke query in `repo.py` filtert ook op `owner_id` (defense in depth).
  - Delen is een eigen ontwerpstap.
- **Zoeken** gebruikt de volledige-tekstzoekfunctie van PostgreSQL, zonder
  dependency (migratie 021).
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
- **Verwijderen zet in de prullenbak** (N4e). Pas als die geleegd wordt
  (N4e-2) blijft er een tombstone over: de rij blijft bestaan zodat een
  offline client de verwijdering ook hoort, maar titel en tekst worden
  gewist.
- **De lijst staat op revisie**, zodat het laatst gewijzigde bovenaan staat.
  Een revisie stijgt bij elke wijziging, ook binnen één transactie, en
  `updated_at` doet dat niet.
- **Audit:** aanmaken, wijzigen, hernoemen, verplaatsen en verwijderen van notities en
  mappen worden vastgelegd, met alleen het id. Titels, namen en tekst zijn
  persoonsgegevens en komen er niet in. Lezen wordt niet gelogd.
- **Het scherm** (N1c): links de boom met al je mappen en notities, rechts
  de pagina. Op een smal scherm staat de boom onder de pagina.
  - De boom gebruikt `<details>`: mappen gaan open en dicht zonder script,
    dus de CSP hoeft niet te veranderen.
  - `/notes/<id>` is de editor, die zelf opslaat (N2a, ADR-0007);
    `?view=read` toont de notitie opgemaakt.
- **Alles wijzigen gebeurt in de boom zelf** (N2b, `static/notes/tree.js`),
  zonder eigen pagina's of kaarten met formulieren:
  - een contextmenu (rechtermuisknop, Shift+F10 of de menutoets, of ⋯
    voor touch), met nieuw, openen, naam wijzigen, verplaatsen en
    verwijderen;
  - een naam wijzigen ter plekke: dubbelklik op een map, of F2;
  - verplaatsen door te slepen, of via "Verplaatsen naar…" (voor
    toetsenbord en touch);
  - Delete zet in de prullenbak, zonder eerst te vragen: de melding
    erna heeft "Ongedaan maken" (N4e).
  - De routes antwoorden in JSON, met dezelfde CSRF-controle. De boom
    stuurt de revisie mee die hij toont: is er intussen iets gewijzigd,
    dan gebeurt er niets (409).
  - Wordt de open notitie gewijzigd, dan slaat de editor eerst op
    (`notes:flush`), zodat de boom van de nieuwste revisie uitgaat.
  - Iets nieuws komt naast wat open staat, zoals in een bestandsbeheerder.
  - De mappenpagina toont alleen nog wat erin zit.
  - Bewerken en verplaatsen gebeuren in één transactie: mislukt het
    verplaatsen, dan wordt ook de bewerking teruggedraaid.
- **Links tussen notities** (N3a, `links.py`):
  - `[[Titel]]`, `[[Titel|alias]]` en `[[Map/Titel]]`. Een `#kop` of
    `^blok` erachter mag; de link wijst dan naar de notitie zelf.
  - Welke notitie een link bedoelt, wordt bepaald bij het tonen:
    `[[Map/Titel]]` is precies dat pad vanaf de top. `[[Titel]]` kiest
    eerst de titel in de eigen map, en anders de enige met die titel.
    Zijn er meer, dan is de link dubbelzinnig en zegt de pagina: schrijf
    het pad.
  - Opgeslagen in `note_links` als tekst (genormaliseerd, kleine letters),
    niet als id: een link naar een notitie die er nog niet is, blijft zo
    gewoon wachten. De lijst wordt bij elke save vervangen; links in code
    tellen niet mee. Hooguit 500 per notitie.
  - `note_links` wordt niet gesynct: een client leest dezelfde links uit
    de tekst. Daarom zonder `revision` en `deleted_at`.
  - "Gelinkt vanuit" zoekt links op de titel en het pad van de notitie, en
    lost elke link opnieuw op vanuit de map van de notitie die linkt.
  - Een link naar een notitie die er nog niet is, is een knop
    (`static/notes/links.js`) die hem maakt, in de map van de link.
    Daarvoor neemt `POST /notes/new` een optionele titel aan.
- **Links gaan mee bij hernoemen en verplaatsen** (N3c-1), van een
  notitie of van een map (dan alles eronder), ook bij een nieuwe titel uit
  de editor:
  - vóór de wijziging wordt vastgelegd welke notities naar wat er beweegt
    linken; erna wordt elke link die die notitie niet meer vindt opnieuw
    geschreven, in de kortste vorm die wel klopt (de titel, anders het
    pad). `#kop` en `|alias` blijven; een link die nog werkt, blijft zoals
    hij is;
  - in dezelfde transactie, met de notities vergrendeld (`FOR UPDATE`, in
    vaste volgorde). Ze krijgen een nieuwe revisie: een ander tabblad dat
    er een bewerkt, krijgt het conflictscherm, nooit een stille overschrijving;
  - niet aangeraakt: codeblokken, de links van een notitie naar zichzelf
    (die tekst kan open staan in de editor), en een tekst die te lang zou
    worden. Een `[[link]]` in inline code wordt wel herschreven: markdown-it
    geeft daar geen posities voor;
  - hooguit 1000 notities per wijziging; elk krijgt een audit-event
    `notes.links_updated`, met alleen het id.
  - De links *uit* een verplaatste notitie gaan niet mee: een `[[Titel]]`
    daarin kan na de verplaatsing een andere notitie vinden.
  - Op de pagina (N3c-2): elke hernoeming en verplaatsing antwoordt met
    `relinked`, de ids van de herschreven notities. De boom slaat de editor
    eerst op, zegt "De links in n andere notities zijn bijgewerkt", en laadt
    de pagina opnieuw als de open notitie erbij is. De titel in de editor
    wordt bewaard bij het verlaten van het veld of Enter (Escape zet hem
    terug), niet bij elke letter: één hernoeming herschrijft links één keer.
- **Koppen en inhoudsopgave** (N4a):
  - elke kop krijgt in de leesweergave een id uit zijn woorden, altijd met
    `kop-` ervoor (`kop-plan-van-aanpak`; dezelfde kop nog eens: `-2`).
    Alleen letters, cijfers, `_` en `-`, dus veilig in een attribuut; en
    door het voorvoegsel kan een kop nooit het id van een element van de
    pagina zelf krijgen (DOM clobbering);
  - een inhoudsopgave naast de tekst (vanaf twee koppen), erboven als het
    notitievak smal is; in de editor bijgewerkt tijdens het typen
    (`static/notes/editor-outline.js`), en een klik zet de cursor op de kop;
  - `[[Notitie#Kop]]` en `[[#Kop]]` (een kop in de notitie zelf) springen
    naar die kop; de editor opent op de kop uit het adres (`#kop-…`).
    De editor maakt ankers na zoals `markdown.py`: bij bijzondere tekens in
    een kop kan dat verschillen, en dan opent hij bovenaan.
- **Snel naar een notitie** (N4b, `static/notes/switcher.js`): Ctrl+O of
  Ctrl+K (Cmd op een Mac) opent op elke notitiepagina een venster dat een
  notitie zoekt op titel en mappen. Elk getypt woord moet erin staan; een
  titel die begint met wat je typt komt eerst. De notities komen uit de
  boom op de pagina: geen extra verzoek, en het venster toont nooit meer
  dan de pagina al toont. Enter opent de notitie, de editor slaat eerst
  op. De laatste regel zoekt in de tekst, met de zoekfunctie die er al was
  (`/notes?q=`).
- **Tags** (N4c, `tags.py`): `#tag` in de tekst, aan het begin van een
  woord. Een tag bestaat uit letters, cijfers, `_` en `-`, met `/` voor
  een tag onder een tag, en bevat minstens één letter (`#123` is geen tag).
  Een tag in code of in een kop telt niet. Net als links worden de tags
  bij elke save opnieuw uit de tekst gelezen en afgeleid opgeslagen in
  `note_tags` (migratie 024), in kleine letters en zonder sync: de tekst
  is de bron. `#idee/later` wordt opgeslagen als `idee` en `idee/later`,
  zodat `idee` hem ook vindt. Hooguit 100 per notitie, en de zijbalk toont
  er hooguit 1000.
  - In de leesweergave is een tag een link naar `/notes?tag=…`: je
    notities met die tag, de laatst gewijzigde eerst. Een ongeldige tag in
    het adres geeft 400.
  - Onder de boom staat een sectie "Tags", met per tag het aantal
    notities.
  - Bestaande notities krijgen hun tags uit een benadering in SQL: die telt
    ook tags in code en koppen. De eerstvolgende save maakt het exact.
  - In de editor (N4c-2, `static/notes/editor-tags.js`) zijn tags
    gekleurd. Na `#` en een letter krijg je je bestaande tags te zien (uit
    de sectie "Tags"), en Ctrl+klik (Cmd+klik) of Alt+Enter opent de
    tagpagina; de editor slaat eerst op. De editor volgt de regel van de
    server zo goed mogelijk, met CodeMirrors eigen parse voor code, koppen
    en links. Veranderen de tags bij een save, dan telt de sectie "Tags"
    opnieuw. Er is één `autocompletion()` met twee bronnen, links en tags:
    twee aparte zouden botsen op `override`.
- **Favorieten** (N4d): notities bovenaan de zijbalk, in een eigen
  volgorde. Ze staan in een eigen tabel, `note_favourites` (migratie 025),
  en niet in een kolom op `notes`: een ster raakt dan de revisie van de
  notitie niet, en een editor in een ander tabblad krijgt geen conflict.
  - De tabel wordt gesynct zoals de notities (ADR-0002). Uitzetten maakt
    een tombstone, en weer aanzetten haalt dezelfde rij terug, dus de
    tabel groeit niet.
  - Aan- en uitzetten gaat via het contextmenu (`POST
    /notes/<id>/favourite`, `on=1` of `on=0`). Er is geen revisie nodig:
    `on` en `off` noemen de eindtoestand, dus er gaat niets verloren.
  - Een notitie in de prullenbak is geen favoriet, tot hij terugkomt. Er
    kunnen hooguit 200 favorieten zijn.
  - De volgorde wijzig je door te slepen, of met "Omhoog" en "Omlaag" in
    het menu (voor een touchscreen en het toetsenbord). `POST
    /notes/favourites/order` krijgt alle favorieten in de nieuwe volgorde
    (`note_id`, herhaald). Een revisie is niet nodig: de server weigert
    (409) als de lijst niet precies de favorieten van nu noemt, dus als er
    intussen ergens een bij kwam of af ging. Twee tabbladen die alleen de
    volgorde wijzigen: de laatste wint, en er gaat niets verloren.
  - Alleen een favoriet die verschoven is krijgt een nieuwe positie, en
    dus een nieuwe revisie voor de sync.
- **De prullenbak** (N4e-1, migratie 026): verwijderen zet een notitie of
  map in de prullenbak, met inhoud en al. `trashed_at` en `trash_batch`
  op `notes` en `note_folders`.
  - Een map gaat erin met alles erin, als één batch, en komt er ook zo
    uit. Wat al eerder in de prullenbak lag houdt zijn eigen batch.
  - Wat in de prullenbak ligt is verder nergens: niet in de boom, het
    zoeken, de lijst, links, backlinks, tags, favorieten of de
    autocomplete. Er kan niets in een map in de prullenbak. Links, tags en
    de favoriet blijven bewaard, voor als hij terugkomt.
  - Een titel of mapnaam in de prullenbak is weer vrij: de unieke indexen
    gelden alleen buiten de prullenbak. Is de naam bij terugzetten bezet,
    dan komt er " (teruggezet)" achter (en daarna " (teruggezet 2)"…),
    binnen de maximale lengte.
  - Terugzetten gaat naar de oude plek. Bestaat die map niet meer (of ligt
    hij zelf in de prullenbak), of zou het intussen te diep worden, dan
    naar boven.
  - Wat in de prullenbak ligt telt mee voor de limieten (10.000 notities,
    1.000 mappen), tot die geleegd is. Zo groeit de prullenbak niet zonder
    eind, en lukt terugzetten altijd.
  - Een delete antwoordt met de batch; `POST /notes/trash/<batch>/restore`
    zet die terug. De boom laat na een delete "Ongedaan maken" zien, ook
    na een delete vanuit het ⋯-menu van de notitie zelf.
  - Audit: `notes.deleted`, `notes.folder_deleted` en `notes.restored`,
    met alleen het id.
  - De pagina "Prullenbak" (N4e-2, `/notes/trash`, met een link onder de
    boom) toont elke batch als wat er bovenop lag, met wat erin zat, de
    datum en wanneer hij weggaat. Terugzetten blijft op die pagina
    (`back=trash`: alleen dat ene woord, nooit een URL uit het formulier,
    dus geen open redirect).
  - "Prullenbak legen" vraagt eerst, in een native popover (geen script,
    de CSP blijft gelijk). Een dagelijkse taak (`purge_old_trash` in
    `run_daily`) leegt wat er langer dan 30 dagen ligt. In beide gevallen
    blijft een tombstone over: titel, tekst, links en tags gaan, een
    favoriet wordt ook een tombstone. Audit: `notes.trash_emptied` (door
    de gebruiker) en `notes.trash_purged` (zonder actor, met de eigenaar
    als doel).
- **Bijlagen** (N5a, migratie 027): een bestand hoort bij één notitie. Het
  bestand is een object in de bucket `notes` onder het id van de rij
  (ADR-0005); naam, type, grootte en sha256 staan in `note_attachments`,
  gesynct zoals de notities (een tombstone bij verwijderen).
  - Het type komt uit de eerste bytes (`notes/attachments.py`), nooit uit
    de naam of uit wat de upload zegt. Alleen PNG, JPEG, GIF en WebP worden
    getoond; al het andere (ook SVG en HTML) alleen als download, met
    `application/octet-stream` en `Content-Disposition: attachment`.
  - Elke response met een bestand krijgt een eigen CSP (`sandbox;
    default-src 'none'`) bovenop die van de app, plus `nosniff` en
    `no-store`. De naam staat percent-gecodeerd in de header (RFC 6266).
  - Een naam wordt alleen getoond, nooit als pad gebruikt: alleen het deel
    na de laatste `/` of `\`, zonder control- en formattekens (geen
    right-to-left override), en `[ ] # ^ |` worden `-` (voor `![[naam]]`
    in N5b). Bestaat hij al in de notitie, dan "naam (2).png".
  - Limieten: 20 MB per bestand, 100 per notitie, 1 GB per gebruiker (met
    de prullenbak meegeteld). De route begrenst de hele body (Starlette
    `max_body_size` per route), zodat een groot bestand niet eens gelezen
    wordt; de service controleert de rest, en na de upload nog eens met de
    notitie vergrendeld.
  - Volgorde: eerst het object, dan de rij. Mislukt de rij, dan wordt het
    object meteen verwijderd. Bij verwijderen eerst de tombstone, dan het
    object: zonder rij is het bestand onbereikbaar, ook als het verwijderen
    van het object mislukt.
  - Opruimen (N5c, migratie 028): `note_object_removals` is een wachtrij van
    keys die weg mogen. Een upload zet zijn key erin vóór het object wordt
    opgeslagen; de transactie die de rij maakt, haalt hem eruit. Triggers
    zetten de key erin zodra een bijlage een tombstone wordt of echt
    verdwijnt (cascade), dus ook bij leegmaken en opruimen van de
    prullenbak. De dagelijkse job verwijdert keys ouder dan een uur (een
    upload kan nog bezig zijn), hooguit 1000 per dag, en stopt bij een
    storagefout. Neemt de job een key van een upload die nog loopt, dan
    vindt die hem niet meer en mislukt netjes: nooit een rij zonder object.
  - Toevoegen via het ⋯-menu van de notitie: met JS wordt een gekozen
    bestand meteen verstuurd (de editor slaat eerst op), zonder JS met een
    knop. De lijst staat onder de notitie; verwijderen vraagt eerst, in een
    native popover, want er is (nog) geen prullenbak voor bestanden.
  - Een bijlage van een notitie in de prullenbak is onzichtbaar, maar telt
    mee. Audit: `notes.attachment_added`, `_read` (elke download, zoals
    ADR-0005 vraagt) en `_deleted`, met alleen het id.
- **`![[naam]]`** (N5b): een bijlage in de tekst, gezocht onder de bijlagen
  van díe notitie (hoofdletters tellen niet). Een afbeelding wordt in de
  leesweergave getoond (`<img class="embed">`, met `|tekst` als alt), een
  ander bestand wordt een link, een onbekende naam toont als ontbrekend.
  Een `[[link]]` met `!` ervoor is nooit een link naar een notitie: hij
  telt niet als link en een hernoeming herschrijft hem niet.
  - De editor toont alleen de naam (geen voorbeeld): zo haalt typen nooit
    bestanden op, en elke weergave van een bestand is een `_read` in de
    audit. Na `![[` een lijst van de bijlagen, uit de lijst onder de
    notitie; Ctrl+klik of Alt+Enter opent er een in een nieuw tabblad.
  - Een bestand plakken of slepen in de editor (N5c-2) maakt er een
    bijlage van, via dezelfde route als het menu; daarna komt `![[naam]]`
    op die plek, met de naam die de server gaf (bijv. "image (2).png"). De
    plek schuift mee met wat er intussen getypt wordt. De lijst onder de
    notitie (`#attachments`) wordt ververst zonder de pagina te herladen;
    meldingen gaan naar de statusregel van de pagina (`notes:say`), zodat
    een autosave ze niet meteen overschrijft. Geplakte tekst blijft tekst.
- **Versies** (N6a, migratie 029): de tekst van een notitie zoals die was,
  in `note_versions`, alleen op de server (niet gesynct).
  - Een opslag die de tekst wijzigt, bewaart de tekst die hij vervangt,
    hooguit één keer per tien minuten (de editor slaat elke seconde op).
    Altijd een versie vóór een linkherschrijving (N3c) en vóór terugzetten,
    zodat ook dat ongedaan kan. Een lege tekst wordt niet bewaard.
  - Alleen de tekst: een titel verandert door hernoemen, en dat herschrijft
    links elders. Terugzetten houdt dus de titel.
  - Hooguit 100 per notitie, de nieuwste. In de prullenbak onzichtbaar; bij
    definitief verwijderen gaan ze mee, want de tombstone houdt niets van
    de tekst.
  - `/notes/<id>/versions` (via "Versies" in het ⋯-menu): de lijst en het
    verschil met de tekst van nu (stdlib `difflib`, als geëscapete tekst;
    langer dan 2.000 regels wordt niet vergeleken). Terugzetten noemt de
    revisie, zoals elke wijziging: is de notitie intussen gewijzigd, dan
    gebeurt er niets. Geen script nodig. Audit: `notes.version_restored`,
    met alleen het id; bekijken wordt niet gelogd, zoals lezen.
- **Sjablonen** (N6b): de notities direct in de map "Sjablonen" op het
  hoogste niveau (hoofdletters tellen niet). Een sjabloon is een gewone
  notitie: je bewerkt het zoals elke notitie, en zijn links en tags tellen
  mee. Hernoem je de map, dan zijn het geen sjablonen meer.
  - Het rechtermuismenu van een map of van de lege ruimte biedt ze aan
    ("Uit sjabloon: …", hooguit 10). De server markeert ze in de boom
    (`data-template`), zodat de regel op één plek staat.
  - `POST /notes/new` met `template`: een nieuwe "Naamloos"-notitie met de
    tekst van het sjabloon. De server controleert dat het een eigen sjabloon
    is (anders 404).
  - Alleen `{{titel}}`, `{{datum}}` (2026-03-07) en `{{tijd}}` (09:05)
    worden vervangen, in één keer, als platte tekst: een sjabloon voert
    nooit iets uit. Datum en tijd komen uit `CLOUD_TIMEZONE` (standaard
    Europe/Amsterdam), nooit uit de klok van de client. Een ongeldige
    tijdzone stopt de app bij het starten.
- **Dagnotitie** (N6c): de knop met de kalender boven de boom opent de
  notitie van vandaag, "2026-03-07", in de map "Dagboek" op het hoogste
  niveau (hoofdletters tellen niet). De eerste keer maakt hij die, met de
  map als die er nog niet is, en met de tekst van het sjabloon
  "Dagnotitie" als dat bestaat.
  - "Vandaag" komt uit `CLOUD_TIMEZONE`, nooit uit de klok van de client.
  - `POST /notes/today`: een POST, want de eerste klik maakt iets. Alles in
    één transactie: bij een limiet wordt niets gemaakt, ook de map niet.
    Twee verzoeken tegelijk vinden via de unieke titel dezelfde notitie.
  - Een dagnotitie in de prullenbak blijft daar; vandaag krijgt een nieuwe.
  - Met JS slaat de editor eerst op, ook bij "Nieuwe notitie" ernaast.
- **Graaf** (N6d): `/notes/graph` (bij de boom, onder "Graaf") toont je
  notities als punten en de `[[links]]` ertussen als lijnen, zoals de
  leesweergave ze oplost; een link naar een ontbrekende notitie of naar
  zichzelf is geen lijn. `?note=` (in het ⋯-menu van een notitie): die
  notitie en haar directe buren.
  - Hooguit 1.000 notities, die met de meeste links (de browser rekent
    elke stap alle paren door), en hooguit 20.000 links gelezen.
  - De pagina bevat de graaf als JSON (`type="application/json"`, wordt
    niet uitgevoerd; `tojson` escapet `<`, `>` en `&`), zodat er geen extra
    endpoint nodig is. `static/notes/graph.js` tekent hem op een canvas met
    een eigen kleine force-simulatie, zonder dependency: slepen, zoomen,
    klikken opent een notitie. Kleuren zijn tokens, teruggelezen uit de
    berekende CSS van het canvas.
  - Eronder dezelfde notities en links als lijst: voor een schermlezer en
    zonder script.
- **Links in de editor** (N3b, `static/notes/editor-links.js`):
  - na `[[` een lijst van je notities. De titel alleen als de server de
    notitie daarmee vindt, anders het pad; de lijst komt uit de boom op de
    pagina;
  - een link ziet eruit als een link; Ctrl+klik (Cmd+klik) of Alt+Enter
    volgt hem. De editor slaat eerst op.
  - Waar een link heen gaat, zegt de server (`GET /notes/<id>/link?to=`),
    zodat de regel maar op één plek staat. Een ontbrekende notitie maakt
    de editor daarna met `POST /notes/new`: een GET maakt nooit iets.
- **Elke schrijvende functie in de service opent zelf een transactie.** Een
  `conn.transaction()` is alleen een savepoint als er al een transactie
  loopt. Op een verbinding zonder transactie start hij er zelf een en
  commit die aan het eind van het blok, dus vóór het audit-event. Zo blijven
  de wijziging en het audit-event één geheel, wie de functie ook aanroept.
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
