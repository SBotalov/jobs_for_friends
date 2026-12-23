# Jobs for friends

A simple, fast search over open jobs from public company job boards: Greenhouse, Lever, Ashby, BambooHR, Rippling and Workable. It looks like the 90s on purpose.

- **Link-only.** Each row shows the facts a board's job list states (title, company, place, level, pay) and links to the original posting. Job descriptions are never stored or shown.
- **Nothing is guessed.** Facts a source doesn't state are left out.
- **Polite.** The crawler follows robots.txt, sends at most one request per second to a site (BambooHR and Rippling: one every two seconds for all their companies together), and says who it is.
- **Fresh.** Every board is checked every 6 hours, and closed jobs disappear.
- **My jobs.** Signed-in people can save jobs, mark them as applied and hide them, on all their devices.
- **My searches.** They can save searches, see what is new in each, and get new jobs from a Telegram bot once a day.
- **Private.** No ads or trackers. Visitor counts are anonymous and aren't linked to accounts.

Python, FastAPI, htmx, Postgres and Meilisearch, all in Docker. It runs comfortably on a small server with 12,000 companies and 300,000 open jobs.

## Set it up

You need Docker with Compose, and place names from GeoNames:

1. Put `cities1000.txt`, `cities15000.txt`, `admin1CodesASCII.txt` and `countryInfo.txt` from <https://download.geonames.org/export/dump/> (unzipped) in `../job-aggregator-data/geonames`.
2. Run `./dev setup`. It writes `.env` with new passwords, builds the app and loads the places.
3. Add companies, for example `./dev aggctl add greenhouse:stripe lever:palantir ashby:linear`, or everyone on Workable with `./dev aggctl add workable:all`. A board on Lever's EU server (jobs.eu.lever.co) is added as `lever:eu:` and its name.
4. Open <http://localhost:8000>. The first jobs appear within a minute or so.

Above 100 boards the crawler wants a contact address, so that site owners can reach you: set `CRAWLER_CONTACT` in `.env` to a mailbox or a public page. Other settings are explained in [`.env.example`](.env.example).

## Run it

```bash
./dev up        # builds if something changed, then starts everything
./dev down      # stops everything; the data stays
./dev status
./dev logs      # or one part: ./dev logs worker
```

