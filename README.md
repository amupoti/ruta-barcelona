# Ruta Barcelona

Planificador de rutes a peu per Barcelona amb dos modes:

- **Fresca:** prioritza els carrers amb ombra d'arbres.
- **Sense soroll** (el mode per defecte): prioritza els carrers tranquils de dia.

Per a cada ruta indica també la pujada i la baixada totals, la rampa més forta i un perfil d'altitud, per comparar si la ruta recomanada puja més o menys que la més curta.

Tries origen i destí clicant el mapa o escrivint un carrer o una adreça amb número (per exemple «Mallorca 401»), i la pàgina compara la ruta més curta amb la recomanada. També mostra les fonts, els refugis climàtics, els lavabos i els jardins d'interior d'illa que trobaràs pel camí.

## Com funciona

L'app és només frontend: `web/index.html`, `web/core.js`, `web/data.json` i `web/adreces.json`, sense servidor.

- `pipeline/build.py` descarrega les dades obertes, calcula l'ombra i el soroll de cada tram de carrer i escriu `web/data.json`. També escriu `web/adreces.json`, que associa cada número de cada carrer a la cruïlla més propera. Només fa servir la biblioteca estàndard de Python.
- `web/core.js` té la lògica sense interfície: les rutes, les pujades i la cerca d'adreces. `web/index.html` la fa servir, carrega `data.json` i calcula les rutes al navegador. Fa servir l'algorisme de Dijkstra amb un cost per tram de `longitud × (1 + k × penalització)`, on `k` depèn del control lliscant.

## Provar-la en local

```bash
python3 -m http.server 8765 --directory web
```

Després obre http://localhost:8765.

## Regenerar les dades

```bash
python3 -I pipeline/build.py
```

- Les descàrregues es guarden a `data/raw/`, que no es puja al repositori.
- La primera vegada baixa uns 1.300 MB. Gairebé tot són els 15 mapes de soroll i les 16 peces del model del terreny, que no canvien.
- Per tornar a baixar algunes fonts: `--refresh=meteo,fonts`.
- Per tornar-les a baixar totes: `--refresh`.
- El graf de carrers el serveix CartoBCN, que no sempre respon. Per això n'hi ha una còpia a `data/static/`, que el pipeline fa servir si la descàrrega falla.

Les dades s'han de generar al teu ordinador. El portal d'Open Data BCN rebutja les descàrregues des dels servidors de GitHub Actions, així que el workflow no pot fer-ho.

## Proves

```bash
python3 -I -m unittest discover -s tests
```

```bash
node --test tests/core.test.js
```

- `tests/test_pipeline.py` prova les funcions del pipeline amb dades petites fetes a la mateixa prova, sense descàrregues.
- `tests/test_data.py` revisa `web/data.json` i `web/adreces.json`. Cal passar-les després de regenerar les dades.
- `tests/core.test.js` prova `web/core.js` (rutes, pujades, cerca d'adreces) amb les dades reals, i que el codi de la pàgina compila.

GitHub Actions les passa a cada push i a cada pull request, i no publica la pàgina si alguna falla.

## Publicar-la a GitHub Pages

El workflow `.github/workflows/pages.yml` passa les proves i, si van bé, publica la carpeta `web/` tal com és al repositori. S'executa a cada push a `main` que canviï `web/`, `pipeline/`, `tests/` o els workflows, i quan l'engegues a mà des de la pestanya Actions.

Per actualitzar les dades publicades:

```bash
python3 -I pipeline/build.py --refresh
git commit -am "Actualitza les dades" && git push
```

La previsió del temps no depèn d'això: cada vegada que s'obre la pàgina, el navegador la demana al portal. Si no hi arriba, mostra la que es va guardar en generar les dades.

Cal activar-ho una vegada a **Settings → Pages → Build and deployment → Source: GitHub Actions**.

## Dades

Les altituds venen del [model d'elevacions del terreny de 5 m de l'ICGC](https://www.icgc.cat/en/Geoinformation-and-Maps/Data-and-products/Elevations/Territorial-elevations/Elevation-models) (Institut Cartogràfic i Geològic de Catalunya, CC BY 4.0), que el pipeline demana al seu servei WCS.

La resta venen d'[Open Data BCN](https://opendata-ajuntament.barcelona.cat/), de l'Ajuntament de Barcelona, amb llicència [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/deed.ca):

- [Graf viari dels carrers](https://opendata-ajuntament.barcelona.cat/data/ca/dataset/mapa-graf-viari-carrers-wms)
- [Arbrat viari](https://opendata-ajuntament.barcelona.cat/data/ca/dataset/arbrat-viari), [de parcs](https://opendata-ajuntament.barcelona.cat/data/ca/dataset/arbrat-parcs) i [de zona](https://opendata-ajuntament.barcelona.cat/data/ca/dataset/arbrat-zona)
- [Adreces dels edificis i portals](https://opendata-ajuntament.barcelona.cat/data/ca/dataset/taula-segimon)
- [Mapa estratègic de soroll (ràsters)](https://opendata-ajuntament.barcelona.cat/data/ca/dataset/rasters-mapa-estrategic-soroll)
- [Fonts de beure](https://opendata-ajuntament.barcelona.cat/data/ca/dataset/fonts), [refugis climàtics](https://opendata-ajuntament.barcelona.cat/data/ca/dataset/xarxa-refugis-climatics), [lavabos públics](https://opendata-ajuntament.barcelona.cat/data/ca/dataset/lavabos-publics) i [jardins d'interior d'illa](https://opendata-ajuntament.barcelona.cat/data/ca/dataset/np-jardins-interiors-illa)
- [Predicció meteorològica del Barcelonès](https://opendata-ajuntament.barcelona.cat/data/ca/dataset/prediccio-meteorologica-del-barcelones) (Servei Meteorològic de Catalunya)

## Limitacions

- **Ombra:** només es compta la dels arbres, segons la mida de cada exemplar. La dels edificis no es té en compte.
- **Soroll:** és el de dia (7–21 h) del mapa de 2022, que no recull els canvis posteriors, com els eixos verds de l'Eixample del 2023.
- **Refugis climàtics:** surten tots els de la llista d'Open Data. L'Ajuntament diu que la xarxa té més de 500 espais a l'estiu i més de 300 a l'hivern, però la llista no diu quins funcionen en cada època, i alguns registres no s'actualitzen des del 2025. Els que comparteixen edifici surten com un sol punt, i els que la llista marca com a tancats no hi surten.
- **Carrers:** el graf és del 2019 i els trams són línies rectes entre cruïlles. Els carrers rebatejats després surten amb el nom antic al mapa, però es poden buscar pel nom nou.
- **Adreces:** la ruta comença i acaba a la cruïlla més propera al portal, no al portal mateix.
- **Altitud:** només es té en compte la de les cruïlles, així que la rampa màxima és la mitjana de cada tram. Els ponts i passos elevats prenen l'altitud del terreny de sota.

## Llicència

- **Codi** (`pipeline/`, `web/index.html`, `web/core.js`, `tests/` i els workflows): [MIT](LICENSE).
- **Icones** de fonts, lavabos i jardins: [Maki](https://github.com/mapbox/maki), de Mapbox, de domini públic (CC0). El floc de neu dels refugis és propi.
- **Dades** (`web/data.json`, `web/adreces.json` i `data/static/`): deriven d'Open Data BCN (Ajuntament de Barcelona) i de l'ICGC, i mantenen la seva llicència [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/deed.ca). Si les reutilitzes, cal citar-ne les fonts.
