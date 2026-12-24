# ADR-0007: De notes-editor: CodeMirror 6, zonder build-stap

**Status:** aangenomen (2026-12-21)

## Context

Notes moet aanvoelen als Obsidian: een goede Markdown-editor die zelf
opslaat (ADR-0006). De eigenaar wil zo min mogelijk losse pagina's: bewerken
gebeurt op de pagina zelf. De CSP staat alleen scripts en stijlen van de
eigen site toe, en niets inline (ADR-0004).

## Besluit

- **CodeMirror 6** (MIT), van dezelfde maker als de Markdown-parser
  `@lezer/markdown`. Obsidian gebruikt het zelf ook.
  - 14 npm-pakketten, samen ongeveer 1,3 MB (290 KB gezipt).
  - `@codemirror/autocomplete` (N3b, MIT, 90 KB, 23 KB gezipt) voor de
    lijst na `[[`. Geen nieuwe pakketten eronder: het gebruikt alleen wat er
    al was.
  - `@codemirror/lang-markdown` niet: dat trekt HTML-, CSS-, JavaScript- en
    autocomplete-pakketten mee. Een wrapper van één regel rond
    `@lezer/markdown` volstaat (`editor.js`).
- **Geen build-stap.** De pakketten staan als losse ES-modules in
  `modules/notes/static/vendor/`.
  - `tools/codemirror/package-lock.json` pint de versies met hashes.
  - `make vendor-codemirror` installeert ze met `npm ci --ignore-scripts`
    (er draait dus geen pakketcode), weigert bekende kwetsbaarheden
    (`npm audit`) en maakt de imports relatief. Een import map zou een
    inline script zijn, en dat blokkeert de CSP.
  - Node is alleen nodig om bij te werken, niet om de app te draaien of te
    testen. Na een update: de diff van `vendor/` reviewen.
  - Gekozen boven bundelen met esbuild: kleinere bestanden, maar dan wordt
    Node een vaste stap in de build.
- **De editor zit in een Shadow DOM.** In een gewone pagina voegt CodeMirror
  zijn CSS toe als `<style>`-element, en dat blokkeert de CSP (getest:
  zonder opmaak). In een shadow root gebruikt hij een constructed
  stylesheet, en dat mag. Zo blijft de CSP ongewijzigd.
  - Gekozen boven een nonce per request: meer code in de middleware en
    een CSP die per request verschilt.
  - Onze CSS-klassen werken niet binnen de editor, onze CSS-variabelen wel.
    Het thema van de editor (`editor.js`) gebruikt daarom alleen tokens.
- **Zonder JavaScript blijft het een formulier.** De pagina stuurt een
  gewoon formulier mee; `editor.js` vervangt het tekstvak door de editor.
  Lezen en opslaan werken dus ook zonder script.
- **Opslaan gaat vanzelf**, een seconde na de laatste toets.
  - De titel pas bij het verlaten van het veld of Enter: een nieuwe titel
    herschrijft links in andere notities (ADR-0006), en dat één keer.
  - Naar dezelfde route als het formulier, met dezelfde CSRF-controle en
    validatie. Met `Accept: application/json` antwoordt de server met JSON
    in plaats van een redirect.
  - Eén opslag tegelijk. De volgende noemt de revisie die de vorige kreeg.
  - Een conflict (409) stopt het opslaan. De gebruiker kiest: zijn versie
    bewaren als kopie, of de opgeslagen versie laden. Er wordt nooit iets
    stil overschreven of weggegooid.
  - Weggaan met niet-opgeslagen werk: eerst opslaan (links, Ctrl+E), en
    anders vraagt de browser of je echt weg wilt.

## Gevolgen

- **De pagina's `/notes/new` en `/notes/<id>/edit` zijn weg.** "Nieuwe
  notitie" maakt meteen "Naamloos" (of "Naamloos 2", enzovoort) en opent
  die. `/notes/<id>` is de editor; `?view=read` toont de opgemaakte
  versie.
- `pip-audit` controleert deze JavaScript-pakketten niet. Dat doet `npm
  audit` bij elke `make vendor-codemirror`. Tussen updates door zie je
  nieuwe meldingen dus pas bij de volgende run.
- Er zijn nog geen geautomatiseerde tests voor `editor.js`. De serverkant
  heeft tests; de editor is in Chromium gecontroleerd met een script buiten
  de repo. Een testopzet voor JavaScript is een aparte keuze.
