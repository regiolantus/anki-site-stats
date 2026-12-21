# anki-site-stats

An Anki add-on that sends your reviews per day to a web endpoint you choose,
so a website can show a review heatmap, streak or study-time total.

It pushes:

- after every AnkiWeb sync (in the background),
- when the profile closes, if cards were answered since the last push (waits up to 5 s),
- from **Tools > Push reviews to site**.

Each push covers the last `days` days (default 400). The server should replace
what it stored for that range, so reviews deleted in Anki drop out too.

Days follow Anki's "next day starts at" hour (default 4 am), so the counts
match Anki's own stats. Manual reschedules are not counted as reviews.

It uses only Anki's bundled Python and `requests`, with no other dependencies.

## install

1. In Anki, **Tools > Add-ons > View Files** opens the `addons21` folder.
2. Copy `site_stats/` into it (or symlink it, to pick up edits), then restart Anki.
3. **Tools > Add-ons > Site stats > Config**: set `endpoint` and `token`
   (see [config](#config)).
4. **Tools > Push reviews to site**. A tooltip says how many days were stored.

## config

| key | default | what |
| --- | --- | --- |
| `endpoint` | `""` | URL to POST to, e.g. `https://example.com/api/anki`. A bare site URL (`https://example.com/`) gets `/api/anki` added. |
| `token` | `""` | sent as `Authorization: Bearer <token>`; your server checks it. |
| `days` | `400` | days back each push covers, today included (1–800). |

Nothing is sent until both `endpoint` and `token` are set.

Make a token with, for example:

```sh
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

## server contract

Any server that does the following works with the add-on.

**Request**

```http
POST /api/anki
Authorization: Bearer <token>
Content-Type: application/json
User-Agent: anki-site-stats/1.0

{
  "from": "2025-11-17",
  "days": [
    { "date": "2026-12-20", "reviews": 214, "seconds": 2875 },
    { "date": "2026-12-21", "reviews": 96, "seconds": 1302 }
  ]
}
```

- `from`: the first day the push covers (`YYYY-MM-DD`, Anki's calendar).
- `days`: only days with at least one review, sorted by date, all on or after
  `from`. A day missing from the range had no reviews.
- `reviews`: answered cards that day; `seconds`: time spent answering them.

**Response**

- Success: any 2xx with `{"stored": <number of days>}`. The tooltip shows this number.
- Failure: any non-2xx, ideally with `{"error": "<message>"}`. The tooltip
  shows the status and message, and the add-on tries again at the next sync or close.

**Suggested server behavior**

- Compare the token in constant time, and answer 401 if it doesn't match.
- Replace every stored day from `from` on with the pushed `days`, in one
  transaction, so that deleted reviews disappear.
- Refuse more than 800 days or an oversized body. A push of 800 days is about 40 KB.

[regiolantus/personal-site](https://github.com/regiolantus/personal-site)
(`src/pages/api/anki.ts`) is an example: a Cloudflare Worker that stores
pushes in D1 and serves a year-long heatmap.

## tests

Anki's modules (`aqt`) and `requests` are replaced by stubs. The review log is a
real SQLite table, so the add-on's query runs as it does in Anki. The tests use
only the Python standard library.

```sh
python -m unittest discover -s tests -t .
```
