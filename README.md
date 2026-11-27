# Job alert bot (Data Analyst / Data Engineer / Data & AI internships)

Polls public job-board feeds every ~10 minutes and sends new matching postings
to your Telegram, with the apply link and a keyword check against your resume.
**It never applies for you** — you click the link and submit.

## 1. Telegram (5 minutes)
1. In Telegram, message **@BotFather** → `/newbot` → follow prompts → copy the **token**.
2. Open your new bot, press **Start**, send `hi`.
3. Locally: `export TELEGRAM_BOT_TOKEN=<token>` then `python job_watcher.py --get-chat-id` → copy the **chat id**.
4. Test: `export TELEGRAM_CHAT_ID=<id>` then `python job_watcher.py --test-telegram`.

## 2. Run it free on GitHub Actions
1. Create a **public** GitHub repo (public = unlimited free Actions minutes; your resume never goes in the repo).
2. Upload everything in this folder, including `.github/workflows/job-watcher.yml`.
3. Repo → Settings → Secrets and variables → Actions → add:
   - `TELEGRAM_BOT_TOKEN`
   - `TELEGRAM_CHAT_ID`
   - `RESUME_TEXT` (paste your resume as plain text; used only for the keyword check)
4. Actions tab → **job-watcher** → **Run workflow**.
   The first run silently records currently open postings so you aren't flooded; after that you only get *new* ones.

Notes: GitHub's cron can be delayed by several minutes at busy times, and may pause a
public repo's schedule after ~60 days of no activity (re-enable it in the Actions tab).
For faster polling, run `python job_watcher.py --loop 120` on any always-on machine.

## 3. Choose your companies
Edit `config.json` → `companies`. Slugs come from the careers URL:
- `job-boards.greenhouse.io/<slug>` or `boards.greenhouse.io/<slug>` → greenhouse
- `jobs.lever.co/<slug>` → lever
- `jobs.ashbyhq.com/<slug>` → ashby

The starter list is a guess: run `python job_watcher.py --check` to see which slugs work
and how many postings match, then delete the failures and add your own targets.
Also tweak `include_title_patterns`, `exclude_title_patterns` (senior/lead roles are excluded by default),
and `non_us_markers`.

## 4. When an alert arrives
1. Open the link and apply.
2. Tailor your resume first (about a minute):
   ```
   # put your resume in resume.txt (plain text), then:
   python tailor.py --url "<job link>"
   ```
   - Shows which posting keywords you already cover and which you don't.
   - With `ANTHROPIC_API_KEY` set (and `pip install anthropic`), writes `tailored_resume.md`.
   - Without it, writes `tailor_prompt.txt` — paste it into Claude chat.
   - It only rephrases what's truly on your resume and lists gaps for you to judge. Don't add skills you don't have.

## Coverage limits
Only companies on Greenhouse, Lever and Ashby are watched. LinkedIn/Indeed forbid scraping
and are not included. Greenhouse shows a last-updated time rather than the original post time.
