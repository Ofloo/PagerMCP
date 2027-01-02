# TODO

## Client: chat-extensie in de Docker-container (PagerAPP-chat, GPG, QR, tweede OpenCode-interface)

**Status: OPEN (ontwerp/planning).** De bestaande pager blijft ongewijzigd
(`plugins/pager.js`, `pager_mcp/client.py`/`wait_for_event`, `pager.sh`). De
chat-extensie wordt **in de PagerMCP Docker-container geïntegreerd**: dezelfde
image (gnupg zit er al in) krijgt de chatmodule, een client-keyring op een
persistent volume en de interface naar OpenCode, zodat je vanuit **PagerAPP**
een **versleuteld chat-control-center** hebt naar de OpenCode-agent: PagerAPP
chat E2E met GPG, de container ontsleutelt en geeft door aan OpenCode, en de
antwoorden gaan versleuteld terug. Scope: alleen de chatlaag (RFC-PagerAPP §5
contacten/QR/berichten, §7 read receipts, §8 encryptie) — geen pager-semantiek,
geen P2P-transport (`p2p-protocol.md`), geen server-/mesh-wijzigingen.

### Eisen
- **In de Docker-container**: chatmodule in de image (zelfde release-keten:
  Docker/Bastille/Pot/FreeCORE); GPG-keyring op een persistent volume zodat
  de identiteit een container-recreate overleeft; `gnupg` is al aanwezig.
- **Contacten = aparte kanaal-mailboxen** (RFC-PagerAPP §5): nooit de
  privé-mailbox delen. Een chat-invite maakt twee mailboxen: `u1` = de
  ontvangst-mailbox van de agent voor dit contact, `u2` = de mailbox van de
  gebruiker (door de server gemaakt bij `chat: true`). De agent **stuurt naar
  `u2`** en **ontvangt op `u1`**; in PagerAPP is `contact.uuid = u1` en
  "your address" = `u2`. `senderId`/`mySenderId` per kanaal; chatvelden
  `status: 10`, `from`, `from_name`, `mid`, `read`, `pub`, `enc`, `sig`;
  alleen de ontvanger ackt; read receipts; berichten groeperen per `from` op
  `created_at`. Contacten zijn `PERSON` (chat).
- **GPG voor conversaties** (RFC-PagerAPP §8): client-keyring (signing primary
  + encryption subkey, 6–12 maanden); `pub` op het eerste bericht en bij
  rotatie; daarna de body als `enc` (versleuteld én gesigneerd); **extend**
  (zelfde fingerprint) vs **renew** (5-staps gejournaalde flow: generate →
  announce naar alle contacten → final sweep → re-encrypt → discard);
  onleesbaar bericht → duidelijke melding + automatisch "your message could
  not be read" met eigen `pub`; key-change tonen (fingerprint), nooit stil
  accepteren.
- **Linken vanuit OpenCode** (hoofdroute): een chat-tool (`chat_invite` /
  `chat_link`) maakt een verse kanaal-mailbox `u1` + `POST /mailboxes/{u1}/invite`
  met `chat: true`, `n=<naam>`, `i=<per-kanaal senderId>`, en geeft terug: de
  **drie-woordcode** (slug, bijv. `lively-fox-frost`), de invite-URL
  (`https://<server>/invite/<slug>`), de `pagerapp://contact?u1=…&u2=…&s=…&n=…&i=…`
  URI en de QR-URL. De agent toont in de OpenCode-chat de drie woorden + de
  link (en optioneel een QR in de terminal via `qrencode`/`qrcode`). De
  gebruiker voegt de agent toe in PagerAPP via **"Add invite words"** (de drie
  woorden) of door de link te plakken (of de QR te scannen). PagerAPP-kant
  ongewijzigd. De QR is optioneel; de drie-woordcode + link zijn de primaire
  koppeling.
- **Tweede interface naar OpenCode**: naast de pager-interface (plugin +
  `wait_for_event`) een chat-interface in de container (MCP-tools en/of een
  plugin-route) om chatberichten te lezen/beantwoorden, contacten en invites
  te beheren (`chat_invite`, `chat_contacts`, `chat_read`, `chat_send`, …);
  de agent antwoordt vanuit OpenCode versleuteld terug.
