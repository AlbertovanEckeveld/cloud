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

## Gevolgen

- Een nieuwe module krijgt de layout met `ui.templates_for(...)`.
- Iconen (Lucide, ISC) en de app-shell volgen in de volgende stappen, alleen
  voor wat er al bestaat.
