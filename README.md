# city-maps

Fetches OpenStreetMap data for the city map pipeline, on GitHub's machines.

1. Push `requests/<city>.json`: `{"id": "basingstoke", "name": "Basingstoke", "country": "GB", "bbox": [south, west, north, east], "nonce": "any text that changes per request"}`
2. The `extract` workflow downloads the smallest Geofabrik region that holds the box and cuts the box out.
3. The result is on the branch `extract/<city>`: `extract.json.gz` and `status.json`. If it failed, `status.json` has `"ok": false` and the error.

An extract less than a week old is reused; add `"force": true` to fetch again. The map pipeline does all of this by itself (`make_city.py --source github`).

Map data © OpenStreetMap contributors, available under the Open Database License (openstreetmap.org/copyright). Region files by Geofabrik.