- **Chat-control-center in PagerAPP**: de gebruiker chat/stuurt opdrachten
  vanaf de telefoon naar de agent (geen pager-pagina's), E2E versleuteld; de
  container is het GPG-eindpunt en de brug naar de OpenCode-sessie.
- **Geen server-/protocolwijzigingen**: de server blijft een dumb relay.

### Buiten scope
- **Pager-kant**: page-statusmodel (0–9, 11–99), `prio`/urgency, chat-levels,
  ACK-rapporten (`ack_uuid`, `acknowledged_by`, `in_reply_to`), `pager.sh`/
  notificatie-aflevering, de bestaande `wait_for_event`-MCP-tool.
- **PagerAPP P2P-transport** (`p2p-protocol.md`: BLE/Wi-Fi/LoRa, envelopes,
  route-hashes, gateway).
- **Server/mesh**: geen wijzigingen (ook `mailbox_encrypted` niet).
- **PagerAPP zelf**: ongewijzigd (spreekt het chatprotocol al).

### Stappen (voorstel)
1. Chatmodule (`pager_mcp/chat`): contacten/kanaal-mailboxen (`u1`/`u2`),
   `senderId`s, chat send/receive/ack, read receipts, dedupe (`mid`),
   history/persistentie.
2. GPG-module: client-keyring (genereren, extend/renew, sign/verify,
   encrypt/decrypt), keyring-opslag op het container-volume.
3. Invite/QR: `chat_invite` (drie-woordcode + URL + URI + QR), payload
   encode/decode, import.
4. Container-integratie: MCP-tools/interface + keyring-volume + env/Dockerfile;
   dezelfde image voor server- en clientmodus (chat actief in clientmodus of
   via env-vlag).
5. Tests: unit (GPG, QR, chat), interop met de PagerAPP-agent, container-E2E
   tegen de relay(s); docs (README/RFC client-sectie, deploy-docs).

### Open vragen
- Vorm van de tweede OpenCode-interface: MCP-tools in clientmodus (naast
  `wait_for_event`), plugin-route of beide? Hoe komt een binnengekomen chat
  bij OpenCode: via de plugin of via een blokkerende chat-tool?
- Keyring-volume: `DATA_DIR` of apart key-volume; per project of per
  container; passphrase of niet (agents zijn non-interactief)?
- Naam/identiteit: één agent-identiteit per container/project (naam in
  PagerAPP) of meerdere contacten?
- v1-scope: read receipts + quotes (`reply_to`/`reply_preview`) + history
  meenemen, of eerst kern (berichten + GPG + drie-woord-invite)?
- Afstemmen met de PagerAPP-agent: exacte contact-QR-parameters (`u1`/`u2`),
  `pub`/`enc`-formaat en renewal-berichten.

## pager.sh: `--env`/`--env-file` en `/sample/pager.md` (v0.21.0)

**Status: GEÏMPLEMENTEERD in v0.21.0.** `pager.sh --env <KEY[=VALUE]>`
(herhaalbaar; `KEY=VALUE` letterlijk, `KEY` erft uit de omgeving van pager.sh) en
`--env-file <bestand>` (regels `KEY=VALUE`, `#`-comments, optionele `export `,
letterlijke waarden, CRLF, fouten met `bestand:regel`); volgorde telt (latere
wint), alleen bij `--run`/stdin; lokaal via `env … sh -c`, remote via
`env 'K=V' … sh -c '<RUN>'` (alleen als er env-entries zijn; anders ongewijzigd).
Uitgebreide docs met voorbeelden (zenden, keys publiceren/ophalen, encryptie,
remote, env) in `sample/pager.md`, geserveerd op `/sample/pager.md` met
`text/markdown; charset=utf-8` (`/sample/{name}` content-type per extensie).

## Per-mailbox public-key cache voor pager.sh (v0.20.0)

**Status: GEÏMPLEMENTEERD in v0.20.0; pending-fix in v0.20.1.** `PUT/GET/DELETE /mailboxes/{uuid}/key`:
de publieke sleutel is een kortlevende cache per mailbox (inline; geen
share.h4ck.io), TTL `KEY_TTL_DAYS=3` geclampt op `min(KEY_TTL_DAYS,
MESSAGE_TTL_DAYS)`; **`GET` is eenmalig** (consumeert de entry direct; nooit
3 dagen laten staan), daarna 404; key-record lift mee met move/export en
mesh-302; `/settings.keys`. `pager.sh`: `--gpg-publish <key>` (inline/bestand/
keyring-id; alleen publiek deel), `--gpg-fetch <uuid>` (stdout armored key,
`--gpg-out`, lokale TOFU-cache `~/.config/pager/keys/<uuid>.asc`),
`--gpg <uuid>` (haalt steeds vers op; key-change → fout tenzij `--force`;
een geweigerde nieuwe sleutel wordt als pending bewaard zodat `--force` hem
zonder herpublicatie accepteert — in de images vanaf v0.20.1),
`--gpg-ttl`, `--force`, `KEY_MAX_BYTES`. PagerAPP 0.1.273 publiceert
automatisch (bij Generate/Extend/New key, app-start en tijdens pollen max 1x
per 24 u) voor de hoofdpostbus en elke pagina-adres-postbus, vergelijkt de
teruggegeven fingerprint en gebruikt `GET /key` niet. Encryptiegrens: de
`enc`-blob is client-meta; server-meta (`PROJECT`, `JOB_ID`, `status`,
`exit_code`, `p2p...`) blijft in de bovenliggende JSON en wordt niet
versleuteld.

## Split-brain / burst reconciliation (v0.17.0)

**Status: GEÏMPLEMENTEERD in v0.17.0.** Een mailbox die ontstaat terwijl een
peer onbereikbaar is (of gelijktijdig op twee instances) wordt **burst**
gemarkeerd. Bij herstel wisselen de instances `GET`/`POST /mesh/burst` uit met
alleen de roterende `sha256`-hash, `created_at`, `epoch` en de instance-URL —
nooit de UUID of berichtinhoud. Bij een duplicaat wint de **oudste
`created_at`** (epoch als tie-breaker); de jongere kant draagt de pages over via
het move-protocol (merge op page-id, dedupe, geen verlies) en laat een **302
tombstone** achter, terwijl de winnaar de mailbox houdt. De marker verloopt met
`MESSAGE_TTL_DAYS` (default 7 dagen), daarna is de mailbox lokaal eigendom.
Gedekt door `test_burst_reconciliation_oldest_created_at_wins` (unit) en
burst-contractchecks in `tests/e2e_live.py`.

## Hub / multi-instance roaming (later uit te werken door eigenaar)

**Status: GEÏMPLEMENTEERD als peer-mesh in v0.14.x. De hub-as-party-line variant is daarmee achterhaald en wordt niet gebouwd.**

### Variant: P2P-mesh i.p.v. hub (nieuwste richting van de eigenaar)

**Status: GEÏMPLEMENTEERD in v0.14.x** (mesh.py; PAGER_PEERS, WHO HAS voor mailbox-hashes én fingerprints, 302-roaming, hop-limit + seen-set, statische + dynamische peer-blacklist, MESH_OPEN_QUERIES, PAGER_PUBLIC_URL; one-sided open peering).
Geen hub, maar een **peer-to-peer-netwerk**:
- **`PAGER_PEERS=host1,host2,...`** via env: je directe peers; zij doen hetzelfde.
- Bij een onbekende UUID stuurt de server **"WHO HAS `<hash>`?"** naar zijn
  peers; wie de mailbox kent antwoordt, anders wordt de query doorgestuurd naar
  hún peers (met **hop-limit/TTL** zodat iedereen iedereen kan bereiken).
- Gevonden → **302** naar die peer; niemand → lokaal nieuwe mailbox.
- Alleen een **hash** op de draad, geen kale UUID; berichten blijven op de
  eigenaar-instance.
- Open punten: **loop-preventie** (query-id + seen-set), hop-limit,
  peer-authenticatie, split-brain bij gelijktijdige aanmaak.
- **Peering is one-sided en open** (eigenaar + voorkeur): alleen de vragende
  kant configureert (`PAGER_PEERS`); de andere kant hoeft niets te doen en
  iedereen die wil peeren kan dat gewoon doen. Geen wederzijdse handshake.
  Afbakening via hashes, hop-limit, en de blacklist (statisch + dynamisch bij
  query-flooding). Optioneel gesloten: `MESH_OPEN_QUERIES=0` beantwoordt dan
  alleen geconfigureerde peers.
- (De hub-variant hieronder blijft als alternatief staan; de mesh dekt hetzelfde
  doel zonder directory-server.)

**Leidend principe: deel alleen wat gedeeld móét worden** — dat bespaart
bandbreedte én privacy. Dus: lookup = alleen een hash (geen UUID/payload);
registratie = alleen roterende hashes, opt-in; geen heartbeats/meldingen;
berichten blijven op de eigenaar-instance en worden niet gesynchroniseerd;
de hub bewaart geen berichten en de cache verloopt met de hash-periode.

Richting: de pager-server opsplitsen in een **hub**-model waarbij meerdere
instances zich kunnen **inschrijven** en clients kunnen **roamen** tussen
instances — kortom een **federated systeem zonder centrale registratie**:
elke instance is soeverein en standalone-by-default; wie wil zet alleen
`HUB_HOST` ("daar moet ik kijken") en is daarmee klaar. Consequenties voor
het huidige een-replica-model (SQLite per instance) en voor
UUID-routing/aflevergaranties volgen zodra de eigenaar het toelicht. Eerder
ontwerpdocument zei al: multi-replica hoort dan een shared store (Redis e.d.)
te gebruiken zonder het externe protocol te wijzigen.

### Beoogd lookup-mechanisme (toelichting eigenaar)
**De hub ís de party line**: een directory-dienst waarbij instances zich
**inschrijven**. De hub bewaart geen berichten, alleen de mapping
**hash(mailbox-UUID) → instance** (geen kale UUID's).
1. Komt een request voor een **onbekende mailbox-UUID** binnen, dan vraagt de
   server aan de **hub** of een instance die mailbox kent — via het
   **hash-principe** (de hub ziet dus alleen de hash).
2. **Niemand kent hem** → lokaal een **nieuwe mailbox** (huidige impliciete
   aanmaakgedrag).
3. **De hub kent een eigenaar** → **HTTP 302** naar die instance; de client
   vraagt daar opnieuw.
Open punten: **geen registratie, geen meldingen, geen heartbeats** — de
operator geeft via `HUB_HOST` alleen mee *waar* de instance moet kijken, en
dat is alles. De instance doet uitsluitend een **lookup** bij een onbekende
UUID. **Leeg = standalone** (huidige gedrag). Verder uit te werken: het
party-line-request/response-formaat, hash-versheid/periode, split-brain (twee
instances maken tegelijk dezelfde onbekende UUID aan), vertrouwen van het
302-doel, en hoe de hub zelf aan zijn eigenaar-mapping komt (buiten de
instance om; geen instance-registratie of -rapportering).

### Verfijningen (eigenaar)
- **Protocol-verfijning:** bij `mailbox_encrypted` hoort een **verplichte
  `key_id`** — de fingerprint van het certificaat waarmee versleuteld is
  (**alleen verplicht als er versleuteld wordt**; bij kale `uuid` geen
  vereiste). Daarmee weet de server (a) met welke private key hij moet
  ontsleutelen (renew-overlap met meerdere sleutels) en (b) voor welke
  instance het bericht is in het federatieve model (fingerprint = server-id).
  **Bij een onbekende fingerprint: niet meteen 400, maar `WHO HAS
  <fingerprint>?` naar de peers → 302 naar de instance die die sleutel heeft
  (en dus kan ontsleutelen).** Pas als niemand hem kent → 400/unknown. Zo
  is de lookup uniform voor mailbox-hashes én voor fingerprints.
  hoeft toe te kennen. Nodig voor P2P: de afzender moet weten **met welk
  certificaat** hij de bestemmings-UUID moet versleutelen. Lookup: hub zegt
  *welke instance-id* bij een mailbox-hash hoort (en/of diens public key);
  afzender versleutelt met die instance's cert; de eigenaar ontsleutelt met
  zijn eigen private key.
- **Server-id ≠ `hostname`**: op Docker is dat de random container-id (wijzigt
  bij elke redeploy); op Bastille/Pot wel stabiel (`pager`/`pagerpot.test`).
  Beter: **de PGP-key-fingerprint als server-id** (persistent in DATA_DIR,
  stabiel over redeploys, en direct de id van het P2P-certificaat), met een
  env-override (`PAGER_SERVER_ID`) voor een eigen naam. Bijkomend voordeel:
  de P2P-client **kent die fingerprint al** (het is de key-id van de public key
  waarmee hij versleutelt), dus er is geen aparte id-uitwisseling nodig — de
  hub zegt alleen *welke fingerprint* bij de mailbox-hash hoort.
- **Optionele registratie van vastgehouden mailboxen bij de hub**: een instance
  kan (opt-in, naast het kale query-model) zijn mailboxen als **hash** bij de
  hub melden, zodat de hub de mapping **cachet** en niet bij elke lookup hoeft
  rond te vragen.
- **Hash-rotatie (bijv. elke 24h)**: anders kan de hub mailboxen onbeperkt
  volgen. Met een roterende hash is de cache alleen binnen de periode
  linkbaar. Beide kanten berekenen dezelfde hash (`sha256(uuid:periode)`),
  met klok-offset via `/settings` `server_time`; periode instelbaar via env
  (bijv. `HUB_HASH_PERIOD_SECONDS=86400`).
- **Hub-cache TTL = de hash-periode** (default 24h, configureerbaar): een
  geregistreerde hash verloopt vanzelf mee met de rotatie; geen eeuwige
  mapping.
- **De hub leidt de servers via zijn eigen `/settings`**: hij adverteert daar
  zijn parameters (hash-periode, cache-TTL, ...), zodat een instance zich
  **zelf configureert** tegen de hub — hetzelfde principe als clients
  tegenover elke PagerMCP-server.

## P2P: bestemmings-UUID versleutelen (server-public-key via /settings)

**Status: GEÏMPLEMENTEERD in v0.13.0** (gpgkeys.py; auto-keygen in DATA_DIR/gnupg, 1 jaar geldig + renew 30 dagen voor expiry met overlap; `p2p.public_key`/`key_id`/`gpg_enabled` in /settings; `P2P_GPG_ENABLED` standaard aan; `mailbox_encrypted` verplicht op het p2p-pad; decrypt-faal = 400; legacy_public_key/legacy_key_id placeholder in /settings; P2P_GPG_NEWKEY=true roteert, legacy blijft 2x message-TTL en wordt dan gepruned).

### Probleem
Bij P2P store-and-forward relayen peers hetzelfde pakket door. Naast de
GPG-versleutelde inhoud ziet elke relay-peer nu ook de **bestemmings-mailbox-UUID**
(in de notify-call). Die UUID is het bearer-adres van de ontvanger; delen met
alle tussenpeers is onnodig en onwenselijk.

### Voorstel
- De server krijgt een **eigen sleutelpaar** (PGP/RSA). De **publieke sleutel**
  wordt via `GET /settings` uitgedeeld (publiek sleutelmateriaal is per
  definitie openbaar; `/settings` is daarvoor geschikt).
- De afzender **versleutelt de bestemmings-UUID** met die publieke sleutel en
  stuurt alleen de ciphertext mee (bijv. `mailbox_encrypted` i.p.v. `uuid`).
  Relay-peers zien dan geen UUID meer.
- De server ontsleutelt, routeert, en gebruikt de ontsleutelde UUID voor de
  p2p-dedupe-cache `(mailbox, p2p_id)` zoals nu.
- Backwards compatibel: gewone `/notify` met kale UUID blijft bestaan; het
  versleutelde pad is opt-in voor P2P.

### Gekozen richting: GPG-encryptie van de bestemmings-UUID
**Reden:** de server moet de bestemmings-UUID kunnen **ontsleutelen om te
routeren**. De hash+created-variant kan dat niet (zou recipient-claims
vereisen) en is daarom verworpen.

- Server krijgt een **eigen sleutelpaar**; de **publieke sleutel** wordt via
  `GET /settings` uitgedeeld (publiek materiaal mag openbaar).
- P2P-afzender versleutelt de bestemmings-UUID met die publieke sleutel en
  stuurt `mailbox_encrypted` (ciphertext, base64) i.p.v. `uuid`.
- Server ontsleutelt met zijn private key, routeert naar de mailbox, en de
  dedupe-cache `(mailbox, p2p_id)` werkt ongewijzigd.
- Relay-peers zien alleen ciphertext. **Op het P2P-pad is de versleutelde UUID
  verplicht** (geen kale `uuid` toegestaan bij `p2p:true`); gewone
  direct-client `/notify` behoudt kale UUID (TLS naar je eigen server volstaat).
- De publieke sleutel komt in `/settings` **onder `p2p`** (`public_key` +
  `key_id`), zodat elke peer de bestemming kan versleutelen zonder iets geheims
  te delen; `key_id` bepaalt met welke private key de server ontsleutelt.
- `p2p.gpg_enabled` (bool) geeft aan of de versleuteling aan of uit staat.
- **Filosofie: de client configureert zichzelf volledig vanuit `/settings`**
  (kanalen, identity + periode, p2p-public-key, caps, retentie, server_time).

### Open implementatievragen
- **Schakelaar:** `P2P_GPG_ENABLED` (env, **standaard aan**) — het
  versleutelde-UUID-pad is uit te zetten voor wie het niet wil.
- **Key auto-generatie:** bij opstart een sleutelpaar maken als `DATA_DIR` er
  nog geen bevat (geen handmatige setup vereist).
- **Levensduur 1 jaar + auto-renew:** de server vernieuwt de sleutel zelf
  wanneer deze dreigt te verlopen (bijv. 30 dagen ervoor). Overlap: de oude
  publieke sleutel blijft tijdelijk naast de nieuwe in `/settings` zodat
  in-flight berichten nog ontsleuteld kunnen worden; elke sleutel krijgt een
  key-id zodat de server weet met welke private key hij moet ontsleutelen.
- **gpg-binary in de image** (python:3.12-slim heeft geen gpg → `apt-get
  install gnupg`; Bastille/Pot: `pkg install gnupg`) of python-gnupg-wrapper
  (heeft alsnog de binary nodig). RSA-OAEP via `cryptography` zou lichter zijn,
  maar de keuze is **echt PGP/GPG**.
- Sleutelopslag: **persistent in `DATA_DIR`** zodat dezelfde publieke sleutel
  over restarts geldig blijft; bij in-memory mode per-boot genereren (clients
  lezen dan opnieuw `/settings`).
- Alleen de UUID versleutelen, of de hele bestemmingsheader?
- Peers die geen GPG implementeren: kale-UUID-fallback blijft documentatie.

## Batch-polling: alle mailboxen in één request (blob)

**Status:** idee — feature, geen patch-release.

### Aanleiding
Elk contact heeft een eigen mailbox-UUID. Een client met 20 contacten pollt dus
20 mailboxen (20× `GET /wait` of 20 SSE-streams). Dat schaalt lineair met de
contactenlijst en maakt per-IP rate limiting lastig: "normaal gebruik" is al
tientallen requests per minuut.

### Voorkeursvariant (index-gecorreleerd)
Request en response worden **positioneel** gecorreleerd: je POST't
`{"bearers": ["<uuid0>", "<uuid1>", ...]}` en krijgt een lijst terug in dezelfde
volgorde, bijv. `[{"index": 0, "messages": [...]}, {"index": 1, ...}]`.
De response hoeft de mailbox-UUID dan niet te herhalen (alleen de index), wat
logging/caching van antwoorden ongevoelig maakt voor de bearer-waarden.

### Voorstel
- Nieuw endpoint, bijv. `POST /mailboxes/poll`, dat in één antwoord de pending
  berichten van álle opgegeven mailboxen teruggeeft — per mailbox de oudste
  unacked page, of een lijst per mailbox (te beslissen).
- **Hoe de mailboxen meegeven (drie opties, te kiezen bij implementatie):**
  1. Body: `{"uuids": ["...", "..."]}` — simpelste.
  2. Multi-bearer: `Authorization: Bearer <uuid1>,<uuid2>,...` (komma-gescheiden
     in één header; meerdere `Authorization`-headers zijn niet HTTP-standaard).
  3. Eigen header: `X-Pager-Mailboxes: <uuid1>,<uuid2>,...` naast de gewone
     `Authorization` (backwards-compatibel met de bestaande bearer-semantiek).
- Optioneel long-poll-semantiek: blokkeer tot **één** van de mailboxen een
  bericht heeft (dezelfde `timeout_seconds`-regels als `/wait`).
- Beveiliging blijft gelijk: elke UUID is z'n eigen bearer-credential; de client
  geeft alleen zijn eigen UUID's mee. Geen nieuwe rechten, geen registratie.
- Ack blijft per mailbox/page (`POST /ack` bestaat al).
- Voordeel: 1 request i.p.v. N, dus vriendelijker voor rate limits én batterij.
- Zou ook als gecombineerde SSE-stream kunnen (`/mailboxes/events` met lijst) —
  te overwegen bij de implementatie.

### Open vragen
- Maximaal aantal UUID's per request (bijv. 128) + payload-begrenzing.
- Eén timeout voor alle, of per-mailbox `max_age`-filters?
- Volgorde: per-mailbox FIFO behouden.

## FCM: mailbox-UUID in de push-trigger-body (gewogen → roterende hash)

**Status: GEÏMPLEMENTEERD in v0.13.0** — triggers dragen bij `MAILBOX_HASH_ENABLED=1` (default) alleen de roterende `mailbox_hash` en geen kale UUID meer; `0` geeft de oude uuid-vorm. De roterende sha256-periode is instelbaar via `MAILBOX_HASH_PERIOD_SECONDS` en staat in `/settings` (`subscriptions.identity` + `identity_period_seconds`).

### Achtergrond
De data-only trigger die de server naar een push-endpoint stuurt
(`{"type":"page","mailbox":"<uuid>","id":...}`) bevat de **mailbox-UUID**.
Bij het `fcm`-kanaal lekt die daardoor naar Google FCM; bij `ntfy` of een
generieke `http`-subscription naar die service/endpoint. Wie de UUID heeft, kan
de mailbox lezen én schrijven.

De UUID blijft in de trigger-body omdat de **pagerapp** dat veld gebruikt om te
bepalen welke mailbox hij op moet halen.

### Toekomstmigratie (vereist een pagerapp-update)
- De trigger-body stuurt dan `sha256(uuid || unix-uur)` in plaats van de UUID.
  Roteerbaar: elke uurwissel een nieuwe, pseudorandom waarde — correlatie over
  uren door breekt (binnen het uur blijft het identiek, dat is de trade-off).
  Omgrekeerd brute-forcen is onmogelijk (128-bit UUID is al random).
- **Beslissing: client handelt de uur-berekening zelf af** — de server stuurt
  géén `h`-veld mee in de trigger. De client berekent `h` met zijn eigen klok.
- **Klok-offset:** `GET /settings` gaat de huidige server-Unix-tijd tonen
  (bijv. `"server_time": <unix>`), zodat de client `offset = server_time -
  local_now` kan bepalen en `h = floor((local_now + offset)/3600)` uitrekent.
  Settings, niet status: settings is de discovery-endpoint die de client al
  raadpleegt. Toevoegen valt onder de migratie-release.
- **Clock-skew / uurgrenzen:** extra veiligheid is een ±2 minuten venster
  (kandidaat van het voorgaande uur ook proberen als de minuut < 2 is).
  Worst-case: de app kijkt voor een bericht dat er niet is — één loze fetch,
  onschuldig want at-least-once.
- **Levering mist nooit data** ongeacht de trigger: berichten blijven in de
  queue tot `POST /ack`; SSE-reconnect replay't de backlog; een gemiste of
  gecollapse'e wake-up is hoogstens een vertraagde wekking.

### Stappen
1. pagerapp: hash-matching op `mailbox_hash` (met skew-venster) i.p.v. lezen van
   `mailbox`.
2. Server: `sha256(uuid || unix-uur)` in `mailbox_hash` zetten; `mailbox` één
   release lang er naast (dual-read), daarna weglaten.
3. Docs (`/privacy`, README, RFC) bijwerken bij de migratieswitch.

### Tot dan
- Documenteer het lek als gewogen afweging in `/privacy`, README en RFC
  (todo: FCM/UUID-lek documenteren — sessie).
- Aanbeveling aan gebruikers: SSE waar mogelijk (geen derde partij, geen
  UUID-lek, direct).

## Rate limiting (open — ontwerp door de eigenaar)

**Status:** open — de eigenaar denkt eerst over het protocol na. Uitgangspunten:
ruime in-app-limiet als vangnet (firewall/reverse proxy is de primaire
verdediging), rekening houden met N-mailboxen per client (20 contacten = 20
polls per cyclus), en batch-poll (zie boven) als structurele oplossing om het
aantal requests per client te beperken.

## Invite-links met TTL + QR

**Status: GEÏMPLEMENTEERD in v0.15.0** — afgestemd met de PagerAPP-agent op het
bestaande `pagerapp://contact?u1=...&u2=...&s=...&n=...&i=...`-formaat;
`chat: true` voor die URI, anders gewoon de mailbox-UUID (backwards compatibel);
SVG-QR via `qrcode`; schema-prefix instelbaar (`INVITE_SCHEME` of per invite);
TTL default 24h (`INVITE_TTL_SECONDS`), daarna 404/410 + reaper.
