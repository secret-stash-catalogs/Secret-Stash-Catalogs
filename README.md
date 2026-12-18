# Internet Archive PKG scanner

`archive_org_ps4.py` zoekt PS4-pakketten op Archive.org, leest uit elke PKG de metadata en bouwt daaruit `Internet-Archive.json`. De catalogus bevat alleen wat de pakketten zelf zeggen: titel-ID, soort (game, update of add-on), versie, `min_fw`, content-ID, naam en cover. `archive-org/packages.json` is de bron. Na elke opslag bouwt de scanner de catalogus daaruit opnieuw op, valideert hem met de registry-validator en vervangt hem pas daarna.

## Wat de scanner leest

- **Zoekresultaten:** items die passen bij de zoekopdracht (`--query`), in volgorde van identifier. De zoekindex werkt op itemniveau, dus een PKG in een item zonder herkenbare PlayStation-metadata valt erbuiten. Met `--item` scan je zo'n item direct.
- **De oude catalogus:** `archive-org/seeds.json` bevat alle Archive.org-links uit de catalogus van vóór de herbouw (13 december 2026). De scanner leest die bestanden eerst, ook als de zoekopdracht hun item niet vindt.
- **Bekende items:** items waarvan al bestanden zijn gelezen, zodat nieuwe bestanden daarin ook gevonden worden.
- **Losse PKG's:** met bytebereiken. Het eerste verzoek haalt 16 KB op (header en entrytabel), daarna volgen `PARAM.SFO`, `changeinfo.xml` en het icoon.
- **PKG's in ZIP en RAR:** Archive.org toont de inhoud van zo'n archief en levert elk bestand daarin los aan, maar zonder bytebereiken. De scanner leest daarom alleen het begin van die stream (hooguit 4 MB). In de catalogus komt de directe link naar de PKG in het archief, zoals `…/archief.zip/map%2Fpakket.pkg`. Of de PS4 en Secret Stash zo'n download zonder bytebereiken goed afhandelen, is nog niet op een console getest. 7z-archieven toont Archive.org niet; die blijven buiten de catalogus.

## Wat in de catalogus komt

- Kopieën van hetzelfde pakket (zelfde titel, soort, content-ID, versie en grootte) worden één vermelding met een bron per kopie, tot 10 bronnen. Publieke kopieën staan vóór kopieën die IA-S3-sleutels vragen.
- De nieuwste game bepaalt de naam, het type, de content-ID en de cover van een titel.
- Thema's (PKG's met een IRO-tag) komen er niet in, en hun licentiepakketten ("FIX Permanent Theme") ook niet. Zo'n licentie heeft de content-ID van het thema zonder IRO-tag en zou anders een add-on van een willekeurige game lijken.
- Een titel is een app (`info.type: "app"`) als de nieuwste game een app-categorie in `PARAM.SFO` heeft (`gde`, `gdc`, `gdk`, `gdn`: videodiensten, mediaspelers en veel homebrew-tools). Homebrew noemt zichzelf soms ten onrechte game of app; `archive-org/types.json` corrigeert dat per title-ID met de lijsten `app` en `game`.
- Een bestand dat blijft mislukken (time-out of HTTP 5xx) krijgt het resultaat `failed` met een teller. Na 3 mislukte scans geeft de scanner het op. Dat gebeurt vooral bij PKG's diep in grote RAR's en in RAR's met meerdere delen (`.part1.rar`): die kan Archive.org niet op tijd uitpakken (HTTP 504 na ruim 2 minuten).
- Bestanden die HTTP 401, 403, 404 of 410 geven, krijgen in `packages.json` het resultaat `unavailable` en komen niet in de catalogus. Een weigering zonder sleutels wordt later met sleutels opnieuw geprobeerd. Bestanden uit de oude catalogus die niet meer bestaan, krijgen `missing`.
- `backport: true` staat er alleen bij een expliciete vermelding in de bestandsnaam of `changeinfo.xml`. Een lagere firmware in `PUBTOOLINFO.sdk_ver` dan in `SYSTEM_VER` komt ook bij gewone retailpakketten voor en staat daarom alleen als `sdk_below_system_ver` in `packages.json`. Backporters noemen de doelfirmware vaak in `changeinfo.xml` ("5.05 backported by …", "Backport 5.05/6.72/9.00 by …"); die versies staan als `backport_targets` in `packages.json`.
- `min_fw` volgt bij een gewoon pakket `SYSTEM_VER` en valt terug op de SDK-versie. Bij een backport is het de laagste van de twee, omdat een backport soms alleen de SDK-versie verlaagt.
- De catalogus blijft binnen de limieten van de registry: 20.000 titels, 20 games, 200 updates en 500 add-ons per titel, 10 bronnen per pakket en 20 MiB. Wat erbuiten valt, krijgt de status `catalog-limit`.

