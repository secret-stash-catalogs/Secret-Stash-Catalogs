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
