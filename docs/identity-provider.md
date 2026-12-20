# Technische specificatie: eigen Authentik-alternatief (IAM / IdP)

> Doel: deze specificatie gebruiken als context en implementatieopdracht voor een AI-code-assistent.
>
> Status: architectuurvoorstel / startdocument. Maak geen aannames over bestaande code, frameworks of infrastructuur: inspecteer eerst de repository en stem de implementatie af op de bestaande architectuur.

## 1. Projectdoel

Ontwikkel een eigen, modulair Identity and Access Management-platform (IAM) dat als alternatief voor Authentik kan functioneren.

Het platform moet:

- Gebruikers, organisaties, groepen, rollen en applicaties centraal beheren.
- Zelf als Identity Provider (IdP) kunnen optreden.
- Andere identity providers kunnen vertrouwen (identity federation).
- Single Sign-On (SSO) aanbieden voor interne en externe applicaties.
- Authenticatie en autorisatie gescheiden behandelen.
- Open standaarden gebruiken in plaats van zelf protocollen te ontwerpen.
- Zowel menselijke gebruikers als machine-identiteiten ondersteunen.
- Later uitbreidbaar zijn met enterprise-functionaliteit.

**Belangrijk uitgangspunt:** implementeer geen eigen varianten van OAuth, OIDC, SAML, JWT of cryptografische protocollen. Gebruik volwassen, onderhouden libraries en volg de relevante standaarden en beveiligingsrichtlijnen.

## 2. Architectuurprincipes

1. **Standards first:** OIDC en OAuth 2.0 zijn de primaire integratiestandaarden.
2. **Security by design:** beveiliging, tenant-isolatie, logging en tokenbeheer zijn onderdeel van het fundament.
3. **Modulair:** scheid identity core, authenticatie, authorization, federation, token service en provisioning logisch.
4. **API-first:** beheerfunctionaliteit moet via goed gedocumenteerde API's beschikbaar zijn.
5. **Multi-tenant-ready:** een gebruiker kan lid zijn van meerdere organisaties met verschillende rechten per organisatie.
6. **Interoperabel:** interne en externe applicaties gebruiken dezelfde gestandaardiseerde interfaces.
7. **Least privilege:** clients, gebruikers en services krijgen alleen de minimaal noodzakelijke rechten.
8. **Geen onnodige microservices:** begin desgewenst als modulaire monoliet; logische modulegrenzen zijn belangrijker dan fysieke servicegrenzen.

## 3. Standaarden en prioriteiten

### 3.1 Core standards

| Standaard | Doel | Prioriteit |
|---|---|---|
| OpenID Connect Core 1.0 | Gebruikersauthenticatie en SSO | Verplicht |
| OAuth 2.0 | Gedelegeerde autorisatie en API-toegang | Verplicht |
| OAuth 2.0 Security Best Current Practice (RFC 9700) | Beveiligingsbaseline voor OAuth | Verplicht |
| PKCE (RFC 7636) | Bescherming van authorization-code-flow | Verplicht |
| JWT / JWS | Ondertekende tokens en claims | Waar passend |
| JWKS | Publicatie van publieke verificatiesleutels | Verplicht voor JWT-ondertekening |
| WebAuthn / FIDO2 | Passkeys en phishing-resistente authenticatie | Sterk aanbevolen |

### 3.2 Interoperability en enterprise

| Standaard | Doel | Prioriteit |
|---|---|---|
| SAML 2.0 | SSO met enterprise- en legacy-applicaties | Aanbevolen |
| SCIM 2.0 | Provisioning van gebruikers en groepen | Aanbevolen |
| LDAP | Koppeling met bestaande directoryservices | Aanbevolen |
| OpenID Connect Discovery | Automatische configuratie van OIDC-clients | Verplicht |
| OAuth Token Revocation (RFC 7009) | Tokens intrekken | Verplicht |
| OAuth Token Introspection (RFC 7662) | Tokenstatus opvragen | Aanbevolen |
| OAuth Dynamic Client Registration (RFC 7591) | Clients programmatisch registreren | Optioneel, gecontroleerd aanbieden |
| OAuth Device Authorization Grant (RFC 8628) | Login op apparaten met beperkte invoer | Later |
| OAuth Token Exchange (RFC 8693) | Tokens uitwisselen tussen vertrouwde diensten | Later |
| SPIFFE / SPIRE | Workload-identiteiten voor infrastructuur | Later |
| RADIUS | Authenticatie voor netwerkapparatuur | Later |

