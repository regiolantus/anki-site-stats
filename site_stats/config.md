**endpoint**: the site's review route, e.g. `https://example.com/api/anki`. A bare site URL (`https://example.com/`) gets `/api/anki` added.

**token**: sent as `Authorization: Bearer <token>`. Use the token your server expects.

**days**: how many days back each push covers, today included (1–800). What the server does with older days is up to it.

**decks**: decks whose progress is sent (name, cards, cards started, cards mature, cards started in the last 30 days), by full name, e.g. `["Japanese::N3"]`. Subdecks are counted in. Decks not listed here are never named or sent.

**words**: which fields hold the word, its reading and its meaning, per note type, e.g. `{"jlpt": ["Expression", "Reading", "Meaning"]}`. Only the first line of each field is used. If one field holds both reading and meaning, name it twice, as in `{"Basic": ["Front", "Back", "Back"]}`; the reading is then whatever the card marks with `class="reading"`. List every note type your decks use: words of any other are left out. Three lists of 10 words are sent (most forgotten, forgotten but now mature, and newest), up to 3 words for each day (its new ones, or the ones you missed most when it had none), and every kanji in your words with how well you know it, only from the decks and note types listed. Leave it `{}` to send no card contents.
