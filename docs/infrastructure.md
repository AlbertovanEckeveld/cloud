# Infrastructuur (homelab)

Dit is de huidige stand van het homelab. Wijzigingen worden hier bijgewerkt.
Ga ervan uit dat alleen deze resources beschikbaar zijn: houd ontwerpen zuinig.

## Hosts

### AVE-DMZ: Proxmox VE (4 cores, 12 GB RAM)
De netwerkzone die vanaf internet bereikbaar is. Er draait hier alleen wat
publiek bereikbaar moet zijn.

- **VM `AVE-Prod-DMZ`** (1 core, 2 GB, Ubuntu)
  - NetBird-server
  - 2× Vaultwarden, achter Traefik
- **VM `AVE-Prod-homeautomation`** (2 cores, 8 GB, NixOS)
  - Home Assistant
  - NUT (UPS-monitoring)
  - NTP
  - MQTT-broker
  - Frigate (NVR)

### AVE-Cloud: Proxmox VE (16 cores, 64 GB RAM)
De hoofdhost voor de private cloud: applicatie, PostgreSQL en RustFS. (in de toekomst, nu in productie nog niet)

### AVE-AI: NixOS, bare metal (4 cores, 16 GB RAM)
Voor AI-workloads: de assistant, gezichtsherkenning en ML voor foto's. (in de toekomst, nu in productie nog niet)

### Synology NAS
Offsite back-up. (in de toekomst, nu in productie nog niet)

## Afspraken voor ontwerpen en code

- **Netwerksegmentatie:** alleen wat echt publiek moet, draait in de DMZ.
  Applicatiedata, de databases en object storage staan op AVE-Cloud en zijn
  niet direct vanaf internet bereikbaar.
- **Interne communicatie** tussen hosts loopt via NetBird (het privé-netwerk).
- **Publieke HTTP(S)** komt binnen via Traefik met TLS.
- **Back-ups** volgen 3-2-1: de mirror op AVE-Cloud, plus de offsite Synology.
  Een mirror is geen back-up.
- **ML-taken** worden van de app naar AVE-AI gestuurd (via een queue/API),
  zodat zware verwerking de webapp niet vertraagt.
- **MQTT** is de koppeling met Home Assistant en Frigate (events).
- **NixOS-hosts** worden declaratief geconfigureerd; geen handmatige wijzigingen.