`packages.json` bewaart per gelezen bestand de PKG-header, de `PARAM.SFO`-velden, hashes uit Archive.org, het leesresultaat (`result`) en de plaats in de catalogus (`status`). De scanner gebruikt voor covers en achtergronden dezelfde instellingen als Secret Stash en de registry. Hij maakt een JPEG op kwaliteit 85 met 4:4:4, behoudt de resolutie en vult transparantie met zwart. Alleen als de JPEG kleiner is, komt die in `archive-org/images/`. Anders bewaart de scanner de originele PNG in `archive-org/images/png/`. Identieke afbeeldingen delen één bestand. Achtergronden (`pic1.png`, 1 tot 8 MB per stuk) slaat de scanner alleen op met `--backgrounds`, omdat ze het inlezen vele malen trager maken en de catalogus ze nog niet gebruikt. `--backfill-backgrounds` haalt ze achteraf los op voor gecatalogiseerde games (en voor titels zonder game: hun update) en zet ze bij `images.background` in `packages.json`. Een pakket zonder achtergrond krijgt `background_checked: true` en wordt niet opnieuw geprobeerd. Met `--loop` gaat de inhaalronde door tot alles is geprobeerd.

```sh
python3 -B archive_org_ps4.py --backfill-backgrounds --loop --max-packages 500
```

## Lokaal draaien

Python 3.11 of hoger en Node.js zijn nodig.

```sh
python3 -B archive_org_ps4.py --loop --max-packages 500
python3 -B archive_org_ps4.py --item ps4_media_apps
python3 -B archive_org_ps4.py --since "$(date -u +%F)"
python3 -B archive_org_ps4.py --help
```

- `--loop` start na elke run zelf de volgende, tot de oude catalogus en de historische scan klaar zijn of een run geen voortgang maakt. Vraagt Archive.org om een pauze, dan wacht het script `--pause-minutes` minuten (standaard 15).
- `--workers` (standaard 32) is het aantal bestanden dat tegelijk wordt gelezen. Archive.org levert per verbinding tientallen KB per seconde en het eerste verzoek naar een bestand duurt soms tientallen seconden, dus de snelheid komt van het aantal gelijktijdige verbindingen. Een nieuw bestand start zodra er een klaar is, ook uit het volgende item. Verzoeken naar de zoek- en metadata-API starten hooguit twee per seconde, bestandsverzoeken hooguit acht per seconde.
- `--asset-url` is het publieke adres van `archive-org/`, voor de cover-URL's. De scanner onthoudt het in `archive-org/config.json`.
- Ctrl+C stopt netjes. De scanner slaat op na elke 32 gelezen bestanden en minstens elke 30 seconden. Hetzelfde commando gaat verder waar hij was.

Standaard bekijkt een run maximaal 250 items en leest hij maximaal 100 nieuwe bestanden. Na de historische scan zoekt de scanner alleen items die Archive.org sinds de vorige afgeronde periode heeft geïndexeerd (`indexdate`), met twee dagen overlap. Tijdelijke fouten komen in een retry-wachtrij. `--since YYYY-MM-DD` start een aparte scan vanaf die datum met een eigen voortgang. `--item` verandert de voortgang van de zoekronde niet.

