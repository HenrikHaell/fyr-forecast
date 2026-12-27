# Forecast data notice

The forecast files this repository builds (`*.fyrf.z`, `index.json`) are derived from
[Open-Meteo](https://open-meteo.com/) open data (`s3://openmeteo`), licensed under
[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/):

- ECMWF IFS HRES and ECMWF WAM, © European Centre for Medium-Range Weather Forecasts (ECMWF)
- MET Nordic, © MET Norway
- NCEP GFS and the HGEFS ensemble mean and spread, NOAA (U.S. public domain)
- ECMWF AIFS, © ECMWF
- GEM global (GDPS). Data Source: Environment and Climate Change Canada. Contains information licenced under the
  [Data Server End-use Licence of Environment and Climate Change Canada](https://eccc-msc.github.io/open-data/licence/readme_en/).
  Not an official version; not endorsed by ECCC.
- ARPEGE World 0.25°, source: Météo-France, [Licence Ouverte 2.0](https://www.etalab.gouv.fr/licence-ouverte-open-licence/);
  the run's date is in `index.json` (`models`).

Processing (selection, resampling to Fyr's cells and tiles, quantisation) © Seaqio AB (Fyr). The files are made
for the Fyr app. Weather data: Open-Meteo.com, CC BY 4.0. Not for navigation.
