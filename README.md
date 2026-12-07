# Severe Weather Score

A personal 0-10 hourly weather hazard score for Cartersville, Georgia, built from six forecast models
(HRRR, RRFS, GFS, ECMWF, GEM, ICON). It scores severe storms, ice, snow, flooding rain, wind, cold and heat.

- `index.html` - the page. It fetches live model data in the browser.
- `sws.py log` - fetches every model, saves the scores (`history.js`) and each model's forecast
  (`forecast_log_YYYY-MM.csv`), then grades the models against observations (`scorecard.js`).
- `sws.py backtest` / `sws.py tune` - score 2021-2025 at 16 cities against SPC tornado reports.
- `.github/workflows/log.yml` - runs the logger every hour.

This is a planning aid, not a warning system. Act on official National Weather Service warnings.
Model data from Open-Meteo; alerts and observations from the National Weather Service.
