# ADR-0003: Identity Provider, eerste versie

- **Status:** Geaccepteerd
- **Datum:** 2026-12-20

## Context

`docs/identity-provider.md` beschrijft een eigen IAM/IdP als alternatief voor
Authentik, in vijf fasen, dat uiteindelijk alle soorten integraties aankan
(OIDC, OAuth 2.0, SAML, SCIM, LDAP en meer). De eigenaar kiest bewust voor
zelf bouwen. Omdat de IdP het meest security-kritische deel van het systeem
is, gebruiken we voor alle protocollen en crypto volwassen libraries, en testen
we met de OpenID-conformance-suite.

## Besluiten

1. **Bouwvolgorde:** logging, foutafhandeling en audit-trail komen vóór de IdP.
   De IdP moet vanaf het begin auditgebeurtenissen vastleggen. In `CLAUDE.md`
   zijn de bouwstappen 3 en 4 daarom omgewisseld.
2. **Omvang van de eerste versie:** fase 1 en 2 van de specificatie: de
   identity core, inloggen met wachtwoord en MFA, sessies, het
   autorisatiemodel en een OIDC/OAuth-provider. Federation, SAML, SCIM, LDAP en
   de rest (fase 3 tot 5) worden later eigen bouwstappen. Het datamodel en de
   modulegrenzen laten daar ruimte voor.
3. **Plaats:** `modules/identity/` met de gewone indeling routes, service en
   repo. `core/auth.py` levert alleen het type voor de huidige gebruiker en de
   controle "inloggen verplicht"; `app.py` koppelt die aan identity. Zo blijft
   gelden dat `core` de modules niet kent.
4. **Library voor OIDC en OAuth:** Authlib (BSD-3). Authlib heeft geen
   server-integratie voor Starlette, dus die koppeling schrijven we zelf. Een
   eerste kleine verkenning stelt vast hoeveel werk dat is.
5. **Tokens:**
   - ID-tokens zijn JWT's, ondertekend met RS256.
   - Access-tokens zijn opaque en kunnen worden opgevraagd via introspection.
     JWT-access-tokens (RFC 9068) kunnen later per client worden toegevoegd.
   - Refresh-tokens zijn opaque, worden bij elk gebruik vervangen, en
     hergebruik trekt de hele tokenfamilie in.
   - De database bewaart alleen hashes van tokens.
6. **Signing keys:** PEM-bestanden buiten de database (rechten 0600, pad via de
   config, één bestand per `kid` zodat sleutels kunnen roteren). OpenBao of
   Vault is een optie voor later.
7. **Multi-tenancy:** organisaties en lidmaatschappen in de IdP, met rollen per
   organisatie. In het begin is er één organisatie, het gezin. De modules
   scopen voorlopig op gebruiker en delen, nog niet op tenant.
8. **MFA:** TOTP, passkeys (WebAuthn) en recovery-codes. Herstel via e-mail
   kan niet, want er is geen mailserver; een beheerder kan een account
   resetten.
9. **HTML:** Jinja2 met autoescape voor de pagina's om in te loggen en
   toestemming te geven.
10. **Dependencies (goedgekeurd):** argon2-cffi, Authlib, webauthn, PyOTP en
    Jinja2, plus python-multipart als Starlette dat nodig blijkt te hebben
    voor formulieren.

## Nog open

- **De issuer-URL (het domein).** Die moet ook lokaal resolven en een geldig
  certificaat hebben als internet wegvalt (ADR-0002, eis 1), bijvoorbeeld via
  split DNS.

## Gevolgen

- **Sessies:** een tabel in de database. De cookie bevat een willekeurig token
  van 256 bits, met de prefix `__Host-`, `HttpOnly`, `Secure` en
  `SameSite=Lax`; de database bewaart alleen een SHA-256-hash. Na het inloggen
  krijgt de gebruiker een nieuw sessie-id. De sessie verloopt na 24 uur
  inactiviteit en na hoogstens 30 dagen.
- **Formulieren:** een synchronizer-token tegen CSRF, naast `SameSite`.
- **Inloggen:** wachtwoorden met Argon2id (parameters volgens RFC 9106). Rate
  limiting per account en per IP, met de tellers in de database. Een mislukte
  login zegt niet of het account bestaat.
