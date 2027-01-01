# Wildlife video automation

This Python 3.12 pipeline produces English wildlife Shorts with selective Long follow-ups.
The two publishing workflows share a concurrency group. Monday's first slot can select a
Long if there is a related public Short, an independent story and three distinct candidate
clips. A manual run of a publishing workflow can also upload. Use the regression checks for testing.

## Only Long

Use **Actions > Only Long > Run workflow** on main to produce one 5-8 minute landscape
video. This manual workflow has no cron schedule. It chooses a standalone wildlife question,
builds a fresh evidence map, and passes only a Long script through narration, media,
rendering, QA, thumbnail, SEO and upload. No prior Short or Monday slot is required.
It shares the publishing queue, upload privacy setting and retry ledger with other jobs.
A manual run can publish to YouTube. Use the offline regression suite for testing.

## Local verification

Install Python 3.12, FFmpeg with libass, FFprobe and the packages in requirements.txt.
The offline suite uses temporary folders, mock providers and synthetic FFmpeg footage.

```powershell
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
```

Keep API access, OAuth files and private reports out of Git. Use the existing local configuration
and the workflow secrets. Gemini is primary and only the free OpenRouter route is permitted as
fallback. Generation stops if neither works. Visual review needs a capable model. An unavailable
required review stops the run. The code does not change Google billing. The default speech
provider is Edge TTS with US English and word timestamps. Only configure ElevenLabs when already
authorized for use. Its timed endpoint is required for aligned captions.

## Production

1. Topic selection compares repeated public snapshots and recent channel signals. A US search
   region is a discovery filter. Country data is measured separately. The six experimental weights
   live in agents/_performance.py. Missing evidence lowers confidence.
2. Each research claim needs a matching excerpt and URL. Wikipedia is currently the automated
   reference. A matching quote and model review cannot independently establish scientific truth.
   Check the primary literature before using extraordinary measurements or medical claims.
3. Shorts target 30-50 seconds and Long narration 5-8 minutes. Each scene needs a source,
   checked footage, evidence references and a visual review. An intentional opening replay is
   marked explicitly. Speech timing, media, output files and metadata are bound to each script.
4. Each active format gets five independent title candidates. Only Long videos use a custom
   thumbnail. In combined mode both formats are checked before publishing starts.
5. Existing production privacy settings still apply. Without a configured upload status the
   uploader defaults to private. The workflow never runs from a development branch.

## Recovery

Before maintenance, preserve the last working Git revision and a private copy of the database.
Never reset live production history to an older snapshot. JSON append operations keep the
previous local file with a .bak suffix. If a file cannot be parsed, stop, compare the backup
and the latest run artifact, and restore only verified missing records.

Each attempted format records an intent in database/publish_state.json before insertion.
On Actions each checkpoint must push to main. The next state records the returned ID before
thumbnail work. A retry skips completed formats. An ambiguous request needs reconciliation.
A rerun of the entire hosted job after a publish attempt is blocked. Recover the exact run
history and use the original assets for any pending format. Never start a new insert to
discover whether an earlier one succeeded.

- For an existing remote video, verify the channel, ID, time and content in Studio.
  With read-only Analytics access, run
  `python agents/upload_agent.py --reconcile INTENT_KEY VIDEO_ID` in the matching checkout.
  The tool also checks the remote channel, title and any saved ID.
- For a pending Long thumbnail, restore the matching thumbnail from the run artifact and use
  `python agents/upload_agent.py --retry-thumbnail INTENT_KEY`. The saved digest must match.
- Keep the confirmed ledger and uploads history together when syncing recovery changes.
  The tool never guesses the identity of an uncertain upload.

## Measurement

The public weekly growth report shows upload-log matches and separately labelled title estimates.
Run `python agents/growth_agent.py --refresh` for public totals. The optional local
`--include-income` report requires the private owner configuration.

For the private inventory use `python agents/channel_analytics.py` locally with the authorized
read-only login. Run daily to build a history. The export remains in reports/private.
The report records the latest processed Pacific day, country coverage, traffic sources, available
retention curves and opening experiments. Day 2 and day 7 include the publication date.
Missing days are left empty. Compare similar durations, pillars and sample sizes.
The older analytics_agent.py provides a local per-video export. Strategy suggestions need review.

An optional private CSV at reports/private/studio.csv accepts these columns:

```text
video_id,start,end,impressions,ctr_percent,shown_in_feed,stayed_percent,returning_viewers
```

Use ISO dates, plain numeric percentages and blank fields for unavailable data. Leave video_id
blank for channel-level results. Never estimate swipe choice from engaged views divided by views.

## Rollback

Pause affected publishing while investigating. Revert the release's code and workflow changes
without removing production data, including the publish ledger. Reconcile remote IDs and test
both formats offline before resuming. Public workflow success alone does not establish
audience improvement.