### 3.3 Belangrijke protocolnuances

- OAuth 2.0 is een **autorisatieframework**, niet zelfstandig een gebruikersinlogprotocol. Gebruik OIDC voor login.
- Gebruik voor nieuwe interactieve applicaties de **Authorization Code Flow met PKCE (`S256`)**.
- Gebruik **Client Credentials** voor machine-to-machine-toegang zonder gebruiker.
- Gebruik **Refresh Tokens** alleen met passende beveiliging, rotatie en detectie van hergebruik.
- Gebruik geen Implicit Grant of Resource Owner Password Credentials Grant voor nieuwe integraties.
- OAuth 2.1 kan worden gevolgd, maar behandel een Internet-Draft niet als een definitieve norm waarop de implementatie moet wachten.
- LDAP is een directorytoegangsprotocol, geen SSO-protocol.
- JWT is een tokenformaat; het is niet automatisch de beste keuze voor ieder access token. Opaque tokens met introspection kunnen in sommige situaties geschikter zijn.

## 4. Intern en extern applicatiegebruik

Dezelfde centrale IdP moet zowel interne als externe integraties ondersteunen.

### 4.1 First-party applicaties

Dit zijn applicaties die door dezelfde organisatie of projectomgeving worden beheerd.

Voorbeelden: eigen dashboard, Ave Cloud, beheerportaal en eigen API's.

Aanpak:

- OIDC voor interactieve gebruikerslogin.
- Authorization Code Flow met PKCE voor browser-, mobiele en desktopclients.
- OAuth 2.0 scopes en audience-beperkingen voor API-toegang.
- Client Credentials voor backend-services.
- Centrale sessie- en logoutafhandeling.

### 4.2 Third-party applicaties

Dit zijn applicaties van andere leveranciers of organisaties die jouw IdP gebruiken.

Aanpak:

- Ondersteun OIDC als voorkeursprotocol.
- Ondersteun SAML 2.0 voor applicaties die OIDC niet ondersteunen.
- Bied beheerde clientregistratie aan.
- Laat beheerders redirect URI's, scopes, grant types en tokeninstellingen expliciet goedkeuren.
- Ondersteun consent en intrekking van toestemming.
- Maak onderscheid tussen vertrouwde first-party clients en third-party clients.

### 4.3 Externe identity providers

Het platform moet uiteindelijk ook kunnen inloggen via externe IdP's, bijvoorbeeld een andere OIDC- of SAML-provider.

Daarmee heeft het platform twee rollen:

- **Identity Provider:** jouw platform levert identiteit aan aangesloten applicaties.
- **Relying Party / Service Provider:** jouw platform vertrouwt een externe identity provider voor authenticatie.

Koppel externe identiteiten aan een lokale gebruiker op basis van een stabiele issuer- en subjectcombinatie. Koppel accounts niet uitsluitend automatisch op basis van een e-mailadres.

## 5. Aanbevolen logische modules

Begin met duidelijke modulegrenzen. Deze modules hoeven niet direct afzonderlijke microservices te zijn.

### 5.1 Identity Core

Verantwoordelijkheden:

- Gebruikersidentiteiten.
- Organisaties / tenants.
- Lidmaatschappen.
- Groepen.
- Accountstatus en lifecycle.
- Externe identity-koppelingen.

### 5.2 Authentication

Verantwoordelijkheden:

