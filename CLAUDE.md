# PaperScanner

Finds published plant-composition data and saves each value with the quote that proves it.

## When the user asks to run the paper scan

Run it in the chat. You read the papers; there is no AI API.

1. `python3 chat/build_skill.py /tmp/ps/paper-scan.skill` (standard library only).
2. Read `/tmp/ps/paper-scan/SKILL.md` and follow it. Run the scripts from `/tmp/ps/paper-scan`.

- Start only when the user asks in this conversation. Never schedule it, and never start another batch without being asked.
- Do not enable or start the GitHub workflow `daily-scan.yml`, and do not run `main.py scan`. That is the older API version.

## When changing the code

- This repo is public. Never commit keys, connection strings, or the sheet and database IDs. Those go in `chat/ids.local.json` (git-ignored).
- The checking rules live in `src/extraction.py` and `src/units.py`. The chat version copies them at build time, so change them there only.
- Run `pytest -q`. Database tests need `TEST_DATABASE_URL` pointing at a throwaway Postgres: they erase it.