## IA-S3-sleutels

De scanner probeert elk bestand eerst anoniem en bij HTTP 401 of 403 opnieuw met IA-S3-sleutels. Lokaal komen die uit de omgevingsvariabelen `IA_S3_ACCESS_KEY` en `IA_S3_SECRET_KEY`, of anders uit `.env` naast het script (`IA_S3_ACCESS_KEY=…` en `IA_S3_SECRET_KEY=…`). Git negeert `.env`. De sleutels gaan alleen via HTTPS naar Archive.org. Zonder sleutels slaat de scanner bestanden over die Archive.org als privé markeert. Een bestand dat alleen met sleutels te lezen was, krijgt `requires_ia_s3: true`; Secret Stash gebruikt bij het downloaden de sleutels van de gebruiker.

## GitHub Action

De workflow draait dagelijks om 04.43 uur (Europe/Amsterdam) met de repositorysecrets `IA_S3_ACCESS_KEY` en `IA_S3_SECRET_KEY`, en kan handmatig starten met een item-ID of begindatum. Hij commit de catalogus, `archive-org/` en de voortgang op de standaardbranch. Zolang de historische scan of de oude catalogus nog niet klaar is, start hij na het publiceren meteen de volgende run. Commit lokale scanresultaten voordat de Action weer draait, anders scannen beide hetzelfde deel en botsen de wijzigingen bij het pushen.

# PKG-Zone

`pkgzone_ps4.py` zet de PS4-apps van [PKG-Zone](https://pkg-zone.com) om naar `PKG-Zone.json`. De bron is de openbare catalogus die de website zelf laadt (`https://pkg-zone.com/api/v1/catalog`). De `store.db` van de PKG-Zone Store (Store-R2.pkg) gebruikt de converter niet: die geeft PKG-Zone alleen aan hun eigen Store, en de PKG-links daarin werken ook alleen voor die Store.

- Elke PS4-app wordt één titel met één pakket: de actieve PS4-release. Apps die alleen voor PS5 zijn, vallen weg.
- De download is de link van de website, `https://pkg-zone.com/download/ps4/<title-ID>/latest`. Die stuurt door naar een ondertekende link die een paar uur geldig is, dus de catalogus bewaart de vaste link. Oudere releases zijn niet te downloaden en staan er niet in.
- Versie, grootte (in bytes) en `min_fw` komen uit de release. `min_fw` is de laagste losse firmware in `pv` (`5.05+, PS5 SUPPORTED` wordt `5.05`). Een versie die niet in het formaat past (`0.9.6-beta`), komt als notitie bij het pakket.
- `info.type` is `game` voor de categorie Game en anders `app`. De categorie staat ook in `info.genres`. De cover is de link naar `pkg-zone.com/images/…`.
- Apps van PKG-Zone-gebruikers in `PKGZONE_EXCLUDE_AUTHORS` (kommagescheiden, op maker of gebruikersnaam, hoofdletters maken niet uit) komen er niet in. Het script leest die variabele uit de omgeving of uit `.env`, zodat de namen niet in de repository staan. In de workflow komt hij uit het gelijknamige repositorysecret; zonder dat secret publiceert de workflow niets.
- Het script valideert de catalogus met de registry-validator voordat het `PKG-Zone.json` vervangt.

```sh
python3 -B pkgzone_ps4.py
python3 -B pkgzone_ps4.py --input opgeslagen-catalog.json
```

De workflow draait dagelijks om 05.13 uur (Europe/Amsterdam) en commit `PKG-Zone.json` als die veranderd is. Omdat de link altijd de actieve release geeft, breekt een download niet als een maker tussendoor een nieuwe versie uitbrengt. Alleen versie en grootte in de catalogus lopen dan tot de volgende run achter.