- **Testen:** de OIDC-provider wordt getest met minimaal één onafhankelijke
  client en met de OpenID-conformance-suite. We claimen geen conformiteit
  zonder die tests.

## Aanvulling (2026-12-20): Authlib in een async app, na de spike

- **Synchroon binnen async.** De server-kant van Authlib is synchroon.
  De service laadt vooraf wat Authlib nodig heeft (client, code, sessie),
  Authlib rekent alleen met die gegevens, en de service schrijft het
  resultaat daarna weg in dezelfde transactie (`oauth_server.py`,
  `oidc_service.py`). Geen threads en geen tweede database-pool.
- **Wat wij zelf afdwingen**, omdat Authlib het standaard niet doet:
  - PKCE alleen met S256, voor elke client en al bij `/authorize`
  - de URL van elk verzoek vanuit `CLOUD_PUBLIC_ORIGIN`, nooit vanuit de
    Host-header; `AUTHLIB_INSECURE_TRANSPORT` wordt nooit gezet
  - alleen hashes van codes en tokens in de database
- **Types.** Authlib heeft geen type-informatie. Er is een mypy-override voor
  `authlib.*`, en elke subklasse van een Authlib-klasse heeft één
  `type: ignore[misc]`, alleen in `oauth_server.py`. Daarbuiten lekt geen
  Authlib-type. joserfc (BSD-3, van dezelfde maker) wordt normaal gecontroleerd.
- **Terug naar de app via een pagina, niet via een 302.** `form-action 'self'`
  geldt ook voor redirects na een formulier (inloggen, toestemming). Een
  pagina met `meta refresh` start een nieuwe navigatie, zodat de CSP streng
  kan blijven.

## Aanvulling (2026-12-20): het token-endpoint (G2b)

- **Alleen OpenID Connect.** Een verzoek zonder scope `openid` krijgt
  `invalid_scope`: zonder `openid` is er geen ID-token, en een kale
  OAuth-code hebben we nergens voor nodig.
- **`sub` is `users.id`.** Simpel en stabiel. Nadelen, bewust geaccepteerd:
  een UUIDv7 verraadt wanneer het account is aangemaakt, en elke app ziet
  dezelfde waarde. De apps zijn vrijwel allemaal van onszelf.
- **`email_verified` is altijd `false`.** Er is geen mailserver die een adres
  bevestigt; ook een adres dat een beheerder invult is niet bevestigd.
- **Een code werkt één keer.** Hij wordt uit de database gehaald en verwijderd
  (`DELETE … RETURNING`) vóór elke controle, dus een poging met de verkeerde
  verifier of redirect-URI verbrandt hem. Een gebruikte of geweigerde code
  komt in de audit-trail (`identity.oauth_token_refused`).
- **Bij hergebruik van een code trekken we geen tokens in**, al raadt
  RFC 6749 §4.1.2 dat aan. PKCE met S256 is verplicht, dus een gestolen code
  alleen is waardeloos, en zonder refresh-tokens leeft een access-token maar
  10 minuten. Met refresh-tokens (G3) kijken we hier opnieuw naar.
- **Levensduur:** access-token 10 minuten, ID-token 5 minuten. Er is nog geen
  refresh-token; tot G3 vraagt een app stil opnieuw met `prompt=none`.
- **Issuer:** `CLOUD_PUBLIC_ORIGIN`. Verandert het domein (K8), dan moeten de
  apps opnieuw worden ingesteld.
- **Alleen publieke clients aan `/token`** (`none` + PKCE). Confidential
  clients met een secret komen met het clientbeheer (G4).
- **Geen CORS.** `/token` is voor apps zelf; een browser-app op een ander
  domein wordt door de origin-check geweigerd.

## Aanvulling (2026-12-20): userinfo, discovery en clients (G2b-2)

- **`/userinfo`** (GET en POST) leest het access-token alleen uit de
  `Authorization`-header. RFC 6750 staat het ook in de query of het formulier
  toe; URL's komen in logs en browsergeschiedenis, dus dat doen we niet. Elke
  weigering is dezelfde 401 met een `WWW-Authenticate`-challenge.
- **Discovery** publiceert alleen wat werkt. `request_uri_parameter_supported`
  staat expliciet op `false`, omdat de spec anders `true` aanneemt.
