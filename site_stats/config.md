**endpoint**: the site's review route, e.g. `https://example.com/api/anki`. A bare site URL (`https://example.com/`) gets `/api/anki` added.

**token**: sent as `Authorization: Bearer <token>`. Use the token your server expects.

**days**: how many days back each push covers, today included (1–800). What the server does with older days is up to it.