- The website, the crawler (`worker`), Postgres and Meilisearch run in Docker (`compose.yaml`). Only the website can be reached from outside the containers, at 127.0.0.1.
- It starts by itself after a crash, and after a reboot if Docker does. After `./dev down` it stays off until the next `./dev up`.
- The data is in the Docker volumes `pgdata`, `meili` and `appdata`. `docker compose down --volumes` deletes them.
- The `backup` container saves the database once a day to `BACKUP_DIR` and keeps 14 days. `./dev backup` makes one now, and `./dev restore <file>` goes back to one. They are on the same machine, so copy them somewhere else too, for example [to GitHub](#copy-the-backups-to-github-optional).
- The app doesn't need root. If root runs `./dev`, it switches to the user who owns the folder; give that user a [rootless Docker](https://docs.docker.com/engine/security/rootless/).

## Everyday commands

| Command | What it does |
|---|---|
| `./dev aggctl status` | Boards, jobs, crawls of the last day and open errors |
| `./dev aggctl add greenhouse:stripe` | Adds a board. The part after the colon is the name in the board's address. `workable:all` adds Workable, which is one file. |
| `./dev aggctl import-seeds /data/seeds --limit 2000` | Adds boards from the company lists |
| `./dev aggctl remove ashby:acme --reason "…" [--opt-out]` | Stops checking a board and takes its jobs off the site. A Workable company is `'workable:acme\|acme.com'` (without the backslash). |
| `./dev aggctl add --file /data/list.txt --spread 12` | Adds a long list, one `source:board` per line, and spreads the first checks over 12 hours |
| `./dev aggctl source bamboohr off` | Stops all requests to one system and hides its jobs. `on` brings them back as the boards are checked. |
| `./dev aggctl schedule 6` | Sets how often every board is checked, in hours |
| `./dev aggctl replay` | Re-processes the saved responses after a rule change, without new requests (about 20 minutes for all boards) |
| `./dev aggctl reindex` | Rebuilds the search index from Postgres |
| `./dev telegram` | Lets people sign in with Telegram |
| `./dev alerts` | Connects the Telegram bot for job alerts |
| `./dev backup github` | Copies the daily backups to a private GitHub repository |
| `./dev admin` | Chooses which Telegram account sees the Admin tab |
| `./dev password` | Shows the address and the shared password, if there is one |
| `./dev psql` | Opens the database |
| `./dev test` | Runs the tests. They use their own database and index. |

## Open it to others

The site has two doors (`app/serve.py`):

| Door | Who | Sign-in |
|---|---|---|
| `http://localhost:8000` | You, on the server or through an SSH tunnel | No |
| The address in `SITE_HOST` | Everyone else | Telegram, or one shared password |

- **Telegram:** anyone with a Telegram account can sign in, and nothing is shown without it.
  1. In Telegram, create a bot with [@BotFather](https://t.me/BotFather).
  2. Open the bot in @BotFather's app (the **Open** button, not the chat) and choose **Login Widget**. If it offers **Switch to OpenID Connect Login**, press that first: the keys appear only after it. Then add the site, `https://SITE_HOST`, and the redirect address, `https://SITE_HOST/login/telegram/callback`.
  3. Run `./dev telegram` and enter the Client ID and Client Secret from the same page.
  4. Sign in yourself. If it works, `./dev password off` removes the shared password.
- **Shared password:** `./dev password` shows the address and the password. `./dev password new` changes it and signs out everyone who used it. It can work next to Telegram.
- **Job alerts (optional):** `./dev alerts` asks for the token of the same bot ([@BotFather](https://t.me/BotFather): `/mybots` → the bot → **API Token**). Without it, saved searches work and the alert buttons are hidden. The bot must not have a webhook, because the worker asks Telegram for news itself.
- **Accounts** hold the Telegram ID, name, username, sign-in dates, and the person's own jobs and searches. People can delete theirs on the page **My account**. The first door has no accounts, so it has no **My jobs** or **My searches** either.
- `gateway.sh` connects the address, for servers that already run Traefik in Docker. Read it, then run `bash gateway.sh` as root; `bash gateway.sh close` takes the site offline. It starts one small container next to Traefik, which passes connections to the file `.socket/web.sock`. The website itself opens no port to the internet.
- Signing in lasts 90 days. Each address may try 10 passwords or 30 Telegram sign-ins in 15 minutes and open 300 pages a minute.
- **Admin tab:** shows whether the crawler works, what needs attention, and visitor counts. Through the first door it's always there. On the internet only one Telegram account sees it: sign in on the site once, run `./dev admin` and choose your account. `./dev admin off` takes it off the internet. It only shows things and changes nothing.
- Visitor counts have no names, IP addresses or tracking cookies: a visitor is a hash made with a random key that is deleted the next day, so days can't be linked.

## Feedback to Slack (optional)

The Feedback button stores each message in the database, and the worker can send it to a Slack channel. Until that is set up, messages wait in the database; `./dev aggctl feedback` shows them.

1. Open <https://api.slack.com/apps>, choose **Create New App → From a manifest**, and paste [`slack-app-manifest.json`](slack-app-manifest.json).
2. Choose **Install to Workspace**, then copy the **Bot User OAuth Token** under **OAuth & Permissions**.
3. Put the channel's ID in `.env` as `SLACK_FEEDBACK_CHANNEL`, run `./dev slack`, and paste the token there.

## Copy the backups to GitHub (optional)

The `offsite` container encrypts each daily backup and attaches it to a release in a **private** repository. It keeps the newest 7. Files in a release can be deleted; in Git itself, every old backup would stay forever.

1. Create a new private repository only for this, with a README, because GitHub can't attach files to an empty one.
2. Create a [fine-grained token](https://github.com/settings/personal-access-tokens/new): **Only select repositories** → that repository, and the permission **Contents: Read and write**.
3. Run `./dev backup github`. It shows a key once. Save it in a password manager: it isn't kept on the server, and nobody can open the copies without it. Then it sends one backup to GitHub and back to check that your key opens it.

`./dev status` shows the date of the newest copy, and says **PROBLEM** if copies stop arriving. When the token expires, run `./dev backup github` again with a new one; the key stays the same.

**If the server is lost:** set the app up on a new one, download the newest `.dump.age` file from the repository's **Releases**, run `./dev restore <file>` and paste the key. The passwords and tokens in `.env` aren't in the backups, so connect Telegram, Slack and GitHub again. For GitHub, use a new repository, because the new server makes a new key. The files also open without this app, with [age](https://github.com/FiloSottile/age): `age --decrypt --identity key.txt <file>`.

## How it works

| Folder | Contents |
|---|---|
| `app/ingestion` | Scheduler, polite HTTP client, one adapter per source, and the rules for adding and closing jobs |
| `app/normalize` | Title, level, location, workplace and pay rules |
| `app/search` | Search documents, Meilisearch client, query building |
| `app/web` | Pages, templates, styles, and who may come in |
| `app/accounts.py` | Signing in with Telegram, accounts and sessions |
| `app/my_jobs.py` | Jobs that people save, mark as applied or hide |
| `app/my_searches.py`, `app/bot.py` | Saved searches, what is new in them, and the daily messages |
| `app/offsite.py` | Encrypted copies of the backups on GitHub |
| `migrations` | Database schema |

- Each board is checked about every 6 hours. A job closes only when a complete list no longer contains it. If most of a board disappears at once, a second check must confirm it.
- A board with no jobs at its first check is checked once a week instead, until it has a job; then it's checked as often as the others. A board that empties later stays on the normal schedule. The Admin tab counts these boards under **Switched off** as "No jobs yet, checked once a week".
- If a board can't be checked for 22 hours, its jobs are hidden. After a long break, jobs reappear as their boards are checked again.
- **Workable** is one public file with the jobs of all its customers (`app/ingestion/feed.py`). It may be downloaded once an hour. A download that breaks off is tried again as soon as that hour is up. It's saved compressed, read by a separate process that drops the descriptions, and then deleted. Each company in it is compared and closed like a board of its own.
- **BambooHR** has no documented list for outsiders. The app reads the one behind each company's public careers page (`app/ingestion/adapters/bamboohr.py`). Read [BambooHR's terms](https://www.bamboohr.com/legal/terms-of-service) and decide for yourself before you add companies: they forbid copying content from the service with robots, address customers, and don't mention careers pages. `./dev aggctl source bamboohr off` stops everything.
  - Every company has its own address there, so all of them share one pace, and a refusal by one is a break for all (`VENDORS` in `app/ingestion/http.py`). With checks every 6 hours there is room for about 8,000 companies.
  - It gives no posting dates. What a company already had when it was added shows no date and comes last under **Newest**; later jobs show the day they were found.
- **Rippling** has no documented list either. The app reads the one behind the careers pages on ats.rippling.com (`app/ingestion/adapters/rippling.py`), at the same slow pace and with the same shared break after a refusal. Rippling's site doesn't show its terms to programs, so read them yourself before you add companies. `./dev aggctl source rippling off` stops everything.
  - The careers pages turn programs away, so the app doesn't check whether job links open. The company's name comes from the details of one job, so a board without jobs keeps a name guessed from its address.
  - It gives no posting dates, like BambooHR. With checks every 6 hours there is room for about 10,000 companies.
- Every country belongs to a geo zone; the map is in `app/normalize/gazetteer.py`.
- A job that names no city or country gets the location "Remote", unless its source says hybrid or on site.
- Other facts the source doesn't state are left out, never guessed. Filtering by level, workplace or type leaves out jobs that don't state it.

- Similar postings at one company (same title, level and workplace) share one row, with a link to each opening.
- **My jobs:** a mark belongs to the row, so it stays when one opening closes and another with the same title opens. Title, company, place and link are kept with the mark, because closed jobs are deleted after 30 days. Each person can mark 5,000 jobs.
- **Newest** goes by the date a job was posted or last updated, whichever is later, so a job that is posted again moves up. The **Posted** filter goes by the posted date alone. What counts as an update:
  - The source says so. Only Greenhouse does. Left out are updates on the day the job was posted, and mass updates, when a company updates 10 or more jobs within seconds.
  - The job reappears on its board, at any source: it was gone for a day or more, or it's new to us with a date from before our last check.
- A hidden job stays in the results as a grey line with **Undo** for an hour, then it's left out. If it left at once, the next page would skip jobs.
- **New** means that we first saw the job after the last look or the last message, whatever date the employer gave it. What a newly added board already had doesn't count, unless it was posted in the two days before. Another opening of a role is new only for searches whose place had none before.
- **Alerts** come once a day per search, at the time of day it was turned on, and only if there is something new. Jobs that the person marked are left out. If Telegram or the search is down, the message comes later and nothing is lost. If someone blocks the bot, their alerts turn off and **My searches** says so.
- Boards for staff referrals, internal moves and tests are skipped, and so are new boards whose job pages return 404; those are checked again once a week, as companies switch their pages back on. On Greenhouse, a job whose page on the company's site is missing links to its Greenhouse application form instead, if that opens. On Ashby it links to the job view that Ashby's embed loads into the company's own careers page; a board can also carry its own link pattern (`job_link` in its settings) for a careers site that is built on Ashby's list.
- Staffing agencies are left out at the first check, by the company's name (`app/catalog/companies.py`). The rule can be wrong in both directions. `./dev aggctl status` shows how many.

Comments such as "02 §4" or "ADR-0015" point to design documents that aren't in this repository.

## Data and licences

The code is under the [MIT licence](LICENSE). The data isn't part of this repository:

- **Company lists:** `./dev aggctl import-seeds` reads lists in the format of [job-board-aggregator](https://github.com/Riley-Dorrington/job-board-aggregator). Those are under **CC BY-NC 4.0**: non-commercial use with credit. Don't commit them here.
- **Place names** come from [GeoNames](https://www.geonames.org/), CC BY 4.0, credited in the footer.
- **Exchange rates** come from the European Central Bank.
- **htmx** (`app/web/static/htmx.min.js`) is under the Zero-Clause BSD licence.
- The jobs belong to the employers that post them. Check each job system's terms before you open a site to the public.