- **`make create-client`** registreert alleen publieke clients (PKCE, geen
  secret), tot het clientbeheer (G4). Redirect-URI's:
  - `https` met een gewone hostnaam of IP, of `http` op `127.0.0.1` of `[::1]`
    (RFC 8252 7.3; `localhost` niet, 8.3)
  - geen fragment, geen user-info, geen backslash, geen hoofdletters in host
    of scheme, geen eigen schemes (`com.example.app:`); voor mobiele apps
    (fase 3) komt dat terug
  - streng met opzet: wat een browser anders kan lezen dan wij, weigeren we
- **Bekende beperking:** de redirect-URI wordt exact vergeleken, ook de poort.
  RFC 8252 7.3 vraagt voor loopback om elke poort toe te staan; een desktop-app
  moet daarom voorlopig een vaste poort gebruiken.

## Aanvulling (2026-12-20): refresh-tokens (G3a)

- **Alleen met `offline_access`** (OIDC Core §11): de client moet die scope
  geregistreerd hebben én vragen. Apps van derden tonen het op het
  toestemmingsscherm. `make create-client` geeft hem niet standaard.
- **Levensduur:** een refresh-token vervalt na 14 dagen niet gebruiken; een
  familie (alles uit één login) eindigt na 30 dagen hoe dan ook. Een nieuw token
  leeft nooit langer dan zijn familie.
- **Rotatie:** elk gebruik geeft een nieuw refresh-token in dezelfde familie,
  met de scope van de familie; een refresh mag om minder scope vragen, nooit om
  meer. Er komt geen nieuw ID-token mee.
- **Hergebruik eindigt de familie**, streng en zonder speling (RFC 9700
  §4.14.2): een gebruikt token dat terugkomt, of een token van een andere
  client, trekt de familie en al haar access-tokens in, met een audit-event
  (`identity.oauth_refresh_reused`).
- **Een token wordt pas als gebruikt gemarkeerd als het verzoek slaagt.** De rij
  is tot de commit vergrendeld (`FOR UPDATE`), zodat twee verzoeken tegelijk
  elkaar opvolgen en het tweede als hergebruik telt. Een kapot verzoek (te
  brede scope) kost de familie dus niet.
- **Een geblokkeerde gebruiker** krijgt geen nieuwe tokens (gecontroleerd bij
  gebruik). Intrekken via `/revoke` en bij een wachtwoordreset volgt in G3b.
- **Gebruikte tokens blijven bewaard tot hun familie eindigt**, zodat hergebruik
  herkend wordt; daarna worden ze opgeruimd.

## Aanvulling (2026-12-21): intrekken (G3b)

- **`/revoke` (RFC 7009)** via Authlib's `RevocationEndpoint`; de client meldt
  zich aan met `none`. Een refresh-token intrekken beëindigt zijn familie met
  haar access-tokens; een access-token intrekken alleen dat token.
- **Het token wordt als access- én als refresh-token opgezocht**; de
  `token_type_hint` is maar een hint (RFC 7009 §2.1).
- **Een onbekend token krijgt dezelfde 200** (§2.2). Een token van een andere
  client wordt geweigerd (`invalid_grant`) en blijft geldig.
- **Overal uitloggen is ook uit alle apps.** Waar de sessies van een gebruiker
  overal eindigen, eindigen ook alle refresh-families en access-tokens:
  blokkeren, wachtwoordreset door een beheerder, zelf het wachtwoord wijzigen
  en een MFA-reset. Bij blokkeren is dat nodig, anders zouden oude tokens
  terugkomen als het account weer aan gaat.
- **Uitloggen in de browser laat app-toegang staan:** dat is de betekenis van
  `offline_access`.
- **Introspection (RFC 7662) volgt niet nu:** het is voor externe resource
  servers met een eigen secret (G4); onze modules hebben het niet nodig.

## Aanvulling (2026-12-21): clientbeheer en toegang per organisatie (G4a, G4c)

- **Apps beheren alleen platformbeheerders** (`clients.manage`), op
  `/admin/clients`. Elke wijziging vraagt opnieuw het wachtwoord, met de
  rem van het inloggen: een client bepaalt waar codes heen gaan, dus een
  gestolen sessie alleen mag geen redirect-URI toevoegen. De regels voor
  redirect-URI's zijn die van `make create-client`.
