# Airwave catalogue

Nightly, ready-made list of free TV channels and radio stations for the **Airwave Borderless TV & Radio** app.

Every night at 02:17 UTC a GitHub Action runs `build.py`, which:

1. downloads the free TV directory from [iptv-org](https://github.com/iptv-org/iptv) and the radio directory from [Radio Browser](https://www.radio-browser.info);
2. removes adult, closed and rights-blocked channels (iptv-org blocklist);
3. checks every TV stream once and marks it on air (1), off air (0) or unknown / blocked for the checker's country (2);
4. writes small compressed files to the `data` branch.

The app downloads them from `https://raw.githubusercontent.com/GabbeCode/airwave-catalog/data/v1/`.

| File | What it holds |
| --- | --- |
| `v1/index.json.gz` | countries with TV, on-air and radio counts; TV categories; radio genres |
| `v1/tv.json.gz` | every TV channel with its streams and on-air status |
| `v1/radio/<CC>.json.gz` | radio stations of one country, most played first |
| `v1/radio-top.json.gz` | most played, trending and most liked stations worldwide |
| `v1/report.csv` | channel counts per country × category, TV and radio, with totals |
| `v1/status.json` | when and how the list was built |

Run it yourself: `pip install aiohttp && python build.py` (or `--skip-check` to skip the stream checks).

Only streams that broadcasters publish freely are listed. Channel data © its sources (iptv-org: Unlicense; Radio Browser: public domain).
