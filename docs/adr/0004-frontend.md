# ADR-0004: De gedeelde frontend (design system, thema)

**Status:** aangenomen (2026-12-21)

## Context

Alle modules moeten er als één product uitzien (`docs/frontend-design.md`),
met een licht, donker en systeemthema. De CSP is streng
(`default-src 'self'`, geen inline CSS of JS) en alles moet offline werken
(ADR-0002). Er is geen build-stap en er komen geen dependencies bij.

## Besluit

- **De gedeelde layout staat in core.** In `core/templates/` staat
  `base.html`, in `core/static/` staan tokens, CSS en het lettertype; ze
  worden geserveerd op `/static/core`. `core/ui.py` geeft elke module een
  `Jinja2Templates` met eerst de eigen templates en daarna die van core.
  Core kent daarbij nog steeds geen enkele module.
- **Het thema is een cookie**, `__Host-theme`, met de waarde `light`, `dark`
  of `system`.
  - De server zet het als `data-theme` op `<html>`, en CSS volgt
    `color-scheme`. Dat werkt zonder JavaScript en zonder flits van het
    verkeerde thema.
  - Alleen de drie bekende woorden komen in de HTML. Alles anders betekent
    `system`.
  - Het cookie is HttpOnly, Secure en SameSite=Lax, en is een jaar geldig.
  - De keuze geldt per browser. Per gebruiker in de database bewaren is een
    latere optie.
- **Kleuren als `light-dark(licht, donker)`**: één lijst tokens, zodat de
  twee thema's niet uit elkaar kunnen lopen. Componenten gebruiken alleen
  tokens. Een test controleert WCAG 2.2 AA voor elk paar in beide thema's.
  `light-dark()` vraagt browsers van 2024 of later; oudere browsers tonen de
  pagina's zonder kleuren, maar ze blijven bruikbaar.
- **Lettertype Inter 4.1**, zelf gehost als één variabel bestand.
  - Bron: de officiële release van github.com/rsms/inter.
  - Licentie: SIL OFL 1.1; de licentie staat ernaast.
  - `InterVariable.woff2`: sha256
    `693b77d4f32ee9b8bfc995589b5fad5e99adf2832738661f5402f9978429a8e3`.
- **De bestanden in `/static/core` zijn openbaar** en bevatten niets
  persoonlijks. Daarom zijn ze ook bereikbaar voor een beheerder die nog in
  de MFA-setup zit (`ui.ASSET_PATHS`).
- **Alleen wat er al is.** Er komen geen schermen, knoppen of menu's voor
  functies die nog niet bestaan.

- **De app-shell** zit in `core/templates/base.html` en bestaat uit een
  sidebar, een topbar met de huidige pagina en de gebruiker, en een
  skip-link.
  - Het eigen account (Beveiliging, Apps met toegang, Weergave en
    Uitloggen) zit niet in de sidebar maar in een menu onder de naam in de
    topbar. Dat menu is ook een native `popover`. Dit wijkt bewust af van
    `docs/frontend-design.md`, dat "user account access" in de sidebar
    noemt: de sidebar blijft zo voor de apps zelf.
  - Een beheerder die nog in de MFA-setup zit, ziet in dat menu alleen
    Uitloggen.
  - Pagina's buiten de app (inloggen, toestemming, de OAuth-meldingen)
    gebruiken `plain.html`, zonder menu.
  - De breedte bepaalt de vorm: vanaf 1024px de hele sidebar, vanaf 720px
    alleen iconen, daaronder een lade.
  - De lade is een native `popover`: geen script, en Escape of een klik
    ernaast sluit hem.
  - Een knop om in- en uit te klappen ontbreekt bewust: die vraagt een
    bewaarde voorkeur en JavaScript.
- **Het menu komt uit de composition root.** Elke module levert
  `NavGroup`s, `app.py` geeft ze via de app-state door en core toont ze.
  Het accountmenu komt op dezelfde manier binnen, als aparte
  `account_menu`. Er staan alleen pagina's in die bestaan. De groep Beheer is verborgen
  voor wie geen platformbeheerder is, maar dat is gemak, geen beveiliging:
  elke pagina controleert de toegang zelf. Een beheerder die nog in de
  MFA-setup zit, ziet geen menu.
- **Iconen: Lucide 1.94.0**, de licentie is ISC.
  - Gecontroleerd tegen de sha256 die GitHub voor de release publiceert.
  - Alleen de gebruikte iconen staan erin, als één sprite
    (`static/icons/icons.svg`). Bij het samenstellen zijn alleen vormen en
    hun maten overgenomen.
  - Een test borgt dat er geen script, links of event handlers in de
    sprite staan.

- **Componenten** in `static/components.css`, met een paar macro's in
  `templates/_components.html` (`alert`, `back_link`, `empty`).
  - Stijlen voor paginakop, kaart (ook een "gevarenkaart"), tegels,
    knoppen (secundair en gevaar), inline-formulieren, meldingen, lege
    toestanden, lijsten met acties, label-waardeparen, badges en tabellen.
  - Een foutmelding of waarschuwing krijgt `role="alert"`, de rest
    `role="status"`.
  - Een melding heeft altijd een icoon en woorden, nooit alleen kleur.
- **Kleuren alleen uit `tokens.css`.** Een test faalt zodra er elders een
  kleur staat, zodat geen kleur de contrastcontrole of een van de twee
  thema's overslaat. De QR-code houdt in beide thema's een witte
  achtergrond (`--qr-background`), zodat elke camera hem leest.

## Gevolgen

- Een nieuwe module krijgt de layout met `ui.templates_for(...)`.
- Een nieuwe module voegt haar menu toe in `app.py`, en een nieuw icoon aan
  de sprite.