- **Wijzigen** laat de `client_id` staan en gooit openstaande codes weg; minder
  scopes beëindigt ook alle refresh-families en access-tokens van de client.
  Verwijderen ruimt alles op (`ON DELETE CASCADE`).
- **Een app is óf voor iedereen, óf voor één organisatie met een minimale rol**
  (lid < beheerder < eigenaar), en dat wordt altijd expliciet gekozen: het
  formulier en `make create-client` hebben geen standaard. Apps van vóór deze
  stap zijn voor iedereen, zoals ze werkten.
- **Gecontroleerd bij elk gebruik:** bij `/authorize` (vóór het
  toestemmingsscherm, ook voor eigen apps: `access_denied`), bij het inwisselen
  van een code, bij elke refresh en bij `/userinfo`. Wie de organisatie verlaat
  of een lagere rol krijgt, verliest de app dus binnen de levensduur van een
  access-token; de refresh-familie eindigt dan, zodat terugkomen haar niet
  terugbrengt. Weigeringen staan in de audit-trail
  (`identity.oauth_access_denied`).
- **Een organisatie met apps kan niet weg** (`ON DELETE RESTRICT`): `SET NULL`
  zou haar apps ongemerkt voor iedereen openzetten.
- **Apps blijven van het platform, niet van de organisatie:** organisatiebeheerders
  registreren geen apps (dat zou hen redirect-URI's laten kiezen). Kan later.

## Aanvulling (2026-12-21): vertrouwelijke clients (G4b)

- **Een app op een server (zoals Proxmox) krijgt naast PKCE een geheime
  sleutel.** De soort kies je bij het aanmaken en blijft daarna vast; een
  andere soort is een nieuwe client.
- **De sleutel:** 256 willekeurige bits, één keer getoond (in het antwoord op
  aanmaken of vernieuwen, `no-store`), nooit gelogd of in de audit-trail.
  Opgeslagen als SHA-256 en vergeleken in constante tijd. Het commentaar in
  migratie 013 noemt Argon2; dat is bewust niet zo: Argon2 is voor
  wachtwoorden die mensen kiezen, en zou hier elke `/token`-aanroep traag
  maken zonder iets toe te voegen.
- **Alleen `client_secret_basic`**, bij `/token` en `/revoke`.
  `client_secret_post` niet: een sleutel in de body komt makkelijker in logs,
  en de apps die we kennen sturen Basic. Een vertrouwelijke client kan nooit
  terugvallen op `none`; een openbare client die toch een Basic-header stuurt
  wordt geweigerd (één methode per verzoek, RFC 6749 §2.3). Bij een mislukte
  Basic-aanmelding volgt 401 met `WWW-Authenticate` (§5.2).
- **PKCE blijft verplicht**, ook met sleutel (RFC 9700).
- **Een nieuwe sleutel maakt de oude meteen ongeldig.** Toegekende toegang
  blijft: een sleutel alleen geeft geen tokens. `make create-client` maakt
  alleen openbare clients.

## Aanvulling (2026-12-21): apps met toegang (consentbeheer, deel 1)

- **`/account/apps`** toont elke gebruiker de apps die blijvend bij zijn account
  kunnen: een levende refresh-familie (niet ingetrokken, niet verlopen, met een
  ongebruikt token dat niet idle-verlopen is). Per app: wat ze mag, sinds
  wanneer, laatst gebruikt en op hoeveel apparaten.
- **Intrekken** beëindigt de families en access-tokens van die ene app voor die
  ene gebruiker, zonder wachtwoord: het neemt alleen toegang weg. Wie het
  account is, komt uit de sessie en staat in elke query. Niets om in te trekken
  (ook: andermans app, onbekend id) geeft hetzelfde stille antwoord; alleen
  echt intrekken komt in de audit-trail (`identity.oauth_access_withdrawn`).
- **Kortlevende toegang zonder `offline_access`** (hoogstens 10 minuten) staat
  er niet bij. Toestemming onthouden voor apps van derden is een aparte keuze
  (een nieuwe tabel) en volgt niet nu.

## Aanvulling (2026-12-21): groepen

- **Groepen horen bij één organisatie** en worden beheerd door owners en
  admins (`GROUPS_MANAGE`). Samengestelde foreign keys (`organization_id`,
  `group_id`/`user_id`) zorgen dat een groep en haar leden in dezelfde
  organisatie zitten; de database dwingt dat af, niet alleen de code.
- **Een client kan één groep eisen** (`required_group_id`, migratie 018),
  naast organisatie en minimale rol. Dat mag alleen bij een client die aan
  een organisatie gebonden is, en de groep moet van die organisatie zijn.
  De eis wordt op dezelfde plekken gecontroleerd als de rol: `/authorize`,
  code-inwisseling, refresh (de familie wordt ingetrokken) en `/userinfo`.
- **Scope `groups`** geeft een claim `groups`: de namen van de groepen van
  de gebruiker, alleen binnen de organisatie van de client (nooit groepen
  uit andere organisaties). Ook alleen toegestaan bij een client met een
  organisatie. Bedoeld voor apps zoals Proxmox (`groups-claim`).
- **Een groep die een client eist, kan niet worden verwijderd**
  (`ON DELETE RESTRICT` en een nette melding), zodat toegang nooit stil
  opengaat of dichtvalt.

## Aanvulling (2026-12-21): toestemming onthouden (consentbeheer, deel 2)

- **`oauth_consents`** (migratie 019): per gebruiker en app wat er is
  toegestaan, een jaar geldig. Alleen voor apps van derden; first-party apps
  vragen nooit toestemming.
- **`/authorize` slaat de pagina over** als de onthouden toestemming alles
  dekt wat nu gevraagd wordt; dan werkt ook `prompt=none`. Meer vragen toont
  de pagina weer, en "Toestaan" onthoudt dan precies wat getoond is
  (vervangen, nooit samengevoegd: wat de gebruiker nu niet zag, blijft niet
  hangen). `prompt=consent` toont de pagina altijd. "Weigeren" vergeet ook
  de eerdere toestemming. De audit-trail laat zien of een code op onthouden
  toestemming kwam (`remembered`).
- **Toestemming is geen toegangsregel.** De regel van de client
  (organisatie, rol, groep) wordt eerst gecontroleerd; onthouden toestemming
  komt daar nooit voorbij.
- **Vergeten** gebeurt:
  - bij intrekken op `/account/apps` (samen met de tokens, één knop per app;
    de audit noemt `consent`)
  - als een beheerder de scopes van de client inperkt
  - bij het verwijderen van de client of de gebruiker (cascade)
  - na een jaar (dagelijkse opruiming).

## Aanvulling (2026-12-21): indeling van de module in onderdelen

De module was gegroeid tot één `service.py` van 1500 regels en één `repo.py`
van 1200 regels, met vijf onderwerpen door elkaar. Ze is nu per onderwerp
ingedeeld. Elk onderdeel volgt de vorm uit CLAUDE.md
(`routes`/`service`/`repo`).

| Onderdeel        | Inhoud                                                            |
|------------------|-------------------------------------------------------------------|
| `accounts/`      | gebruikers, wachtwoorden, inloggen (ook met passkey), sessies;   |
|                  | `credentials.py`: wachtwoordcontrole met throttling               |
| `mfa/`           | TOTP, herstelcodes, passkeys beheren                              |
| `organizations/` | organisaties, leden, groepen                                      |
| `admin/`         | gebruikers- en clientbeheer door platformbeheerders               |
| `oidc/`          | OAuth/OIDC, clients, tokens, toestemming, apps met toegang        |
| `settings/`      | weergave                                                          |
| `commands/`      | `make create-admin`, `create-client`, `reset-mfa`                 |

- **Gedeeld, op het hoogste niveau:**
  - `models.py`, `errors.py` en `permissions.py`
  - `common.py`: audit, conflicten, namen en de rechtencheck voor het platform
  - `web.py`: de HTTP-hulpjes
  - `cleanup.py`: de dagelijkse opruiming
  - `routes.py`: voegt alle routes en het menu samen
- **De richting van de imports ligt vast en kent geen kringen.**
  - `accounts` roept `mfa` aan voor de tweede factor. `mfa` gebruikt
    alleen `accounts/credentials.py` (en de repo's), nooit de service van
    `accounts`.
  - Binnen identity mogen onderdelen elkaars repo lezen: het blijft één
    module. Andere modules gaan, zoals altijd, alleen via een service.
- **Gedrag is niet veranderd.** Het splitsen gebeurde met een script via
  de AST, en dezelfde 1266 tests slagen.
