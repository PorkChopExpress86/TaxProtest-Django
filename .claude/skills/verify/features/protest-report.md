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
  `/brazos/protest/<prop_id>/` for Brazos, `/brazoria/protest/<prop_id>/` for Brazoria.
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
  property record has no market or taxed value." The other cases need "Tax" below.
- **CSV.** In the snapshot, the "Download CSV" link URL is `/protest/HT0000000001/export/?min_score=70`.
  `curl -s -D "$dir/protest.headers" -o "$dir/protest.csv" "http://127.0.0.1:18020/protest/HT0000000001/export/?min_score=70"`.
  The response is `200 text/csv`. The header row starts
  `address,similarity_score,similarity_label`, and the 4 data rows are 001, 005, 003 and 004
  Golden St with scores 97.2, 81.7, 81.1 and 81.1.
- **PDF.** Fetch the "Download PDF" link URL (`/protest/HT0000000001/pdf/?min_score=70`) with
  `-D`/`-o "$dir/protest.pdf"`. The response is `200 application/pdf`, and the file starts with
  `%PDF`. Its second line names the district in full, such as "Source: Harris County Appraisal District
  (HCAD)".
  To see the layout, run `pdftoppm -png "$dir/protest.pdf" "$dir/protest"`: the Harris warning
  breaks over two lines and nothing passes the right margin.
- **Brazos.** Repeat from `/brazos/similar/BT0000000001/`. The report is at
  `/brazos/protest/BT0000000001/`, and its PDF returns `application/pdf`.
- **Brazoria.** Repeat from `/brazoria/similar/000000010013/`. The report is at
  `/brazoria/protest/000000010013/`, with the heading "Potential Equity Protest Case", $25.00/sqft above the
  median of $125.00/sqft and 3 comparables. Its CSV has 3 data rows, and its PDF returns `application/pdf`.

- **History.** Do this last: it replaces the history notice above. Run `verify.sh seed-history`
  and reload the Harris and Brazos reports. It adds nothing for Brazoria. The PDF states the same years.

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
  Harris seed records no source year, so Harris prints no such sentence until "Tax" below.

- **Tax.** Do this last too. `verify.sh seed-tax <market> <taxed> <unit value>...` records 2025 as the
  Harris source year, sets the subject's market and taxed value, and gives it one taxing unit per
  value, each at a 1% rate and without exemptions. Each run replaces the last. The comparable median is
  $381,701.35, so the verdict becomes "Potential Equity Protest Case" and the Tax Impact card, CSV
  and PDF show:

  | `seed-tax` | Current tax | Tax at median | Savings | Cap explanation includes |
  |---|---|---|---|---|
  | no values, or `500000 500000 500000 500000` | $10,000.00 | $7,634.03 | $2,365.97 | would lower the taxable value for this year |
  | `500000 370000 370000 400000` | $7,700.00 | $7,634.03 | $65.97 | one or more taxing units use a higher value |
  | `500000 500000 500000 300000 300000` | $11,000.00 | $11,451.04 | $0.00 | leave no estimated tax saving |
  | `500000 350000 350000 350000`, after `seed-history` | $7,000.00 | $7,634.03 | $0.00 | may limit the increase next year |
  | `500000 370000 400000 400000` | Withheld | Withheld | Withheld | already taxed on a value below market |

  `taxprotest/tests/test_verify_recipe.py` checks every row, so a change to these figures updates the
  table too.

  "Withheld" means that the three CSV cells are empty. The last row has no unit on the taxed value, so
  the card says "Missing", its unit table is empty, and the only warning is "The tax records for this year use a different property value than this report, so
  no tax estimate is shown. Confirm the current values with the appraisal district." The CSV and PDF say
  the same.

  After `seed-history` these reports also print the "Difference" sentence for 2025, because the history
  has a market value of $350,000.

## Gotchas

- Before `seed-history`, Harris has no history table, and Brazos and Brazoria show five "Not yet assessed"
  years under the "unavailable" notice.
- The Tax Impact numbers are "unavailable" for Harris until `seed-tax`, and always for Brazos and
  Brazoria. Brazoria also gets no history rows from any seed. No seed adds exemptions or a unit that
  covers part of a property. A change to one of those can't be proven until the seed scripts add those
  inputs. Report it as failed for that reason; don't skip it silently.
- The CSV and PDF links carry the page's exact `min_score`, also one with decimals. Fetch the URL from the snapshot rather than
  a hand-built one, or you'll prove a different query.
- The PDF is small (about 2 KB) because the seed is tiny. Check the content type and the `%PDF`
  magic bytes, not the size.