- Wachtwoordauthenticatie.
- Passkeys en WebAuthn.
- MFA (bijvoorbeeld TOTP en WebAuthn).
- Recovery- en account-herstelprocessen.
- Login policies.
- Brute-force- en credential-stuffingbescherming.

### 5.3 Authorization

Verantwoordelijkheden:

- Rollen (RBAC).
- Attribuut- en contextgebaseerde regels (ABAC).
- Groepslidmaatschappen.
- Applicatie- en API-permissies.
- OAuth scopes.
- Resource- en tenantgrenzen.

Houd authenticatie (wie ben je?) gescheiden van autorisatie (wat mag je?).

### 5.4 OAuth / OIDC Provider

Verantwoordelijkheden:

- Authorization endpoint.
- Token endpoint.
- UserInfo endpoint.
- Discovery-document.
- JWKS endpoint.
- Logout.
- Token revocation.
- Eventueel token introspection.
- Clientregistratie en consent.

### 5.5 Identity Federation

Verantwoordelijkheden:

- Externe OIDC-providers.
- SAML Identity Providers.
- SAML Service Provider-functionaliteit.
- Mapping van externe claims naar lokale identiteiten.
- Veilige accountkoppeling.

### 5.6 Provisioning en directories

Verantwoordelijkheden:

- SCIM 2.0 Users en Groups.
- LDAP-koppelingen en synchronisatie.
- Account provisioning en deprovisioning.
- Groepssynchronisatie.
- Lifecycle-events.

### 5.7 Session Management

Verantwoordelijkheden:

- Centrale SSO-sessies.
- Sessieverlenging en expiratie.
- Logout.
- Sessies intrekken.
- Overzicht van actieve sessies en apparaten.
- Eventuele OIDC Back-Channel Logout-ondersteuning.

### 5.8 Audit en beveiliging

Verantwoordelijkheden:

- Loginpogingen en authenticatiegebeurtenissen.
- Wijzigingen in rollen en rechten.
- Clientregistratie en clientwijzigingen.
- Consentverlening en -intrekking.
- Token- en sessie-intrekkingen.
- Beheeracties.
- Detectie van verdachte activiteiten.

Log nooit wachtwoorden, volledige tokens, recoverycodes of private keys.

## 6. OAuth 2.0- en OIDC-flows

Ondersteun minimaal de volgende flows:

| Flow | Gebruik | Prioriteit |
|---|---|---|
| Authorization Code + PKCE (`S256`) | Web-, mobiele en desktopapplicaties | Must-have |
| Client Credentials | Service-to-service | Must-have |
| Refresh Token | Sessies en toegang verlengen | Must-have |
| Device Authorization Grant | Apparaten met beperkte invoer | Later |
| Token Exchange | Vertrouwde serviceketens | Later |

### 6.1 Authorization Code + PKCE

Dit is de standaardflow voor interactieve gebruikerslogin.

Globale stappen:

1. De client maakt een `state`, `nonce` en PKCE `code_verifier` aan.
2. De client berekent de `code_challenge` met methode `S256`.
3. De client stuurt de gebruiker naar het authorization endpoint.
4. De gebruiker authenticeert bij de IdP.
5. De IdP stuurt de browser terug naar een vooraf geregistreerde redirect URI met een authorization code.
6. De client wisselt de code via het token endpoint in, inclusief de PKCE `code_verifier`.
7. De client valideert de ontvangen tokens volgens OIDC.
8. De client gebruikt access tokens voor de toegestane API's.

Beveiligingseisen:

- Exacte redirect URI-validatie; geen onveilige wildcards.
- PKCE `S256` verplicht.
- `state` valideren tegen CSRF.
- `nonce` valideren in het ID Token.
- Authorization codes kort laten leven en eenmalig gebruiken.
- Tokens nooit in URL-fragmenten plaatsen.
- ID Token en Access Token niet door elkaar gebruiken.
- Client secrets niet opnemen in publieke browser- of mobiele clients.

