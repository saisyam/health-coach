# health-mcp

Sleep, breathing, recovery and heart-health insights from your own wearable,
explained by a model running on your own computer.

- **Local only.** Your data goes from the vendor's API to your machine and
  nowhere else. No accounts, no analytics, no cloud model.
- **Patterns, not diagnoses.** It shows what changed against your own baseline
  and tells you when something is worth raising with a doctor.
- **The tools do the maths.** Summaries are computed in code, so a small local
  model only has to explain them.

> **Not medical advice.** health-mcp shows patterns in data from consumer
> wearables for general wellness. It does not diagnose, treat, cure or prevent
> any condition, and it is not a medical device or a substitute for a doctor or
> a sleep study. Wrist and ring sensors miss and smooth over events that
> clinical tests detect. Summaries and model answers can be wrong. Don't start,
> stop or change any treatment (including CPAP settings or medication) based on
> it. If you are worried about your health, talk to a qualified healthcare
> professional; in an emergency, call your local emergency number.

Providers:

- **Oura**: sleep, readiness, HRV, breathing disturbance index, cardiovascular age.
- **Google Health** (Fitbit, Pixel Watch): sleep stages, HRV, resting HR and
  **minute-by-minute SpO2 during sleep**, which Oura doesn't offer. Google drops
  minutes it judges invalid, so expect gaps.

Each provider's nights are stored separately: different sensors, different baselines.

## Tools

| Tool | What it returns |
|---|---|
| `sleep_night` | One night from every connected device: bed/wake, time to fall asleep, awake time and longest stretch, stages, heart rate, HRV, breathing rate, breathing or SpO2 measures |
| `sleep_trend` | Last 7 nights against your earlier baseline |
| `breathing_disturbances` | Breathing disturbance index by night, your usual level, nights well above it |
| `oxygen_night` | One night's minute SpO2 (Google): minutes below 90/88/85%, dips with clock times, by hour |
| `oxygen_trend` | SpO2 night by night (Google) |
| `log_cpap` | Save a night's CPAP results (usage, events/hr, seal, mask-offs, mask, when it came off) |
| `log_vitals` | Save weight, BP (pass every reading; it drops the first of three and averages), waist, body fat |
| `recent_logs` | Logged CPAP and vitals by day, with averages |
| `list_lab_files` | Lab reports in the person's labs folder and whether each is imported |
| `import_lab_report` | Reads a report with Docling: preview first, saves only with `confirm=True` |
| `lab_results` | Latest value per test with earlier values (same test and unit) |
| `today` | Today's date, so "last night" resolves correctly |
| `heart_health` | Lowest sleeping or resting HR and HRV by night, Oura cardiovascular age |

## Storage

One local DuckDB file (default `~/.health-mcp/health.duckdb`): a `raw` table of
every record as the vendor returned it, a `samples` table of minute readings
(SpO2, HRV), and a `nights` table of computed summaries, one row per person,
provider and night. Records are upserted, never deleted.

## Logging

Logged values are range-checked (a misread "12/85" is rejected, not saved) and
appended to DuckDB with a timestamp, so a correction never erases the earlier
entry. Set `HEALTH_MCP_CSV_DIR` to also update `<dir>/<person>/cpap.csv` and
`weight.csv`; existing rows and columns are kept and notes are appended to.

