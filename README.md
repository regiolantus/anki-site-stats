# anki-site-stats

An Anki add-on that sends your reviews per day to a web endpoint you choose,
so a website can show a review heatmap, streak or study-time total. It can also
send progress through decks you pick, words from them, and how well you know
each kanji.

It pushes:

- after every AnkiWeb sync (in the background),
- when the profile closes, if cards were answered since the last push (waits up to 5 s),
- from **Tools > Push reviews to site**.

Each push covers the last `days` days (default 400). The server should replace
what it stored for that range, so reviews deleted in Anki drop out too.

Days follow Anki's "next day starts at" hour (default 4 am), so the counts
match Anki's own stats. Manual reschedules are not counted as reviews.

Deck names and card contents are sent only for the decks and note types you list
in the config. By default none are.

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
| `decks` | `[]` | decks whose progress is sent, by full name, e.g. `["Japanese::N3"]`. Subdecks are counted in. |
| `words` | `{}` | the word, reading and meaning fields per note type, e.g. `{"jlpt": ["Expression", "Reading", "Meaning"]}`. Words and kanji are sent only from these note types in `decks`, and only the first line of each field. For a field with both reading and meaning, name it twice (`["Front", "Back", "Back"]`) and mark the reading with `class="reading"`. |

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
    { "date": "2026-12-20", "reviews": 214, "seconds": 2875, "remembered": 84,
      "started": { "count": 24, "words": [{ "word": "爆発", "meaning": "explosion" }] } },
    { "date": "2026-12-21", "reviews": 96, "seconds": 1302, "remembered": 91,
      "missed": [{ "word": "支給", "meaning": "payment", "times": 4 }] }
  ],
  "stats": {
    "reviews": 19818,
    "seconds": 164350,
    "days": 66,
    "since": "2023-06-07",
    "busiest": { "date": "2023-06-29", "reviews": 1321 },
    "retention": { "reviews": 1980, "passed": 1618 },
    "decks": [{ "name": "Japanese::N3", "total": 2139, "started": 1464, "mature": 857, "recent": 210 }],
    "words": [{ "word": "支給", "reading": "しきゅう", "meaning": "payment", "lapses": 8 }],
    "stuck": [],
    "newest": [],
    "kanji": { "chars": "支給未", "levels": "410" }
  }
}
```

- `from`: the first day the push covers (`YYYY-MM-DD`, Anki's calendar).
- `days`: only days with at least one review, sorted by date, all on or after
  `from`. A day missing from the range had no reviews.
- `reviews`: answered cards that day; `seconds`: time spent answering them.
- `remembered`: percent of that day's answers to cards due for review that were not
  "Again". On a day with none due, percent of all its answers.
- `started`: the day's new words: `count` of them, and the first 3 in `words`. A word
  you already met in another listed deck is not new.
- `missed`: only on a day without new words, up to 3 words answered "Again" that day,
  most `times` first. Like `started`, it is left out when there is nothing to list.
- `stats`: a snapshot that replaces the last one. A server that only wants the
  days can ignore it.
  - `reviews`, `seconds`, `days` (days with reviews), `since` (the first one) and
    `busiest` cover the whole review log. `since` and `busiest` are `null` when it is empty.
  - `retention`: answers to cards due for review in the last 365 days, and how many
    were not "Again".
  - `decks`: the decks in the config, in that order. `started` cards are no longer
    new; `mature` ones have an interval of 21 days or more; `recent` were first
    answered in the last 30 days.
  - `words`: up to 10 words with the most lapses that aren't mature, most first. Fields
    are plain text of at most 100 characters, and `reading` or `meaning` may be empty.
  - `stuck`: the same for words that were forgotten and are now mature.
  - `newest`: the 10 words started last, newest first. `lapses` may be 0.
  - `kanji`: every kanji in the words, at most 3000: `chars` in the order you started
    them, then the ones not started, and `levels` with one digit for each. 0 is not
    started; 1 to 4 are an interval under 7, 21 and 90 days, and 90 or more.

**Response**

- Success: any 2xx with `{"stored": <number of days>}`. The tooltip shows this number.
- Failure: any non-2xx, ideally with `{"error": "<message>"}`. The tooltip
  shows the status and message, and the add-on tries again at the next sync or close.

**Suggested server behavior**

- Compare the token in constant time, and answer 401 if it doesn't match.
- Replace every stored day from `from` on with the pushed `days`, in one
  transaction, so that deleted reviews disappear.
- Refuse more than 800 days or an oversized body. A push of 800 days is about 60 KB, the
  days' words can add about 250 KB, and the kanji can add 20 KB.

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
