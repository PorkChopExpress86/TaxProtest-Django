# Protest report

From the comparables page the user opens "⚖ Protest Analysis". It shows an equity verdict
against the comparable median $/sqft, tax impact, assessment history, a $/sqft distribution
chart, and the comparable table. They can download the same evidence as CSV or PDF, or print it.

## Sub-features

- `protest-verdict`: the page shows either "Potential Equity Protest Case" or "At or Below
  Comparable Median".
- `protest-comparables`: the "Comparable Properties" table lists comparables scoring at least
  70.
- `protest-notices`: missing tax or history inputs show "unavailable" notices instead of
  numbers.
- `protest-history`: the "Assessment History" table shows each year's value, capped
  value, their changes and cap status, or why the year has no record.
- `protest-difference`: when the report year's value in the history is not the property record's, the
  page, CSV and PDF say so in the history notice.
- `protest-cap`: the Tax Impact card says whether a win at the comparable median would lower the
  taxable value for this year, and if not why. The CSV's last column and the PDF state the same text.
- `protest-csv`: "Download CSV" returns `text/csv`, one row per comparable, with score
  breakdowns.
- `protest-pdf`: "Download PDF" returns `application/pdf`.

## How to get to it (user POV)

- On a comparables page, click `⚖ Protest Analysis`: `/protest/<account>/` for Harris,
  `/brazos/protest/<prop_id>/` for Brazos.
- On the report: `Back to Similar Properties`, `Download CSV`, `Download PDF`, and a print
  button.

## Driving it with Playwright MCP

Preconditions:

- `verify.sh doctor` exits 0.
- On `/similar/HT0000000001/`, reached from a search.

- **Open.** `browser_click` with target `role=link[name="⚖ Protest Analysis"]`. The page lands
  on `/protest/HT0000000001/`, with h1 "Protest Analysis" and h2s "At or Below Comparable
  Median", "Tax Impact", "Comparable $/Sqft Distribution" and "Comparable Properties".
- **Verdict.** "At or Below Comparable Median" shows for the seeded subject. With identical
  assessed values, the subject's $/sqft is not above the median.
- **Distribution.** Harris draws the "Comparable $/Sqft Distribution" chart. At `?min_score=90`
  its one comparable leaves no spread, so the card shows a sentence instead: "The only comparable
  is assessed at $162.79/sqft. Your home is at $159.09/sqft. That is below the only
  comparable." Brazos shows a sentence like it at the default minimum score, and the chart at 52.
  A home priced outside the comparables' range is marked at that edge of the chart, with its side
  and price, such as "Your Home $175.00, above all comparables →". A home priced close to the
  average has "Your Home" on a row above "Avg", and at either end of the range the label stays
  inside the chart, beside its marker.
- **Notices.** The page says tax impact is unavailable until all matching-year jurisdiction,
  exemption and rate inputs are complete, and shows "Assessment history unavailable. Qualified
  property evidence remains available."
- **Cap explanation.** The Harris seed records no taxed value (`PropertyRecord.value`), so its Tax
  Impact card says "A win cannot be related to the taxable value for this year, because the
  property record has no market or taxed value." To see a capped home, set `value` below
  `assessed_value`, and add history rows whose latest `appraised_value` equals `value`, sits 10%
  above the year before and has `cap_account="Y"`.
- **CSV.** In the snapshot, the "Download CSV" link URL is `/protest/HT0000000001/export/?min_score=70`.
  `curl -s -D "$dir/protest.headers" -o "$dir/protest.csv" "http://127.0.0.1:18020/protest/HT0000000001/export/?min_score=70"`.
  The response is `200 text/csv`. The header row starts
  `address,similarity_score,similarity_label`, and the 4 data rows are 001, 003, 004 and 005
  Golden St with scores 97.2, 81.1, 81.1 and 79.4.
- **PDF.** Fetch the "Download PDF" link URL (`/protest/HT0000000001/pdf/?min_score=70`) with
  `-D`/`-o "$dir/protest.pdf"`. The response is `200 application/pdf`, and the file starts with
  `%PDF`.
  To see the layout, run `pdftoppm -png "$dir/protest.pdf" "$dir/protest"`: the Harris warning
  breaks over two lines and nothing passes the right margin.
- **Brazos.** Repeat from `/brazos/similar/BT0000000001/`. The report is at
  `/brazos/protest/BT0000000001/`, and its PDF returns `application/pdf`.

- **History.** Do this last: it replaces the history notice above. Run `verify.sh seed-history`
  and reload both reports. The PDF states the same years.

  | County | Year | First value | Its YoY change | Capped value | Its YoY change | Cap status |
  |---|---|---|---|---|---|---|
  | Harris | 2025 | $350,000 | 20.00% | $350,000 | 20.00% | Within cap, limit 20% |
  | Harris | 2024 | $291,667 | 4.17% | $291,667 | 4.17% | No cap applied |
  | Harris | 2023 | $280,000 | – | $280,000 | – | No cap applied |
  | Brazos | 2025 | $300,000 | 7.14% | $300,000 | 7.14% | Needs review |
  | Brazos | 2024 | $280,000 | – | $280,000 | – | Needs review |
  | Brazos | 2023 | Unavailable: did not pass data checks | – | – | – | – |
  | Brazos | 2022 | Unavailable: could not be retrieved | – | – | – | – |
  | Brazos | 2021 | Not yet assessed | – | – | – | – |

  The first value is headed "Market Value" for Harris and "Assessed Value (after any cap)" for
  Brazos, where it always equals the capped value. The Harris seed gives both the same amount; to
  see them differ, raise the 2025 row's `assessed_value`.

  The Brazos notice becomes "Assessment history gaps: 2022, 2023", and the Harris one goes away.
  The comparables page shows the same table with only the year and the first value, so reload it too for a
  change to the shared history partial.

- **Difference.** After `seed-history`, change the Brazos 2025 row's `assessed_value`, for example to
  310000, and reload. The Brazos report, its CSV and PDF, and its comparables page then print
  "Assessment history gaps: 2022, 2023. The 2025 values in the assessment history differ from the
  property values used in this report. Confirm the current values with the appraisal district." The
  Harris seed records no source year, so Harris prints no such sentence whatever its rows hold.

## Gotchas

- Before `seed-history`, Harris has no history table, and Brazos shows five "Not yet assessed"
  years under the "unavailable" notice.
- The seed has no Harris source year, tax rates or exemptions, so the Tax Impact numbers are always
  "unavailable" here. A change to them can't be proven until `scripts/seed.py` seeds those inputs.
  Report it as failed for that reason; don't skip it silently.
- The CSV and PDF links carry the page's `min_score`. Fetch the URL from the snapshot rather than
  a hand-built one, or you'll prove a different query.
- The PDF is small (about 2 KB) because the seed is tiny. Check the content type and the `%PDF`
  magic bytes, not the size.