### 6.2 Client Credentials

Gebruik deze flow voor machine-to-machine-integraties.

Eisen:

- Vertrouwelijke clients.
- Sterke clientauthenticatie.
- Beperkte scopes en audiences.
- Korte tokenlevensduur.
- Geen gebruikerssessie simuleren.
- Geheimen veilig opslaan en roteren.

## 7. OIDC endpoints

Voorbeeld issuer: `https://identity.example.com`

| Endpoint | Functie |
|---|---|
| `/.well-known/openid-configuration` | OIDC Discovery |
| `/authorize` | Authorization endpoint |
| `/token` | Token endpoint |
| `/userinfo` | UserInfo endpoint |
| `/jwks.json` | Publieke ondertekeningssleutels |
| `/logout` | OIDC logout / RP-initiated logout |
| `/revoke` | OAuth token revocation |
| `/introspect` | Token introspection, indien ondersteund |
| `/register` | Dynamic Client Registration, indien ingeschakeld |

Voor SCIM:

| Endpoint | Functie |
|---|---|
| `/scim/v2/Users` | Gebruikers beheren |
| `/scim/v2/Groups` | Groepen beheren |
| `/scim/v2/ServiceProviderConfig` | SCIM-capabilities publiceren |
| `/scim/v2/Schemas` | Ondersteunde schema's publiceren |
| `/scim/v2/ResourceTypes` | Ondersteunde resource types publiceren |

Voor SAML zijn onder andere metadata-, SSO- en assertion-consumer-functionaliteit nodig. Volg de SAML 2.0-profielen en bindings die je daadwerkelijk ondersteunt.

Maak onderscheid tussen verplichte endpoints uit een standaard en optionele uitbreidingen. Publiceer in Discovery alleen capabilities die werkelijk zijn geïmplementeerd.

## 8. Datamodel: aanbevolen conceptuele entiteiten

Dit is een startpunt voor het domeinmodel, geen definitief databaseschema.

| Entiteit | Doel |
|---|---|
| `users` | Lokale gebruikersidentiteiten |
| `organizations` | Organisaties / tenants |
| `organization_memberships` | Relatie tussen gebruikers en organisaties |
| `groups` | Gebruikersgroepen |
| `group_memberships` | Lidmaatschap van groepen |
| `roles` | Rollen |
| `permissions` | Concrete permissies |
| `role_permissions` | Koppeling tussen rollen en permissies |
| `user_roles` | Directe of contextgebonden roltoewijzing |
| `applications` | Geregistreerde applicaties |
| `oauth_clients` | OAuth/OIDC-clientconfiguratie |
| `identity_providers` | Externe OIDC- en SAML-providers |
| `external_identities` | Koppeling tussen lokale en externe identiteiten |
| `credentials` | Verwijzingen en metadata van authenticatiemiddelen |
| `sessions` | Actieve gebruikerssessies |
| `consents` | Toestemming per gebruiker en client |
| `authorization_codes` | Tijdelijke authorization-codegegevens |
| `refresh_tokens` | Refresh-tokenstatus en rotatiegegevens |
| `signing_keys` | Metadata van signing keys; private keys veilig apart opslaan |
| `audit_events` | Beveiligings- en beheeractiviteiten |

### 8.1 Multi-tenancy

Ontwerp vanaf het begin voor tenant-isolatie:

- Een gebruiker kan lid zijn van meerdere organisaties.
- Rollen en groepen kunnen organisatiegebonden zijn.
- Elke query en autorisatiebeslissing moet de tenantcontext afdwingen.
- Voorkom dat een client of gebruiker gegevens van een andere tenant kan benaderen.
- Definieer expliciet welke resources globaal zijn en welke tenantgebonden zijn.

### 8.2 Applicatietypen

Maak onderscheid tussen:

- **First-party applications:** eigen applicaties.
- **Third-party applications:** applicaties van derden.
- **Service clients:** machine-to-machine-clients.

Sla per client onder andere op:

