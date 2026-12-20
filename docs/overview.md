# Projectoverzicht

Een self-hosted private cloud als alternatief voor Microsoft 365/Azure en
Google, voor persoonlijk gebruik en voor het gezin. Max ~20 gelijktijdige
gebruikers. Het draait volledig op eigen hardware (zie `infrastructure.md`).

## Must-have requirements

Deze eisen gelden voor elke module:

- **Offline:** de clients blijven bruikbaar zonder verbinding en synchroniseren, ook de server en alle services die daar aan gekoppeld zijn moeten blijven werken, als ik lokaal over het net werk verbinding maak.
  daarna.
- **Overzichtelijk en praktisch in gebruik:** eenvoud boven features.

## Must-have functionaliteit

- Git-repo en projectmanagement (later in fase 4 ongv.)
- Foto's en video
- Documentopslag + samenwerking (collaboration)
- Authenticatie en autorisatie van gebruikers
- Surveillance, via een koppeling met Frigate
- Notities
- Taken / productiviteit
- Gezin: chat, agenda, planning
- Wachtwoordmanager 

## Bouwstenen (bestaande software)

Deze software wordt gebruikt of gekoppeld en niet zelf geschreven:

| Onderdeel            | Software                         |
|----------------------|----------------------------------|
| Database             | PostgreSQL (gerepliceerd)        |
| Object storage (S3)  | RustFS (gerepliceerd)            |
| Privé-netwerk        | NetBird                          |
| Samenwerken in docs  | LibreOffice-gebaseerd (Collabora) |
| NVR / camera's       | Frigate                          |
| Domotica             | Home Assistant                   |
| Compute              | Proxmox VE                       |
| Reverse proxy        | Traefik                          |
| Wachtwoorden (nu)    | Vaultwarden                      |

## Architectuur in lagen

### 1. Client side
- Apparaten: telefoon, tablet, desktop/laptop
- Camera's (via Frigate)
- Apps: web, desktop (Linux en Windows), mobiel (iOS en Android)

### 2. App: Personal cloud
Modules: **Drive** (documenten), **Photos**, **Notes**, **Productivity**,
**Cam** (surveillance), **Passwords**, **Assistant** (lokale AI).

### 3. Cloud computing (cloud console)
- Applicaties hosten; automatische uitrol van VM's en applicaties
- Monitoring van VM's en apps
- Opslag en back-ups
- AI en data-analyse
- Werkplek en beveiliging: automatische configuratie en patches (NixOS)
- Storage-beheer: RustFS en Proxmox-storage, back-ups en media,
  databasebeheer

### 4. Externe services (infrastructuur)
- **Database:** gerepliceerde PostgreSQL 
- **Object storage:** gerepliceerde RustFS met buckets voor `drive` en `photos`, `etc`
- **Automatisering:** Home Assistant, gekoppeld aan Niko, Sonos en de
  automatische voederbak en meer
- **Privé-netwerk:** NetBird
- **Compute:** Proxmox

## Roadmap

### Fase 1: Personal cloud (web + desktop)
- Drive + samenwerken
- Foto's (opslag)
- Notities
- Productiviteit (basis)
- Surveillance (basis, via Frigate)

### Fase 2: Cloud console
- Beheer van de Proxmox-nodes
- Uitrol van VM's en apps, met automatische reverse proxy en SSL
- Beheer van opslag en back-ups
- Beheer van werkplekken (NixOS)

### Fase 3: Features en ondersteuning
- Prod- en dev-omgevingen, plus een plan voor het uitrollen van updates
- iOS-ondersteuning (mobiele apps)
- Integraties met externe (productiviteits)diensten
- Foto's: AI, suggesties, gezichtsherkenning
- Uitbreiding van productiviteit

Werk een fase pas uit als de vorige stabiel is. Fase 2 en 3 zijn richting,
geen specificatie: maak er geen ontwerpkeuzes voor zonder overleg.

## Open beslissingen

Nog niet besloten. Leg elke keuze vast in `docs/adr/` en werk dit lijstje bij.

- Offline-eis tegenover web-first in fase 1: welke sync-strategie (bijvoorbeeld
  local-first met conflictafhandeling) en voor welke modules?
- Wachtwoordmanager: Vaultwarden integreren (via SSO/koppeling of met api wel volledig integreren)
- Gezinschat en -agenda: zelf bouwen en koppelen CalDAV 
- Voor samenwerken in documenten Collabora Online