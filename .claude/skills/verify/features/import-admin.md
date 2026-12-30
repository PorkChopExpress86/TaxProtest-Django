# Import admin

In Django admin an operator queues a Harris import, watches its task, then reviews and applies the
candidate it held. A Celery worker does the work, so each page only reports that it was queued.

## Sub-features

- `import-queue`: "Re-download and run ETL pipeline" queues a full import. "Prepare only" stops it at a
  prepared candidate, and is refused together with "Skip load".
- `import-status`: the same page shows the last queued task's state, step and result.
- `import-review`: "Review coverage" approves or rejects a candidate that loses coverage. Approval does
  not publish. An approved candidate can still be rejected, which withdraws the approval.
- `import-apply`: "Apply qualified candidate" publishes a prepared or approved candidate.

## How to get to it (user POV)

- Log in at `/admin/`. Under "Harris County (HCAD)", open `Download records`, then
  `Re-download & run ETL pipeline`.
- `Import candidates` lists the candidates. Each one's page links to `Review coverage` and
  `Apply qualified candidate`.
- `Imports` lists every Import operation with its status, warnings and errors.

## Driving it with Playwright MCP

Preconditions:

- A new instance, and `verify.sh doctor` exits 0, which includes the worker.
- `verify.sh seed-admin`. It prints the login.
- Staged files: `scripts/harris-property-import.sh stage $(date +%Y) 420000 2400`. The seeded subject
  has 2,200 sqft until they are published.

- **Queue.** On the pipeline page tick "Prepare only" and "Skip download", then click
  `role=button[name="Queue ETL pipeline"]`. The list of download records shows "Queued ETL pipeline
  task … (skip_download=True, skip_extract=False, skip_load=False, prepare_only=True)."
- **Status.** Open the pipeline page again. Within a few seconds "Last Task" shows State `SUCCESS`, a
  Step that starts "Harris import prepared; published data unchanged", and a Result with
  `"status": "prepared"` and `"wrote_data": false`. `/similar/HT0000000001/` still shows 2,200 sqft.
  An import that publishes shows the Step "Pipeline completed" and a Result with
  `"status": "completed"` and its `operation_id`. One that fails shows State `FAILURE`, no Step, and
  the reason under Error.
- **Conflict.** Tick "Prepare only" and "Skip load" and queue. The page shows "Prepare only cannot be
  combined with Skip load, which prepares no candidate." and "Last Task" does not change.
- **Apply.** Open the newest candidate and click "Apply qualified candidate". Fill "Application
  reason" and click "Apply candidate". The list of imports opens. Open it again until the top row, an
  `apply`, is `published`. `/similar/HT0000000001/` now shows 2,400 sqft.
- **Review.** This needs its own new instance. After staging, make a tenth home searchable, which the
  staged files leave out:

  ```bash
  verify.sh exec python manage.py shell -c "from counties.harris.models import PropertyRecord; PropertyRecord.objects.filter(account_number='HX0000000002').update(is_data_ready=True)"
  ```

  Queue with "Skip download" only. The Step starts "Harris import awaiting_review". On "Review
  coverage" the search and comparable evidence lists "Lost, first 1 of 1: HX0000000002". Applying now
  fails with "Coverage review approval is required before publication". Keep "Approve coverage
  exception", fill "Review justification" and click "Record review decision". The candidate becomes
  `approved` and nothing is published until it is applied.
- **Withdraw.** Open "Review coverage" of the approved candidate again. It says "This candidate is
  approved. You can still reject it", and "Reject candidate" is selected. Fill "Review justification" and
  click "Record review decision". The candidate becomes `rejected`, and its "Coverage review history" has
  both decisions. "Apply qualified candidate" then fails and publishes nothing.

## Gotchas

- Leave "Skip download" unticked and the import downloads the real files from HCAD. The "Trigger GIS
  import" and "Trigger building import" buttons always download.
- `scripts/harris-property-import.sh apply` applies a candidate without the pages. Use it for a
  sequence of imports, not as proof that the pages work.
- The worker restarts when a source file changes, as `runserver` does, but first finishes the task it
  is running, on the old code. Edit no code while a task runs.
- The admin site's pages say "queued" also when the task then fails. The status and errors are in
  `Imports`. "Last Task" also shows them for the import you last queued from the pipeline page or with
  a "Trigger" button, not for an apply or a recovery.