- Client ID.
- Clienttype (public/confidential).
- Toegestane redirect URI's.
- Toegestane grant types.
- Toegestane scopes.
- Toegestane audiences.
- Tokenlevensduurbeleid.
- Clientauthenticatiemethode.
- Status en eigenaar / tenant.

## 9. Authorization-model

Combineer waar nodig:

- **RBAC:** rollen bepalen welke acties iemand mag uitvoeren.
- **ABAC:** eigenschappen en context bepalen of toegang is toegestaan.
- **Groups:** gebruikers groeperen.
- **OAuth scopes:** begrenzen gedelegeerde API-toegang.
- **Audiences:** bepalen voor welke resource een token bedoeld is.

Voorbeeld:

- Een gebruiker is lid van organisatie A.
- Binnen organisatie A heeft die gebruiker de rol `organization_admin`.
- De gebruiker heeft in applicatie X lees- en schrijfrechten.
- Een serviceclient mag alleen bestanden lezen via een specifieke API.
- Dezelfde gebruiker heeft geen toegang tot organisatie B zonder lidmaatschap.

Vertrouw nooit uitsluitend op rollen of tenant-ID's die een client zelf aanlevert. Autorisatie moet server-side worden afgedwongen.

## 10. Beveiligingseisen

Behandel onderstaande punten als minimale beveiligingsbaseline.

### Tokens en cryptografie

- Gebruik onderhouden cryptografische libraries.
- Gebruik asymmetrische ondertekening voor tokens die door meerdere services worden gevalideerd.
- Ondersteun sleutelrotatie met `kid` en JWKS.
- Bewaar private signing keys in een geschikte secret store of KMS; niet als plaintext in de database.
- Valideer altijd issuer, audience, signature, expiry en relevante claims.
- Beperk access-tokenlevensduur.
- Gebruik refresh-tokenrotatie en detecteer hergebruik.
- Ondersteun intrekking van sessies en refresh tokens.
- Kies bewust tussen JWT- en opaque access tokens.

### Browser en sessies

- Gebruik HTTPS.
- Gebruik cookies met `Secure`, `HttpOnly` en een passende `SameSite`-instelling.
- Bescherm tegen CSRF, XSS, clickjacking en session fixation.
- Sla tokens niet onnodig op in browser `localStorage`.
- Beheer sessieverloop, idle timeout en absolute timeout.
- Maak sessies intrekbaar.

### Authenticatie

- Hash wachtwoorden met een geschikte password-hashingfunctie, bijvoorbeeld Argon2id, met actuele parameters.
- Gebruik geen eigen wachtwoordcryptografie.
- Voeg rate limiting en bescherming tegen brute force toe.
- Ondersteun MFA en bij voorkeur passkeys.
- Maak veilige recoveryprocessen.
- Geef bij loginfouten geen informatie prijs waarmee accounts eenvoudig kunnen worden opgespoord.

### OAuth-clientbeveiliging

- Valideer redirect URI's exact.
- Gebruik PKCE `S256`.
- Beperk scopes en audiences.
- Behandel public clients anders dan confidential clients.
- Bescherm client secrets en roteer ze.
- Vraag expliciete toestemming waar dat passend is.
- Maak token- en consent-intrekking mogelijk.

### Logging en privacy

- Log beveiligingsgebeurtenissen en beheeracties.
- Log geen wachtwoorden, volledige tokens, private keys of recoverycodes.
- Beperk toegang tot auditlogs.
- Stel bewaartermijnen vast.
- Leg vast welke persoonsgegevens in tokens en logs terechtkomen.
- Ondersteun privacyvriendelijke en minimale claims.

## 11. Ontwikkelvolgorde

Implementeer gefaseerd. Bouw eerst een klein, veilig en interoperabel fundament.

### Fase 0 — Repository en ontwerp beoordelen

Voordat code wordt aangepast:

