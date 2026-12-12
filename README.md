# site_stats anki add-on

Pushes reviews per day from Anki to `POST /api/anki`, which stores them in D1
(`anki_reviews`) for the review heatmap on the home page.

It pushes:

- after every AnkiWeb sync (in the background),
- when the profile closes, if cards were answered since the last push (waits up to 5 s),
- from **Tools > Push reviews to site**.

Each push covers the last `days` days (default 400) and replaces what the site
stored for them, so reviews deleted in Anki drop out too.

## setup

1. Make a token, e.g. `node -e "console.log(crypto.randomBytes(32).toString('base64url'))"`.
2. Give it to the site:
   - production: add it as the `ANKI_TOKEN` GitHub Actions secret, then redeploy.
   - local dev: add `ANKI_TOKEN=...` to `.dev.vars`.
3. Install the add-on: in Anki, **Tools > Add-ons > View Files** opens the
   `addons21` folder. Copy `site_stats/` into it (or link it, to pick up edits),
   then restart Anki.
4. **Tools > Add-ons > Site stats > Config**: set `endpoint`
   (`https://<your domain>/api/anki`, or `http://localhost:4321/api/anki` for
   local dev) and `token`.
5. **Tools > Push reviews to site**. A tooltip says how many days were stored.

Anki days follow its "next day starts at" hour (default 4 am), so the heatmap
counts the same days Anki's own stats do.