Chat in the terminal, with a local model (Ollama + Granite by default, or LM
Studio's server). Multi-turn, every tool call shown, and anything that writes
data waits for your approval:

    python -m health_mcp.chat
    python -m health_mcp.chat --api http://localhost:1234/v1 --model granite-4.2-8b-mlx

Or chat in the browser, with the same prompt, tools and model. The page is
served on 127.0.0.1 only, with Gradio's analytics and share links off and no
web fonts. When the model wants to save something, the page lists exactly what
would be written and waits for a Save button:

    pip install -e ".[ui]"
    python -m health_mcp.web                     # http://127.0.0.1:7860
    python -m health_mcp.web --model qwen3.5:4b

Run one model server at a time on a small machine: two copies of an 8B model
plus a long prompt can exhaust a 24 GB Mac's GPU memory.

Or ask a single question, with tool calls shown:

    python -m health_mcp.ask --people me "BP 131/88, 122/92, 122/88; CPAP 6:54, 0.7 events"

## Lab reports

    pip install -e ".[labs]"     # adds Docling (IBM, Apache 2.0), for PDFs and scans

Put C-CDA XML files, or single report PDFs (or DOCX, HTML, scans), in the person's labs folder
(`$HEALTH_MCP_LABS_DIR/<person>`, else `$HEALTH_MCP_CSV_DIR/<person>/labs`).
Docling extracts the tables on your computer, OCR'ing scans; the importer
finds the test, result, flag, units and reference-range columns and maps
common test names (HbA1c, LDL, ALT, vitamin D...) to one code so results
from different labs line up. The tools can't read files outside that folder.

**Best source: your portal's C-CDA export.** Most US patient portals (healow,
MyChart and others) can download your record as C-CDA / CCD XML ("download
my health record"). It holds every result with its LOINC code, unit,
reference range, flag and collection date, so nothing is guessed from page
layout, and it needs no Docling. One file can cover years of blood draws;
clinic vital signs are kept separate from home readings, urinalysis results
get their own codes, and results already stored from an overlapping export
are skipped.

Every import is previewed first; nothing is saved until confirmed. Re-importing
the same file is ignored. Docling downloads its models once; after that it
runs offline. From the terminal:

    python -m health_mcp.labs import report.pdf --person me          # preview
    python -m health_mcp.labs import report.pdf --person me --yes    # save
    python -m health_mcp.labs show --person me --test hba1c

Tests: `python tests/check_labs.py` (synthetic reports in `tests/fixtures`,
made with `tests/make_fixtures.py`).

## Evaluating models

    python -m health_mcp.eval my_cases.json --model granite4.2:8b --model qwen3.5:4b --repeat 3

Scores local models on fixed questions: the right tool and arguments, the
numbers the answer must contain, and claims it must not make (a diagnosis, an
invented comparison, one device's data credited to another). Write calls are
always declined, so an evaluation never changes stored data. Cases hold your
real values, so keep them outside the repository; `eval_cases.example.json`
shows the format. `--rescore` re-scores saved answers after you edit cases.

With Ollama, requests go through its native API with a 16K context
(`HEALTH_MCP_NUM_CTX`): its OpenAI-compatible endpoint ignores the context
size, and a fresh load gets 4096 tokens, too few for tool results.

## Connect

**Oura.** Register a free app at cloud.ouraring.com (My Applications) with
redirect URI `http://localhost:8765/callback`, then for each person:

    python -m health_mcp.auth login CLIENT_ID --person NAME
    python -m health_mcp.pull --person NAME --days 30

**Google Health.** In the Google Cloud console: create a project, enable the
Google Health API, configure the OAuth consent screen (External, Testing) and
add each person's Google account as a test user, then create an OAuth client
of type *Desktop app*. For each person:

    python -m health_mcp.auth login CLIENT_ID --person NAME --provider google
    python -m health_mcp.pull --person NAME --provider google --days 30 --spo2-dir ./spo2

While the app is in Testing, Google expires refresh tokens after 7 days, so
sign in again weekly (or publish the app).

Tokens live in the macOS Keychain. Sign in a second person from a private
browser window so Oura doesn't reuse the first login.

## Try it without an account

Oura's sandbox serves fake data; Google has no sandbox, so its check uses
synthetic data points shaped like the documented responses:

    cd src && python -m health_mcp.check && python -m health_mcp.check_google

## Status

Early. Oura works against its sandbox. Google Health has pulled a real night
from a Fitbit Air (2026-12-06). Runs on Python 3.10+ with mcp 1.x or 2.x; tested with LM Studio and Granite 4.2 8B (MLX, 4-bit).

## License

Apache License 2.0, see [LICENSE](LICENSE). Provided "as is", without
warranty of any kind; see the license and the disclaimer above.