1. Inspecteer de bestaande repository, stack, architectuur en conventies.
2. Identificeer bestaande gebruikers-, database-, API- en frontendfunctionaliteit.
3. Stel vast welke onderdelen hergebruikt kunnen worden.
4. Maak een voorstel voor modules, datamodel, migraties en teststrategie.
5. Benoem risico's en openstaande ontwerpbesluiten.
6. Begin pas met implementeren nadat de aanpak aansluit op de bestaande codebase.

### Fase 1 — Identity Core

- Users en Organizations.
- Organization memberships.
- Groups en Roles.
- Accountstatus en lifecycle.
- Wachtwoordauthenticatie.
- Sessiebeheer.
- Audit logging.
- Basisbeveiliging en tenant-isolatie.

### Fase 2 — OIDC en OAuth 2.0

- Authorization Code + PKCE.
- Client Credentials.
- Discovery-document.
- JWKS.
- ID Tokens en Access Tokens.
- UserInfo.
- Refresh Token Rotation.
- Revocation.
- Consent management.
- Client registration via beheerinterface.

### Fase 3 — Eigen applicaties en federation

- First-party en third-party clients.
- OIDC-login bij aangesloten applicaties.
- Externe OIDC Identity Providers.
- Accountkoppeling.
- SSO-sessies en logout.
- Client- en scopebeheer.

### Fase 4 — Enterprise-integraties

- SAML 2.0.
- SCIM 2.0.
- LDAP / Active Directory.
- Provisioning en deprovisioning.
- Geavanceerde RBAC en ABAC.
- Organisatiebeleid en MFA-policies.

### Fase 5 — Geavanceerde functionaliteit

- Device Authorization Grant.
- OAuth Token Exchange.
- SPIFFE / SPIRE.
- RADIUS.
- Risicogebaseerde authenticatie.
- Uitgebreide federation- en provisioningmogelijkheden.

## 12. Test- en acceptatiecriteria

Een feature is niet klaar omdat de happy path werkt. Test minimaal:

### OIDC en OAuth

- Authorization Code + PKCE werkt met `S256`.
- Ongeldige, niet-geregistreerde redirect URI's worden geweigerd.
- Ongeldige `state`, `nonce` en PKCE-verifiers worden geweigerd.
- Authorization codes zijn eenmalig en verlopen.
- ID Tokens bevatten correcte issuer, audience, subject en tijdclaims.
- JWKS publiceert de juiste publieke sleutels.
- Sleutelrotatie werkt zonder onnodige uitval.
- Refresh-tokenhergebruik wordt gedetecteerd en afgehandeld.
- Revocation maakt ingetrokken tokens of sessies volgens het gekozen ontwerp onbruikbaar.
- Clients kunnen niet buiten hun scopes en audiences handelen.

### Tenant-isolatie en autorisatie

- Een gebruiker kan geen data van een andere tenant lezen of wijzigen.
- Rollen en permissies worden server-side gecontroleerd.
- Een gebruiker kan zichzelf niet via clientinput extra rechten geven.
- Serviceclients hebben alleen hun expliciet toegekende rechten.

### Authenticatie en sessies

- Rate limiting werkt.
- MFA-beleid wordt afgedwongen.
- Wachtwoorden worden veilig gehasht.
- Logout en sessie-intrekking werken.
- Recoveryprocessen kunnen niet eenvoudig worden misbruikt.

### Interoperabiliteit

- Test met minimaal één onafhankelijke OIDC-client.
- Gebruik OpenID Foundation conformance tests waar passend.
- Test metadata en Discovery met externe tooling.
- Test SAML en SCIM later met onafhankelijke implementaties.

## 13. Officiële specificaties en documentatie

Gebruik de actuele officiële specificaties als norm. Controleer tijdens implementatie altijd de actuele versies en errata.

- [OpenID Connect Core 1.0](https://openid.net/specs/openid-connect-core-1_0.html)
- [OpenID Connect Discovery](https://openid.net/specs/openid-connect-discovery-1_0.html)
- [OpenID Foundation Certification](https://openid.net/certification/)
- [OAuth 2.0 Security Best Current Practice — RFC 9700](https://www.rfc-editor.org/rfc/rfc9700.html)
- [OAuth 2.0 Framework — RFC 6749](https://www.rfc-editor.org/rfc/rfc6749.html)
- [PKCE — RFC 7636](https://www.rfc-editor.org/rfc/rfc7636.html)
- [OAuth Token Revocation — RFC 7009](https://www.rfc-editor.org/rfc/rfc7009.html)
- [OAuth Token Introspection — RFC 7662](https://www.rfc-editor.org/rfc/rfc7662.html)
- [OAuth Device Authorization Grant — RFC 8628](https://www.rfc-editor.org/rfc/rfc8628.html)
- [OAuth Token Exchange — RFC 8693](https://www.rfc-editor.org/rfc/rfc8693.html)
- [SCIM Protocol — RFC 7644](https://www.rfc-editor.org/rfc/rfc7644.html)
- [SCIM Core Schema — RFC 7643](https://www.rfc-editor.org/rfc/rfc7643.html)
- [WebAuthn Level 3](https://www.w3.org/TR/webauthn-3/)
- [SAML 2.0 — OASIS](https://www.oasis-open.org/standard/saml/)
- [SPIFFE specifications](https://spiffe.io/docs/latest/spiffe-about/overview/)

## 14. Besluiten die vóór implementatie expliciet moeten worden genomen

De AI-code-assistent moet deze punten eerst uit de repository en projectcontext afleiden waar mogelijk, en anders als ontwerpvragen voorleggen:

1. Welke programmeertaal, backendframework en frontendstack zijn al in gebruik?
2. Welke database wordt gebruikt en hoe worden migraties beheerd?
3. Wordt het platform direct multi-tenant, of wordt multi-tenancy voorbereid voor later?
4. Welke domeinnaam en issuer-URL worden gebruikt?
5. Hoe worden signing keys en secrets beheerd?
6. Welke OIDC/OAuth-library is geschikt voor de bestaande stack en wordt actief onderhouden?
7. Welke tokenstrategie wordt gebruikt: JWT, opaque tokens of een combinatie?
8. Welke MFA-methoden zijn nodig in de eerste versie?
9. Welke onderdelen vallen binnen de eerste release en welke worden expliciet uitgesteld?

## 15. Instructies voor de AI-code-assistent

Gebruik dit document als architectuurkader, niet als toestemming om alle onderdelen in één keer te bouwen.

- Inspecteer eerst de volledige relevante codebase en bestaande conventies.
- Behoud bestaande functionaliteit en vermijd onnodige herschrijvingen.
- Stel een concreet implementatieplan op met kleine, controleerbare stappen.
- Gebruik onderhouden libraries voor protocollen, cryptografie, wachtwoordhashing en WebAuthn.
- Implementeer geen eigen OAuth/OIDC/SAML-protocolstack als een geschikte library beschikbaar is.
- Voeg tests toe voor positieve én negatieve beveiligingsscenario's.
- Voeg database-migraties, configuratievoorbeelden en documentatie toe.
- Gebruik veilige defaults; schakel onveilige flows niet stilzwijgend in.
- Maak expliciet welke standaarden volledig, gedeeltelijk of nog niet worden ondersteund.
- Claim geen protocolconformiteit zonder passende conformance- en interoperabiliteitstests.
- Lever per implementatiestap een overzicht van gewijzigde bestanden, ontwerpkeuzes, tests en resterende risico's.
- Vraag om bevestiging voordat je grote architectuurwijzigingen, destructieve migraties of onomkeerbare wijzigingen uitvoert.

**Eerste concrete opdracht:** analyseer de repository en maak een voorstel voor Fase 0 en Fase 1. Wijzig nog geen code voordat het plan, de modulegrenzen, het eerste datamodel en de beveiligingsaanpak zijn beschreven.
