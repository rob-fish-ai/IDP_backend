# How the IDP Audit Engine Works

_Status of the engine as of 21 December 2026 (commit `ebecff5`)._

The IDP audit engine reads affordable-housing certification packets and
tells Cartograph what is in them, what is missing, and what does not add
up. Cartograph tells the engine when a case is ready; the engine fetches
the packet, reads every page, extracts the household, income, asset and
certification figures with page references, compiles findings, answers the
case's checklist, and delivers a signed result to Cartograph's ingest
endpoint. Reviewers judge the result in Cartograph, and their verdicts come
back to the engine so its accuracy can be measured.

This document describes the engine as it runs in production today. It is
written for engineers and technical stakeholders who need to understand
what the engine does and how, without reading the code. The wire contract
is specified in `deliverables/01_endpoints_and_auth.md` and
`deliverables/02_ingest_payload_contract.md`, the checklist coverage in
`deliverables/05_checklist_coverage_map.md`, and the field-by-field
mapping in `deliverables/06_payload_field_map.md`. This document explains
the machinery behind those contracts and records where the engine departs
from them.

**Contents**

1. Design principles
2. System at a glance
3. The integration contract
4. The life of a case
5. Getting the packet
6. Reading the pages
7. Understanding the packet
8. Income analysis
9. Findings and the rule families
10. Answering the checklist
11. Confidence scoring
12. The payload, field by field
13. Delivery, failure and the feedback loop
14. Operations
15. Quality assurance
16. Agreed with Cartograph but not yet built
17. Known limitations
Appendix A. Settings
Appendix B. Module map
Glossary

---

## 1. Design principles

Five rules shape every part of the engine.

1. **Nothing is inferred.** A value the documents do not state is `null`.
   The engine never fills a blank with a guess, a default or a value from a
   different case.
2. **Every figure has a page.** Extracted amounts, dates and names carry the
   page they were read from, and an amount that cannot be found on its own
   pages is marked as such rather than delivered as fact.
3. **The printed name is never changed.** Where Cartograph holds reference
   data (its employer and bank directory, its existing records), the engine
   suggests a link beside what it read and lets Cartograph decide.
4. **Failures are reported, never swallowed.** A case that fails before
   delivery (a document that cannot be fetched, an extraction that errors,
   a worker that dies, a restart that cannot be resumed) produces a
   `status: failed` delivery with an error code. A case that fails *at*
   delivery (the POST raised, the ingest rejected it, or no environment
   is configured) is recorded as `comparison_failed` on its job row and
   nothing is sent, because the channel that failed is the one that would
   carry the report. Section 13 lists both sets.
5. **Everything that is not sent is written down.** Values the payload
   cannot carry, vocabulary that does not map, and rows that fit two
   candidates equally all land in the payload's `warnings` list and the
   engine log.

Two further rules were agreed with Cartograph and hold throughout:

- **Cartograph computes the authoritative income.** The engine sends the
  raw pay stubs, verifications and EIV rows, and beside them its own
  reading: each income record carries `annual_income` and a `calculation`
  block (the method, the figure, the working, and the alternative methods'
  figures). Cartograph runs its own calculation on the raw rows and that
  figure drives its totals; the engine's is there for the reviewer to
  compare, and a material divergence is also a finding. The engine writes
  no record row of its own for a calculation.
- **Go-forward only.** Reference data such as the directory is applied to
  the current packet. The engine does not revisit records that landed
  under earlier builds.

---

## 2. System at a glance

```
Cartograph (Heroku)                                 IDP engine (RunPod pod, one FastAPI process)
──────────────────                                  ─────────────────────────────────────────────
POST /integration/case  ─────────────────────────►  verify HMAC → deduplicate → store request
  case_ref, presigned document URLs,                → place in the intake line → answer 202
  cert type, program, checklist rows,                       │
  existing-records manifest, directory,                     ▼   at most N cases at once (N = 4 in production)
  verification methods, rent contract                1. fetch documents, assemble one packet, keep it
                                                     2. render pages, OCR (three tiers), quality flags
                                                     3. classify and group pages into documents
                                                     4. extract household, certification, income, assets
                                                     5. calculate income, cross-check, compile findings
                                                     6. score every field; answer the checklist
                                                     7. build the payload in Cartograph's vocabulary
POST /webhooks/runpod_ocr_results  ◄──────────────   8. signed POST of the result (or of the failure)
POST /integration/import_result  ────────────────►  stored on the job row
POST /integration/findings_feedback  ────────────►  verdicts and corrections stored per finding and record
GET  /health                                        status, build commit, environments, disk
```

**Runtime.** One uvicorn process serving the FastAPI application, kept alive
by a small shell supervisor (`scripts/engine.sh`) that a pod boot hook
starts. Inside the process run three background threads besides the HTTP
handlers: the **intake pool** that audits cases, the **resume thread** that
re-runs cases interrupted by a restart, and the **maintenance thread** that
sweeps retention and watches for stuck jobs.

**State.** A SQLite job store holds one row per case per environment in
`audit_jobs`: the raw request as received, the state, timestamps, the
extraction result, the delivered confidence, the findings text, the
checklist rows read from the request, Cartograph's delivery response and
its import result, and a flag for a re-run requested mid-run. Two further
tables hold what comes back: `finding_feedback` (reviewer verdicts and
hand-added findings) and `record_corrections` (stubs and statements a
reviewer corrected by hand). The kept packet and the result JSON live under
the output folder, each with its own retention window.

**Models and services.** Extraction and page classification run on Claude
Sonnet 5 through the Anthropic SDK, with strict JSON schemas and one retry
policy. Text comes from a DeepSeek-OCR service (first tier), a GLM-OCR
service (second tier) and Claude vision for pages neither reads well.
Targeted image reads (signature pages, the race-and-ethnicity form, pages
with suspected content loss) also use Claude vision. The OCR services are
co-located with the engine on RunPod, since every page image travels to
them.

**Hosts.** One production pod serves Cartograph's production environment,
configured as the single environment `prod`; a staging environment would be
a second entry in the same setting. A development pod runs the same code
for testing and is not a deliverer. Each Cartograph environment has its own
pair of secrets and its own ingest URL; the engine tells them apart by
which secret verifies the inbound request.

---

## 3. The integration contract

### 3.1 The six flows, and which are implemented

The endpoints deliverable defines six flows between the two systems.

| # | Flow | Direction | Status |
|---|---|---|---|
| 1 | Trigger: a case is ready | Cartograph → Engine | Implemented. `POST /integration/case`. |
| 2 | Documents: fetch fresh signed URLs | Engine → Cartograph | Not implemented. The engine fetches the URLs in the notification as its first act, so they need only outlive the wait in line; the kept packet covers a resume. |
| 3 | Ingest: deliver the result | Engine → Cartograph | Implemented. Signed POST to the environment's ingest URL. |
| 4 | Result callback: how the import went | Cartograph → Engine | Implemented. `POST /integration/import_result`. |
| 5 | Reconciliation: poll for missed triggers | Engine → Cartograph | Not implemented. A notification lost in transit relies on Cartograph's retry. |
| 6 | Findings feedback: reviewer verdicts | Cartograph → Engine | Implemented. `POST /integration/findings_feedback`. |

### 3.2 Authentication

Both directions sign the raw request body with HMAC-SHA256:

```
signed       = "{timestamp}.{raw_body}"
X-Timestamp  = unix seconds
X-Signature  = HMAC_SHA256(secret, signed).hexdigest()
```

An inbound request is verified against every configured environment's
callback secret. The one that verifies names the environment, and the
result goes back signed with that environment's ingest secret to that
environment's URL. Job rows are keyed per environment, so a staging run of a
case never collides with the production run of the same reference. The
engine fails closed: no configured environment, missing headers, a
timestamp more than 300 seconds off, or a signature that matches nothing
all return 401. The signature covers the exact bytes sent.

### 3.3 The case notification

`POST /integration/case` carries:

| Field | Purpose |
|---|---|
| `case_ref` | Cartograph's job reference. Required, and the only routing field. |
| `documents[]` | Presigned URL per document, with optional `filename`, `job_document_id`, `document_class`. Required, at least one. |
| `cert_type`, `program` | Cartograph's certification type and funding program. |
| `job_id`, `community_id`, `unit_number`, `effective_date` | Echoed into the payload's target and used as context. |
| `requirements[]` or `checklist_rows[]` | The checklist rows, in either shape Cartograph sends. |
| `existing_records_manifest` | The members, income and asset records Cartograph already holds, so the payload can carry their ids back. |
| `rent_extraction_contract` | Cartograph's statement of how it wants rent figures. Recorded, not interpreted: every rent figure goes out with its source regardless. |
| `verification_methods` | The DOB and SSN proofs the program accepts, as `{"dob": [...], "ssn": [...]}`. |
| `directory` | The part of Cartograph's employer and bank directory that concerns the case, with `scope`, `cap`, `total_entries` and `entries[]`. The engine reads `scope` (for the log) and `entries[]`; `cap` and `total_entries` are accepted and not used. |

Unknown keys are logged and ignored, never rejected. The raw request is
stored on the job row. Cartograph's certification types (`initial`,
`annual`, `interim`, `ar_self_cert`) are translated to the engine's (`MI`,
`AR`, `IR`, `AR-SC`); an unrecognised value is ignored and the type is read
from the documents.

The endpoint does nothing expensive. It answers 202 with one of four
statuses:

| Status | Meaning |
|---|---|
| `accepted` | The case joined the intake line. |
| `already_in_progress` | The case is being worked and the request repeats the stored one (same documents, rows, program and methods; presigned links may differ). |
| `rerun_scheduled` | The case is being worked and the request differs. The new request is stored and the case runs again against it when the current run ends. |
| `already_delivered` | The case was delivered within the repeat window (two hours by default) and the request names the same documents. Nothing is audited again. |

### 3.4 The two callbacks

`POST /integration/import_result` is Cartograph's report of how its import
went: records created and updated, checklist notes written, warnings, and
whether the case reference matched. It is stored as JSON on the job row
(re-serialised, not the raw bytes), because a case delivered and then
rejected on import would otherwise look identical to one that imported
cleanly. A body carrying `event_type: findings_feedback` (or `event`) is
routed to the feedback handler instead.

`POST /integration/findings_feedback` accepts one case (`case_ref` or
`job_id`, `scan_id`, `verdicts[]`, `manual_findings[]`) or Cartograph's
nightly batch envelope (`cases[]`, with `finding_verdicts` and
`missed_findings` mapped onto the same names). Verdicts (`valid` or `invalid`, with a reason) land
in `finding_feedback` keyed on case, source, finding key and description; a
later verdict on the same key replaces the earlier one. Rows under
`paystubs[]`, `bank_statements[]` (or `statements[]`), `records[]` or
`corrections[]` that carry `manually_corrected` and an id land in
`record_corrections`: the stubs and
statements a reviewer had to fix by hand, which is where the engine's
reading needs work.

### 3.5 Health

`GET /health` needs no authentication and reports the status, the
application version, a `build` block (the commit the running process
started from, its commit time, and the process start time), the Cartograph
environments served (per environment the ingest host, whether it is
`deliverable` and whether it `verifies` inbound calls; never a secret) and
which is the `default_environment`, free disk where the engine writes, and
the job store's size. Because the build is read once at start-up, a host that
has pulled new code but not restarted still shows the commit it is actually
serving. A deploy is therefore confirmed from this call alone.

Interactive API documentation (`/docs`, `/redoc`, `/openapi.json`) is
served only when debug mode is on.

---

## 4. The life of a case

### 4.1 States

| State | Meaning |
|---|---|
| `queued` | Accepted, waiting for a worker. |
| `extracting` | Fetching, reading and extracting. |
| `extracted` | Extraction stored; the payload is being built and delivered. |
| `done` | Delivered. The row carries the confidence and the findings text. |
| `extraction_failed` | The audit errored, a document could not be fetched, or the worker died. |
| `comparison_failed` | Delivery failed, was rejected by the ingest, or delivery is not configured. |

A row in the first three states is *owned* (a retired `comparing` state
is still counted as owned so that rows written by an older build resume).
The intake keeps a heartbeat
on waiting rows and the audit touches the row as it works, so the watchdog
measures silence rather than elapsed time. A 119-page sideways-scanned
packet that legitimately takes forty minutes is not mistaken for a dead
worker.

### 4.2 Bounded intake

Cases are audited by a fixed pool of workers, in arrival order. The bound
is also the memory guard: a packet in flight holds its rendered pages, and
the pod has a fixed amount of memory. Cases beyond the bound wait in the
line with their heartbeat maintained. Production runs four workers and has
cleared bursts of thirteen notifications in three minutes without error.

### 4.3 Resume after a restart

At start, every owned row is claimed and run again from the request as it
was received, in arrival order. The kept packet stands in when the
presigned URLs have expired. A row with no stored request is failed with
that reason and Cartograph is told. A restart therefore costs the in-flight
cases a re-run, not a loss.

### 4.4 Re-notification while a case is running

Cartograph often re-sends a case as documents are added. If the new request
is the same as the stored one, the engine answers `already_in_progress` and
does nothing. If it differs, the new request replaces the stored one and the
case is audited against it once the current run has finished and delivered,
or from the new request directly if the case was still waiting in line.
Both deliveries import; the later one updates in place because finding keys
and record links are stable.

### 4.5 Repeat guard

A notification for a case already delivered within the repeat window,
naming the same documents (compared on document id, filename and class,
since the presigned URL is minted afresh on every send), is answered
`already_delivered`. A different document list, a failed case or an older
delivery is a deliberate re-run and is audited.

### 4.6 Watchdog

An owned row whose heartbeat has not moved for the watchdog interval
(thirty minutes by default) is failed and Cartograph is sent a failure
with code `engine_error` asking it to re-notify.
This is the backstop for a worker that died without reporting. The engine
does not re-run such a case itself.

---

## 5. Getting the packet

1. **Fetch.** The documents are fetched from their presigned URLs as the
   first act of the audit, so the links need only outlive the wait in the
   intake line. A URL that returns an error fails the case immediately with
   `document_unavailable`; in practice Cartograph re-sends within a minute.
2. **Assemble.** Each attachment is typed by its first bytes, never by its
   filename. PDFs contribute their pages; images (PNG, JPEG, GIF, TIFF,
   BMP, WebP) become one page each; anything else is left out with a
   warning that reaches the payload. The parts are merged into one PDF in
   the order sent, with per-attachment page spans so a figure can be traced
   to the request document it came from (`job_document_id`).
3. **Keep.** The merged packet is kept on disk for the retention window
   (fourteen days by default, with a size cap), because every contested
   finding has needed the rendered page. The per-job work directory of page
   images and OCR text is deleted when the job ends.

---

## 6. Reading the pages

Reading is layered so that no single reader's failure becomes the result.

**Render.** Every page is rendered with PyMuPDF at 200 DPI. The colour
render is kept for vision reads, and the PDF's own text layer is kept when
it has one and discarded when it is a scanner's own OCR. The image is
preprocessed with OpenCV to a bounded size for OCR, in parallel.

**Tier 1: DeepSeek-OCR.** Pages are read several at a time (four by
default; production reads five). Each result carries a quality score and
service flags.

**Rotation probe.** A page whose content is landscape but whose text came
back implausible is re-rendered at 90° and 270° and read again; the
orientation that scores decisively best replaces the page. This exists
because the OCR service hallucinates plausible tables on sideways scans
rather than failing: a sideways HUD 50059 once came back as 35 KB of
invented content at a good score.

**Tier 2: GLM-OCR.** Pages still unreadable after the probe go to the second
service, whose score and flags pass through unchanged. The better of the
two reads is kept.

**Tier 3: Claude vision.** A page is re-read from its image when its quality
score is below the threshold (0.5), when the service flagged its own
output, when the text is a decoder loop or mostly a repeated short pattern
(a barcode read as characters, a benefit letter that came back a third
`I1I1I1…`), when the page's ink density implies far more text than OCR
returned, when numbers on an amount page came back broken, or when a page
prints the headings of a bank statement (beginning balance, deposits and
additions, ending balance) with almost no money figures beside them, which
is a statement whose amount column the read lost. The better read is kept,
and which one was kept is recorded; for a statement whose amounts were
lost, a shorter vision read is kept beside the OCR text rather than
discarded.

**Text layer checks.** The embedded text layer is compared with the OCR
read. A garbled scanner-generated layer is discarded; a disagreement is
flagged.

Every job stores per-page OCR quality, fallback provenance and
suspected-content-loss flags (`page_ocr` in the extraction result), so a
misread can be traced to the page and the reader.

---

## 7. Understanding the packet

### 7.1 Pre-filter, classification and grouping

Pages with no text at all are dropped. Every other page, including
watermarked and low-quality ones, goes forward with its OCR flags.

One model call then reads a short snippet of every live page and assigns
each a canonical document type from the engine's taxonomy and a category
(`include`, `compliance` or `ignore`), grouping the pages of multi-page
forms in the same call. A packet of more than 120 pages with text is
classified in parts of that size, in page order; each part is told how
the previous one ended, and a document cut by the boundary is joined back
into one group. There are no keyword rules in this step. The
taxonomy names 89 document types in eight families. Three certification
forms (LIHTC TIC, HUD 50059, RD 3560-8; a second, older copy of one is
marked `(Previous)` rather than being its own type). Fourteen income
documents (pay stub, VOI, EIV income report, Work Number report, SSA, VA
and pension letters, TANF and public-assistance verifications, child
support, disability, gift, self-employment, HomeBASE). Six asset documents
(bank statement, VOA, investment statement, life insurance policy, real
estate verification, Direct Express verification). Nine household
documents (Social Security card, birth certificate, driver's license or
state ID, passport, naturalization or immigration document, other identity
document, student status certification, owner and family summary sheets).
Nine declarations (application or housing questionnaire, zero-income,
no-asset, asset and debit-card self-certifications, disposal of assets,
child support or alimony affidavit, unemployment affidavit, EIV income
report confirmation). Two lease types (lease agreement, HUD model lease).
Thirty-one compliance forms (the 9887 package and its cover and fact sheet,
92006, race and ethnic data form, citizenship declaration, EIV
acknowledgement and existing-tenant search, lease addenda including LIHTC
and VAWA, HOME release and lease compliance, HOTMA note, the three
recertification notices, notice of rent change, lead-based paint, releases
and authorisations, and others). Fifteen ignore classes (blank pages and
forms, cover and fax sheets, correspondence, receipts, screening and
inspection reports, the staff income calculation worksheet, certification
review reports, trial certification summaries, the HUD 92458 rent
schedule, `Unknown`, `OCR Failed`). Pages in the ignore family reach no
extractor.

A deterministic pass follows. Certification forms carrying two different
effective dates are force-split, the older marked `(Previous)` and set
aside for the interim-delta read. A packet holding only the prior year's
form promotes it to the form of record with a finding. Forms whose printed
title disagrees with the model's label are relabelled by title, and
HUD-only forms found in a non-HUD packet are demoted.

Total classification failure raises an error that the job layer retries. It
never produces an all-`Unknown` audit.

### 7.2 Routed extraction

Each extractor sees only the document types it needs, through the
taxonomy's routes, and skips the `ignore` category:

| Extractor | Reads | Produces |
|---|---|---|
| Demographics | Certification form, application, member forms | Household members: names, DOB, SSN, relationship, student and disability flags, gender, email, cell phone |
| Certification | The current certification form | Effective and move-in dates, type and form, unit, household size, rents by definition, utility allowance, assistance, income and asset totals, signatures |
| Income | Pay stubs, verifications, benefit letters, EIV and Work Number reports, the certification's income lines | Verification records (one per source) with pay stubs nested |
| Assets | Bank statements, verifications of deposit, asset worksheets, the certification's asset lines | Asset records with statements and VOA nested |
| Previous certification | The `(Previous)` form | Prior figures for interim comparison |
| Questionnaire | Income and asset questionnaires | Disclosures and affirmative responses to validate |
| Race and ethnicity | The HUD-27061-H form image, else the 50059 columns | Per-member race and ethnicity in HUD's vocabulary; unticked is `null` |
| Signature check | The certification's signature page image, on every case | Wet-signed, blank, or draft watermark; the vision verdict replaces the text read in both directions |

Model responses are strict JSON against schemas; a truncated or malformed
response is a retryable error, never a partial result. A reply that is not
JSON is asked for once more with the reply quoted back and the rule that a
blank or unfilled form is an empty object, not an explanation; prose twice
fails the call, so a page that could not be read is never passed off as a
page with nothing on it. The response budget is sized so that thinking
tokens and asset-heavy packets both fit.

### 7.3 Second reads and provenance

Model extraction is not deterministic, so the engine asks again where it
matters. The demographics and certification extractors re-ask for critical
fields the first pass left null (one retry, failures swallowed so first-pass
data is never lost). The income extractor re-reads a page from its image
when OCR dropped a value. An asset document that prints figures but produced
no record gets a second read, and a record returned without any figure is
not kept.

Provenance is enforced after extraction: an amount that cannot be found on
the pages it claims to come from is dropped from the record (set to
`null`) and its evidence marked "not on page", so the record survives
without the unsupported figure. Redacted values
are noted rather than reported as missing. Required certification fields
the model left blank are recovered from printed labels where the arithmetic
of the form settles them.

### 7.4 Reconciliation

The extracted records are reconciled before anything is calculated:

- **Identity.** Claims about each member's name, DOB and SSN are collected
  from every document that states them, weighted by the document's
  authority (the certification form first). A surname read one edit away
  from the certification's spelling is snapped to it; a conflict between
  documents is a finding.
- **Members.** One person read as two roster members (a first name that
  is a prefix of the other, "Brit" and "Brittany", or one letter off, with
  the same surname; a hyphenated surname printed two ways) is merged with
  a finding. Relationships are normalised to Cartograph's vocabulary, with
  age at the effective date settling child-or-adult ambiguity.
- **Pay stubs** are matched to their income source by employer name and
  member, with fuzzy matching for abbreviations and misspellings; orphan
  stubs reconstruct a source when none was read.
- **Income sources.** Duplicate reads of one source are merged. Benefit
  records for the same payer and member are folded together; self-declared
  duplicates collapse onto the verified record; household-level sources are
  merged. Declared and verified income are reconciled against the
  certification's own lines. A verified figure that exceeds the
  certification's total, and comes within 2% of a certified line once its
  leading digit is dropped, is read as a dollar sign taken for a digit and
  corrected, with the printed value kept in the evidence.
- **Assets.** Duplicate reads of one account are treated as one account at
  reconciliation, so the certification's asset line attaches to the same
  record as the statements. Combined statements covering several accounts
  yield one record per account, with the account number null when a
  section cannot be tied to one.
- **Rent figures.** Where the packet holds a dated rent source more
  recent than the certification form (a notice of rent change, for
  instance), its tenant, contract and gross rent replace the form's where
  they differ, and the replacement is logged.

---

## 8. Income analysis

For every income source the calculator lines up the methods the documents
support, in an order of preference set by the source's type, and takes the
first that yields a plausible annual figure as the primary. A figure
implausible for the income type is recorded as rejected and the next
method is tried. One further method is always computed afterwards as an
audit row, never as the primary: the year-to-date figure.

| Method | Basis |
|---|---|
| `paystub-based` | Current-period gross averaged over the stubs, times the pay frequency inferred from pay dates or printed periods |
| `voi-based` | Rate × hours × frequency from the employer's verification, with overtime where printed |
| `history-based` | Wage-history rows (EIV, Work Number) annualised by their inferred periodicity |
| `self-declared` | The declared amount × its stated frequency |
| `ytd-based` (audit) | Year-to-date gross divided by the elapsed fraction of the year, from the verification's YTD or the stubs' |

Benefit income runs the same methods in a fixed-monthly mode (the monthly
amount × 12) rather than as a method of its own. Methods that disagree
beyond tolerance produce a finding, as does an audit YTD figure that
diverges from the primary. Annual figures implausible
for the income type are flagged. Where the certification's own total
disagrees with the sum of sources, the finding says by how much and on
which side.

**Income that has stopped is a finding, not an income record.** Three
guards keep past earnings out of current income:

- *Stale wage history.* Evidence older than fifteen months before the
  effective date is marked historical.
- *History-only sources.* A verification that prints only past quarters
  and no current rate is historical.
- *Ended employment.* A job whose termination date falls before the
  effective date, with no pay stub dated after it, is historical. A stub
  after the termination date, or an Active status beside it, contradicts
  the date and the record is kept with its status as read.

Every historical source is excluded from the current-income comparison
and from the score and reported as a finding for staff to confirm. The
history-only and ended-employment sources are also withheld from
`income_records`, with a warning naming what was withheld, because
Cartograph totals what it receives. A source that is merely stale (older
than fifteen months, but carrying a current rate) is still sent as a
record, with its calculation marked historical, since the rate is what the
documents say and the reviewer decides whether it still applies.

Employment status on sent records uses Cartograph's three values: `Active`,
`On Leave`, `Terminated`. A Work Number "Inactive" maps to `Terminated`;
prose that fits none of the three is dropped with a warning.

---

## 9. Findings and the rule families

Findings are the engine's statements about the file. Each one is delivered
with:

| Field | Meaning |
|---|---|
| `finding_key` | Stable identity: derived from the code and the subject, never random |
| `code` | The rule that fired, such as `CERT_SIGNED_AFTER_EFFECTIVE_DATE` |
| `category` | `unit_rent`, `household_member`, `income`, `asset`, `expense` or `file_review`, mirroring Cartograph's grouping |
| `subject_type`, `subject_label` | What it concerns (a member, a source, an asset, a document, the certification) and its printed name |
| `member_ref` | The household member, where the subject is one |
| `label`, `description` | The finding's title and its text, with figures and the section of the audit guide it rests on |
| `result` | `compliant`, `non_compliant` or `na` |
| `assignment` | Who acts: `internal`, `client`, or `procedural_issue` |
| `resolution_type` | `presence_only` (a document arriving settles it) or `recalculation` (figures must be recomputed once it does) |
| `correction_required` | What correction to the file is needed, as text |
| `pages` | The pages in the packet the finding rests on |
| `disputes_extraction` | Whether the finding casts doubt on an extracted value (section 9.2) |

Findings carry no confidence of their own and no checklist item code.

**Stable keys.** A re-audit of the same packet produces the same key for the
same problem, so Cartograph upserts in place and a reviewer's resolution
survives. Rewording a finding's text does not break the link; changing its
subject correctly produces a new finding. Findings are deduplicated before
delivery.

**Category is set by the rule.** Each finding's category comes from the
rule family that raised it. Sending the checklist item code instead, and
letting Cartograph's template row decide the category (the same item sits
under `file_review` at one community and `general_requirements` at
another), was discussed and is still open in the checklist coverage
deliverable; it is not built.

### 9.1 The rule families

| Family | What it checks |
|---|---|
| Completeness | Required compliance documents by program and certification type; required fields on the certification form; household size against the roster; amounts printed on the certification that no record accounts for |
| Certification-type rules | Move-in packets need the application, the citizenship declaration, the race and ethnic data form and the owner summary; annual recertifications their own set; self-certifications are not asked for wage documents they never carry; an interim carries one informational notice that review is scoped to the change that triggered it |
| Signatures | The certification is signed and dated; a signature more than 14 days after the effective date is flagged for the reviewer, and one more than a year before it is treated as a misread date; the signature verdict and the signature date must agree with each other (a "not signed" that carries a date, or a "signed" with none, is a conflict between the engine's two reads, not a statement about the household); forms that must be signed are present. Where no page can be checked the finding says "verify visually" instead of a false count |
| Cross-document consistency | Certification totals against the sum of sources (exact, minor difference, mismatch, nothing extracted); declared against verified income and assets; member identity values that differ between documents; rent fields that do not add up; rent assistance against the lease; asset worksheet rules; confirmation reports; a bank statement present in the packet from which no balance could be read (the account is withheld as a record and reported instead) |
| Duplicates | Income read twice, the same employer twice, a member twice (by DOB, by SSN) |
| Known misread patterns | An SSA letter read as both pay stub and verification; a calculation worksheet read as a verification; a pay stub attributed to fixed income; a pay-stub amount that cannot be what it says; self-certification source of truth |
| Special scenarios | Members without an SSN; student status contradictions; SSA overpayment indicators in benefit letters; HUD 9887 and 9887-A completeness; cryptocurrency assets (no standard verification exists); a possibly homeless applicant |
| Questionnaire | A "yes" disclosure with no matching record; affirmative responses validated against the extraction |
| Income calculations | Methods that disagree, YTD divergence, implausible annual figures, historical sources |

Two rules apply across all families. **Signature items mean "present", not
"signed"**: handwritten signatures do not survive OCR, so for supporting
forms the engine reports presence and only the certification form carries a
signature verdict. **HUD rules fire on HUD files**: one test decides whether
a packet is a HUD file (the funding program Cartograph sends, or a current
HUD 50059 in the packet), and the rules for members without an SSN, the
required HUD forms (the 9887 package, the acknowledgement of receipt, the
citizenship declaration, the race and ethnic data form) and the demotion
of HUD-only labels in a non-HUD packet all use it; a tax-credit packet
owes none of them.

### 9.2 Findings that dispute the extraction

A set of codes is marked as *disputing the extraction*: a certification
total the sources do not sum to, two methods that disagree, a source
attributed to nobody on the roster, the same income read twice, an amount
not found in the source, a member merged. These are evidence about the
reliability of the values involved, and the scorer reads them (section 11).
A missing-document finding is deliberately not in that set: an incomplete
file says nothing about whether what is there was misread.

---

## 10. Answering the checklist

### 10.1 Mapping rows to documents

Each checklist row Cartograph sends is mapped to one taxonomy label: by form
number first (`HUD9887`, `9887a` and `9887-A` read alike), then by a label
or alias printed in the row, then by words in common. Rows phrased as a kind
of document rather than one form ("Benefit or Budget Letter", "Lease
Provided", "Lease Term and Signature Pages", "Asset under 50,000 Form",
"EIV Acknowledgment Form", "HUD Brochures", "Lead Based Paint Disclosure",
"Third Party Verification for Asset") belong to a row family that any
member label satisfies, with the one found named in the note. The annual
recertification notices are three labels told apart by their place in
HUD's schedule (initial notice at 120 days, reminder at 90 and 60, final at
30); a row's day count picks the label, and a row asking for the whole
series is met by any of them. Rows that ask a question about a form rather
than for the form (correct limits, within 120 days, matches the TIC) are
left to the findings.

A test suite pins every row label the job store has ever received to a
taxonomy label. A new row that maps nowhere, or a label with a form number
but no printed title or alias, fails the suite rather than silently
reporting a form missing.

### 10.2 What a match carries

Each answered row returns in `checklist_matches[]`: `finding_id`
(Cartograph's id for the row), `found`, `pages`, a `confidence`, a `note`,
and `note_source`, which marks the note as the scan's so Cartograph can
tell it from one typed by staff and clear it on the next import. Notes on signed forms say "Signed" or
"Signed by X"; where no signature could be read from the text, "Signature
not verified from text, check visually". Rows the packet cannot answer are
left out, so they stay untouched on Cartograph's side.

### 10.3 DOB and SSN rows

A row about a member's date of birth or SSN is judged per member against
the proofs the program accepts, which the request may state in
`verification_methods` and which otherwise default by program: HUD programs
take the SSN card, birth certificate, naturalization papers or passport;
other programs take the application's self-declaration or a driver's
license, and a stronger proof is accepted wherever a declaration is.
Vocabulary: `ssn_card`, `birth_certificate`, `naturalization_papers`,
`passport`, `drivers_license`, `state_id`, `self_declaration`.

Each identity page is attributed to a member by the name read on it or by
the member's own number or birth date printed there. The row carries
`household_member_id` (Cartograph's), `member_ref` (ours), `found` (every
concept proved by an accepted document), `accepted`, `document_found` (a
proof exists, accepted or not), `document_type` or `proofs[]` (one entry
per concept on a combined DOB-and-SSN row), `document_id`, `pages`,
`confidence` and a note. A proof the program does not accept leaves `found`
false and is named in the note so staff see what the file holds. A row
naming no member (a community default) is judged for every member and met
only when each has a proof. A value on the application, 50059 or TIC with
no document is `self_declaration`; nothing anywhere stays `null`. A packet
certified on a current HUD 50059 takes HUD's proofs whatever the program
field says, and so does a HOME program, which is not a HUD file for any
other rule. Identity rows carry `note_source` like the other matches.

### 10.4 Coverage

Of the 41 checklist items in Cartograph's templates, 27 are answerable
from the packet today: 21 fully and 6 partially (bedroom count without the
unit record, utility allowance arithmetic, citizenship on HUD files only).
Of the rest, 5 need Cartograph's rent and income limits to reach the engine
(rent limit, rent cap, income cap, current utility allowance), 3 need
expense extraction, 1 (the annual income calculation) is computed by both
systems with Cartograph as authority, and 5 are programme and set-aside
determinations that live in Cartograph and belong with the reviewer.

---

## 11. Confidence scoring

Every delivered case, record and member carries a `confidence` block:

| Field | Meaning |
|---|---|
| `score` | 0 to 1. Green is 0.80 and above, yellow 0.50 and above, red below. A field no verification stage examined is capped at 0.79, so green always means "confirmed"; a value printed on no page of the record's documents is capped at 0.49, red |
| `flag` | `green`, `yellow` or `red`: what a reviewer triages by |
| `review[]` | The fields to look at, each with `field`, `flag` and `reason`. Empty on a green record |

The top-level block adds the field counts (`green`, `yellow`, `red`,
`na`). The case flag is bounded by the worst disputed record and is yellow
whenever any income is declared-only; it is a triage signal, not an average.

The score measures how reliably the figures were *read*, not how complete
the packet is. Each extracted field is scored by stage:

1. **Extraction:** the field is populated, and its value is found on the
   record's own pages (numbers matched in every printed form, including
   spaced digits).
2. **Cross-document consistency:** the same value agrees across the
   documents that state it.
3. **Business rules:** the value passes the rules for its record type. A
   rate × unit must match the declared figure; a self-declared amount may
   be the per-period share of the certified annual, never a decimal away
   from it; an asset's income must fit its balance and rate; a member's
   flags must fit the form that printed them; the certification's figures
   must fit its type.
4. **Disputes:** no finding of the disputing set names the record.

Fields a reviewer acts on weigh three times the rest. The case score is the
weighted mean of its fields times a coverage factor that drops for each
income amount the audit says was missed, so that a case where extraction
found nothing scores low rather than high. A record the household only
declared, or one a finding disputes, cannot be green.

Three honesty rules keep the score meaningful. A null the document could
not have filled is N/A, not red (a student flag on a form with no such
column, the balances of a verification request never returned, a source
named after its income type because the household gave no payer). A
historical wage record is excluded from the score entirely (`not_counted`).
A self-certification packet is not marked down for wage verifications it
never contains.

---

## 12. The payload, field by field

The adapter turns the extraction into the ingest payload (schema version
1.3) in Cartograph's vocabulary. Dates are ISO, money is a decimal string,
SSNs are the last four digits only, and every value the mapping could not
carry is named in `warnings`.

### 12.1 Envelope

`schema_version`, `extraction_id` (echoed back on the callback),
`engine_version`, `extracted_at`, `case_ref`, `target` (`job_id`,
`community_id`, `unit_number`), the six sections below, `warnings[]`, and
the case-level `confidence`.

A failure uses the same envelope with `status: failed`, `error_code` and
`error_message` in place of the sections (section 13).

### 12.2 `cert_review`

`cert_type` (`initial`, `annual`, `interim`, `ar_self_cert`),
`effective_date`, `unit_number`, `hh_size`, `head_of_household_name`,
`annual_income`, `annual_assets`, the rents by definition (`tenant_rent`,
`contract_rent`, `gross_rent`, `gross_rent_basis`, `hud_gross_rent`,
`tenant_gross_rent`), `utility_allowance`, `max_program_rent`,
`confidence`, and `rent_field_sources`: for every rent field that has a
value, the `form_type` and `pages` it was read from, its `effective_date`,
the request document (`source_job_document_id`) and, for a derived figure,
the fields it was `derived_from`. The form type and pages live there, not
at the top of the block.

### 12.3 `household_members[]`

`ref` (engine-assigned, referenced by every other row), `first_name`,
`middle_name`, `last_name`, `date_of_birth`, `relationship` (Cartograph's
vocabulary), `is_hoh`, `is_disabled` and `disability` (unknown is `null`; a member who
declined to answer goes out as "No", since Cartograph holds disability as
yes or no and a declined box is not a claim of disability),
`full_time_student`, `ssn_last4`, `gender`, `race` and `ethnicity` (HUD's
exact vocabulary), `email`, `cell_phone`, `sort_order`, `confidence`, and from the manifest
`existing_member_id`, `person_id` (null when unlinked) and `aka_names`
(the packet's spelling of a linked person's name when it differs from
Cartograph's, for Cartograph to queue as a suggestion).

### 12.4 `income_records[]`

One per current source. `member_ref`, `income_type` (from Cartograph's
picklist), `source_name` as read, `directory_suggestion`,
`verification_status`, `employment_status` (`Active`, `On Leave`,
`Terminated`), `frequency_of_pay` (`weekly`, `biweekly`, `semimonthly`,
`monthly`, `quarterly`, `annually`), `rate_unit`, `date_received`,
`employment_start_date`, `termination_date`, `self_declared_amount`,
`source_of_declaration`, `certification_amount` and `certification_form`
(the figure the certification prints for this source and which form),
`annual_income` and `calculation` (the engine's figure, with `method`,
`details`, and `alternatives[]` holding the other methods' rows),
`payment_history[]` (dated payments read from a benefit letter or
history), `zero_income`, `pages`, `confidence`, and `existing_record_id`
where linked. The rate, hours and overtime figures are not record-level
fields; they travel on the verification row below.

Nested: `paystubs[]` (`pay_date`, `period_start`, `period_end`,
`gross_pay`, `ytd_amount`, `pay_frequency`), `vois[]` (`voi_type`,
`date_received`, `rate_of_pay`, `rate_unit`, `hours_per_pay_period`,
`frequency_of_pay`, `ytd_amount`, `ytd_start_date`, `ytd_end_date`,
`overtime_rate`, `overtime_frequency`, `employment_start_date`; one row,
present when the source has a rate, hours, YTD or overtime figure and the
source is not solely an EIV report), and `eivs[]` (one per benefit section
of an EIV income report, with the report's date, the section's payment
status and the amount).

Two kinds of stub are not delivered: quarterly wage-history rows, which are
aggregates for the engine's own calculation and not pay stubs, and stubs
dated more than eighteen months before the effective date. Both are
withheld with a warning naming the count.

### 12.5 `asset_records[]`

One per account. `member_ref`, `asset_type` (from the picklist),
`institution_name` as read, `directory_suggestion`, `account_last4`,
`current_value` (a balance counts as verified only when a statement or
VOA came with it), `manual_balance` (the resident's own figure, never a
copy of the verified one), `source_of_declaration`, `certification_form`,
`certification_cash_value` and `certification_income`,
`bank_stmt_avg_balance` (as printed, or the mean of the VOA's monthly
balances), `annual_income_from_assets`, `interest_type`, `interest_rate`
(the rate the household wrote), `percentage_of_ownership`,
`verification_status`, `pages`, `confidence`, `existing_record_id` where
linked.

Nested: `bank_statements[]` (`statement_date`, `balance`,
`interest_earned` for the period, `interest_rate`, `months_covered`) and
`voa` (`voa_date`, `reported_value`, `source`, `interest_income` as the
institution's annual figure, `interest_rate`, and `month_1_balance` to
`month_6_balance` when the form lists them). `annual_income_from_assets`
is never derived: it is sent only when a document prints an annual figure
outright, and not when that figure is one a statement or VOA row already
carries. Cartograph annualises the statement dollars over the months
itself.

### 12.6 `checklist_matches[]` and `findings[]`

As described in sections 10 and 9.

### 12.7 Behaviours across sections

- **Vocabulary mapping.** Income and asset types are mapped onto
  Cartograph's picklists, with an alias table for normalised terms
  (Direct Express to prepaid debit card, certificate of deposit to CD,
  TANF to public assistance, and so on). A value with no equivalent goes
  out as `other` and is reported in `warnings`. An empty picklist collapses
  everything to `other` and reports it.
- **Manifest linking.** Rows that match records Cartograph already holds
  carry `existing_member_id` or `existing_record_id` back so the import
  updates in place, filling blanks only. A member link needs identity
  evidence, in three tiers: DOB agreeing plus a recognisable name; no DOB
  to compare and a close name; or DOBs that disagree and a near-identical
  name, which still links (the packet's DOB may be the misread one) and
  leaves the conflict to the identity finding. A linked member carries
  Cartograph's `person_id` and, when the packet spells the name
  differently, that spelling in `aka_names`. A record link follows the
  member and the closest source name among records of the same type, and
  the type alone when the member has one record of it.
- **Directory suggestions.** For every income and asset row, the engine
  compares the printed name against the directory entries of the matching
  type (`employer` for income, `bank` for assets) and places
  `directory_suggestion` (`entry_id`, `name`, `confidence`) beside it, or
  `null` when nothing fits. Confidence is `exact` (the name or an alias, up
  to case, punctuation and spacing: "U.S. Bank" is "US Bank"), `high` (the
  same once words naming a kind of institution are set aside, or a
  franchise brand with a location after it) or `low` (one name within the
  other, or initials). Only `exact` is meant to link without a prompt. Two
  entries that fit equally produce no suggestion and a warning. The
  printed name is never altered, the block is used for the one scan and
  not kept, and an entry of unexpected shape is skipped rather than
  failing the scan. When no directory was sent the key is absent, so
  Cartograph can tell "looked and found nothing" from "nothing to look in".
- **Account last four.** Asset rows carry the last four digits of the
  account number as read, digits only, or `null` when fewer than four
  digits were read. The full number is never sent.
- **Rent figures** are delivered with their source whatever the rent
  extraction contract's version says.
- **Expense records** are not sent because the engine does not extract
  expenses. **Income calculations** go out on each income record as
  `annual_income` and `calculation`; Cartograph's own calculation remains
  the authoritative one (section 1).

---

## 13. Delivery, failure and the feedback loop

**Delivery.** The payload is POSTed once, signed with the environment's
ingest secret, within the configured timeout. Cartograph verifies the
signature, enqueues the import and answers 202 at once; its response (the
scan id and status) is stored on the job row. There are no automatic
retries of a delivery: a failed POST moves the case to `comparison_failed`
and is visible in the log and the job store, and a later re-notification
produces a fresh run and a fresh delivery with a new extraction id.

This one POST per case, success or failure, is the signal Cartograph uses to
know a scan is done and to move the case's status on its side.

**How Cartograph imports.** The import runs in one transaction in a fixed
order: resolve the job and its cert review (a missing job is reported on
the result callback as "did not match a known case"); clear prior
extraction-owned child records; update the cert review's scalars from the
keys present; create members, building the `ref` to id map; create income
records and their stubs, verifications and zero-income children; create
asset records with statements and VOA; upsert findings by `finding_key`;
commit; run Cartograph's own income calculation; post the result callback.
The `source` marker on child records (`extraction` against `manual`) is
what makes the clear-and-rewrite safe for reviewer work; it was requested
in the schema change deliverable.

**Failure reporting.** A failure before delivery produces a
`status: failed` delivery to the same URL with an error code:

| Code | When |
|---|---|
| `document_unavailable` | A presigned URL could not be fetched. |
| `extraction_failed` | The audit failed after its retries. |
| `engine_error` | An unexpected exception escaped the audit (recorded with its traceback), or the watchdog failed a silent row and asks Cartograph to re-notify. |
| `engine_restarted` | A case interrupted by a restart could not be resumed. |

Transient extraction failures (model unavailable, truncated response, rate
limit, network) are retried before any of these is sent: two attempts in
all by default, so one retry, with a delay between. Fetching the documents
and delivering the result are not retried.

A failure *at* delivery produces no report, because the report would travel
the same channel. Three cases end as `comparison_failed` on the job row
with the reason stored, and nothing reaches Cartograph: the ingest
rejected the payload (the HTTP status and body are kept), the POST raised,
or no environment is configured for the case. These are found from the
job store or the log, and Cartograph sees them as a scan that never
landed. Making them visible on Cartograph's side would need a second
channel or a retry, neither of which exists today (section 16).

**Import result.** Stored as JSON on the row (section 3.4).

**Findings feedback.** Reviewer verdicts arrive per finding key, along with
findings added by hand and records corrected by hand. A calibration script
joins the verdicts with the delivered scores to show precision per finding
code, and the score of cases with an invalid verdict against those without.
Thresholds are set by hand from what it shows once enough verdicts exist on
the current rules.

---

## 14. Operations

**Supervisor.** `scripts/engine.sh start | stop | restart | status` manages
the process. Pushed code takes effect only after `restart`; `status` prints
the process ids, the health response and the checkout the process started
from. A boot hook calls `start` when the pod comes up. Stop waits a grace
period for in-flight work before the resume path takes over at the next
start.

**Preflight.** `scripts/preflight.py` checks what a host needs before its
first case: the model key, the OCR services, the Cartograph environments
(each configured one must have a full URL and both secrets, none a
placeholder; no environment at all is a warning, since the engine then
rejects every call but runs), and free space where the engine writes. It
exits non-zero when any check fails.

**Logs.** `engine.log` in the repository root holds uvicorn output and the
supervisor's notes. Each case logs its state transitions, OCR tiers used,
extraction retries, warnings, the directory consultation, delivery and
import result. A failure the engine understands (a document that could
not be fetched, a page the model could not read, a reply truncated twice)
is one `ERROR` line with its reason; a traceback in the log means an
exception nothing expected, which is a bug to report.

**Job store.** SQLite in write-ahead-logging mode, so ad-hoc reads never
block the workers. A case is diagnosed from its row (`findings_text`,
`extraction_result`, `cartograph_delivery`, `cartograph_import_result`),
then from the kept result JSON, then from the kept packet. Contested
findings are always verified against the actual page.

**Retention.** The maintenance thread runs hourly: terminal job rows older
than the retention window are deleted; the extraction blob is cleared from
older rows while the row stays; result JSON, orphaned work directories and
aged packets are removed, the packet folder also bounded by size; owned
rows whose heartbeat has stopped are failed. Production keeps job rows for
thirty days, extraction blobs for three, results and packets for fourteen,
with the packet folder's size cap raised well above the default; its
engine data ran to about 1.4 GB at the December check.

**Configuration** lives in `.env` only and is never committed. Appendix A
lists every setting with its default. The two Cartograph forms are the
per-environment JSON object (production) and the older single-environment
trio of URL and two secrets, which defines one environment named
`default`.

**Deploying.** Pull on the host, restart, and confirm from `/health` that
`build.commit` shows the new commit and `build.started_at` is fresh.

**Local round trip.** `mock_cartograph.py` plays the far side of the wire:
it verifies the signature on a delivered payload, prints it, answers 202,
and can post the import-result callback back to the engine. It reads the
single-environment settings (`IDP_CARTOGRAPH_INGEST_URL` and secret), not
the per-environment JSON.

---

## 15. Quality assurance

**Unit and integration tests.** 305 tests (collected at `ebecff5`) cover the contract, the
adapter, the calculator, the checklist mapping, identity rows, directory
suggestions, ended employment, manifest linking, resume, the repeat guard,
the signing, the health build block and the maintenance sweeps.

**Taxonomy coverage.** Every checklist row label the job store has received
is pinned to a taxonomy label in a fixture; a new row that maps nowhere
fails the suite. `scripts/taxonomy_sweep.py` reads the job store for labels
never assigned to a page and page titles the classifier could only
nearest-match, so a gap like the HUD 92006 (whose title never prints its
number) is found before a reviewer finds it.

**Corpus replay.** Every stored case (447 at the last refresh) is re-judged
against a baseline digest of its payload before a rule change ships
(`scripts/replay_corpus.py check`, then `update` to accept). The digest
covers the income and asset rows, their types, suggestions and last four,
the finding codes, the checklist answers and the score, so a change in any
delivered value is seen and either accepted into the baseline or fixed.

**Calibration.** `scripts/score_calibration.py` joins reviewer verdicts with
delivered scores: precision per finding code, and the score distribution of
cases with an invalid verdict against those without.

**Evaluation harness.** `eval/run_eval.py` replays a packet through the
pipeline and scores every run against hand-labelled gold values for real
packets, so extraction quality can be measured and a scoring-only change
re-scored without new model calls.

**Production monitoring.** Health, log and job-store checks on the hosts,
with Cartograph's import results read back against each delivery.

---

## 16. Agreed with Cartograph but not yet built

These were discussed and agreed in principle; none is in the engine today.

| Item | What was agreed | Where it stands |
|---|---|---|
| Rent and income limits | Cartograph sends the unit's limits with the request so the engine can answer the rent limit, rent cap, income cap and current utility allowance items | Would unlock 5 checklist items and improve 3; the trigger payload is the simpler route |
| Expense extraction | Medical and other expense records for HUD adjusted income | Samples expected from production traffic; unlocks 3 checklist items |
| Work Number API data | When Cartograph holds Work Number data for a source, send it in the manifest flagged as verified, so the engine skips stub-hunting for that employer and raises no "declared, nothing verifying" finding | Cartograph's Work Number integration is in setup |
| Case status on scan completion | Cartograph adds a "Ready for Preliminary Review" status and sets it when the engine's result lands | Cartograph-side wiring; the engine's single result POST is the trigger and needs no change |
| Fresh document URLs and reconciliation poll | Contract flows 2 and 5 | Not needed so far: fetching first and keeping the packet covers the URL lifetime, and Cartograph's retry has covered lost triggers |
| Dual-secret rotation | Old and new secrets valid at once during a rotation window | Rotation today means changing both sides in the same window |
| Payload size cap | To be agreed; typical packets are well under 5 MB | Open |
| Delivery-failure visibility | A way for Cartograph to learn of a result that could not be delivered (a retry, or a status endpoint it can poll) | Not discussed yet; today such a case is visible only in the engine's job store and log |
| Stable engine domain | A custom domain in front of the pod so a pod change does not change the address | The engine is addressed by the pod's proxy URL; a new pod means new URLs for Cartograph, as at the November cutover |

---

## 17. Known limitations

- Expense records are not extracted or delivered.
- Deliveries are not retried automatically, and a failure at delivery is
  not reported to Cartograph; a failed POST needs a re-notification.
- A case resumed from the kept packet loses attachment boundaries, so its
  rent figures carry no source document id.
- A watchdog-failed case is not re-run by the engine; Cartograph is told to
  re-notify.
- Divider pages that are nearly blank can be reported as unreadable pages.
- Scans rotated a full 180° are outside the rotation probe's scope.
- The extractor and classifier are coupled by document-type label; a
  rename must be mirrored in the taxonomy or records are orphaned.
- OCR of HTML-rendered PDFs can leave markup fragments in string fields; a
  sanitizer scrubs them at extraction boundaries.
- The job store is a single SQLite file for a single process: right for one
  pod, not for high availability. Its file size is a high-water mark until
  vacuumed.
- The production host has no persistent volume; a pod rebuild loses the
  local job history, though Cartograph holds every imported result.

---

## Appendix A. Settings

All settings are read from `.env` with the `IDP_` prefix. Secrets are never
committed or logged.

| Setting | Default | Purpose |
|---|---|---|
| `IDP_APP_NAME`, `IDP_APP_VERSION` | `IDP - Intelligent Document Processing`, `1.0.0` | Reported by `/health` and in the payload's `engine_version` |
| `IDP_OUTPUT_DIR` | `output` | Job store, kept packets, results, per-job work dirs |
| `IDP_LOG_LEVEL`, `IDP_LOG_JSON` | `INFO`, false | Logging |
| `IDP_DEBUG` | false | Also serves `/docs` |
| `IDP_RENDER_DPI` | 200 | Page render resolution |
| `IDP_IMAGE_MAX_WIDTH`, `IDP_IMAGE_MAX_HEIGHT` | 1280, 1920 | OCR input size |
| `IDP_PREPROCESS_CONCURRENCY` | 4 | Preprocess worker threads |
| `IDP_OCR_SERVICE_URL` | | DeepSeek-OCR (tier 1) |
| `IDP_OCR_FALLBACK_URL` | | GLM-OCR (tier 2); empty disables the tier |
| `IDP_OCR_PROMPT`, `IDP_OCR_DPI`, `IDP_OCR_RAW`, `IDP_OCR_RETRY` | `document`, 200, false, true | Passed to the OCR service |
| `IDP_OCR_TIMEOUT` | 600 | Seconds per OCR request |
| `IDP_OCR_CONCURRENCY` | 4 | Pages read at once; production 5 |
| `IDP_OCR_VISION_THRESHOLD` | 0.5 | Quality score below which a page is re-read by vision |
| `IDP_ANTHROPIC_API_KEY` | | Required |
| `IDP_LLM_MODEL`, `IDP_LLM_CLASSIFY_MODEL` | `claude-sonnet-5` | Extraction and classification models |
| `IDP_LLM_MAX_TOKENS` | 16384 | Response budget; thinking tokens share it |
| `IDP_LLM_TEMPERATURE` | 0.0 | |
| `IDP_LLM_THINKING` | `disabled` | `disabled` or `adaptive`, extraction calls only |
| `IDP_FUNDING_PROGRAM`, `IDP_CERTIFICATION_TYPE_OVERRIDE` | | Defaults when the request carries none |
| `IDP_AUDIT_PIPELINE_CONCURRENCY` | 3 | Cases audited at once; production runs 4 |
| `IDP_AUDIT_JOB_DB` | `output/audit_jobs.db` | SQLite job store |
| `IDP_AUDIT_WATCHDOG_SECONDS` | 1800 | Heartbeat silence after which an owned row is failed |
| `IDP_AUDIT_RESUME_ON_START`, `IDP_AUDIT_RESUME_DELAY_SECONDS` | true, 10 | Re-run interrupted cases at start |
| `IDP_AUDIT_RETENTION_DAYS` | 7 | Terminal rows older than this are deleted; production 30 |
| `IDP_AUDIT_MAINTENANCE_INTERVAL_SECONDS` | 3600 | Sweep interval |
| `IDP_EXTRACTION_RETENTION_DAYS` | 0 (keep) | Clear the extraction blob from older terminal rows; production 3 |
| `IDP_PDF_RETENTION_DAYS`, `IDP_PDF_RETENTION_MAX_MB` | 14, 1500 | Kept packets; 0 days disables keeping; production raises the cap to 20 GB |
| `IDP_OUTPUT_RETENTION_DAYS` | 30 | Result JSON and orphaned work dirs; production 14 |
| `IDP_CARTOGRAPH_EXTRACT_ATTEMPTS`, `IDP_CARTOGRAPH_RETRY_DELAY_SECONDS` | 2, 30 | Attempts in all at extraction (2 means one retry); fetch and delivery are not retried |
| `IDP_CARTOGRAPH_ENVIRONMENTS` | | JSON object: per environment `ingest_url`, `ingest_secret`, `callback_secret` |
| `IDP_CARTOGRAPH_DEFAULT_ENVIRONMENT` | first configured | Environment whose rows are keyed by bare `case_ref` |
| `IDP_CARTOGRAPH_INGEST_URL`, `_INGEST_SECRET`, `_CALLBACK_SECRET` | | Single-environment form, defines `default` |
| `IDP_CARTOGRAPH_INCOME_TYPES`, `IDP_CARTOGRAPH_ASSET_TYPES` | | Cartograph's picklists (JSON lists) |
| `IDP_CARTOGRAPH_TYPE_ALIASES` | | Normalised term to picklist value overrides |
| `IDP_CARTOGRAPH_TIMEOUT_SECONDS` | 30 | Outbound POST timeout |
| `IDP_CARTOGRAPH_REPOST_WINDOW_SECONDS` | 7200 | Repeat-notification guard; 0 disables |
| `IDP_REPORT_PREVIOUS_CERT_MISSING` | false | Whether a missing prior-year certification is a finding |
| `IDP_PORT`, `IDP_STOP_GRACE` | 8001, 30 | Read by the supervisor |

The taxonomy sweep script takes its database path from `IDP_JOB_STORE`
(default `/var/data/audit_jobs.db`), a different variable from the
engine's `IDP_AUDIT_JOB_DB`; pass `--db` where the two differ. An
`IDP_DEV_MODE` entry found in some `.env` files is read by nothing.

---

## Appendix B. Module map

```
app/
  main.py                      application factory and lifespan: starts intake, resume and maintenance
  core/                        settings, HMAC auth, logging, exceptions, dependency injection
  routers/
    health.py                  GET /health, with the build block read at start
    integration.py             POST /integration/case, /import_result, /findings_feedback
  schemas/                     Pydantic models: extraction result, scoring, pipeline context, health
  services/
    pdf_service.py             render, preprocess, OCR tiers, rotation probe, vision fallback, text-layer checks
    ocr_service.py             DeepSeek and GLM OCR clients, Claude vision read
    image_processing.py        OpenCV preprocessing, ink-density content-loss check
    two_pass_classifier.py     page classification and grouping in one model call, title relabel, cert split
    doc_taxonomy.py            the 89 document types, categories, extractor routes
    extractor.py               model extraction per schema, second reads, provenance, reconciliation of reads
    llm_service.py             Anthropic client wrapper: retry policy, typed failures
    pipeline.py                orchestration of classify, extract, reconcile, calculate, find, score
    race_ethnicity.py          HUD-27061-H and 50059 race and ethnicity read
    income_calculator.py       calculation methods, stub matching, stale, history-only and ended-employment guards
    field_scorer.py            multi-stage field confidence and the case summary
    findings.py                finding construction, categories, stable keys, the disputing set
    cross_doc_validator.py     consistency rules across documents
    signature_validator.py     signature and date rules
    cert_type_rules.py         MI, AR, AR-SC and IR requirements
    special_scenarios.py       SSN-less members, students, SSA overpayment, 9887 content, crypto, homeless
    bug_detector.py            known misread patterns
    completeness.py            household size and unaccounted certification amounts
    identity.py                identity claims by document authority, name snapping, conflicts
    program.py                 is this a HUD or USDA file: the one test the HUD-only rules share
    name_reconciler.py, members.py, hours_resolver.py, validation.py, text_sanitizer.py
    parsers/source_normalizer.py  income source names normalised for matching
    inventory_builder.py       document inventories: signer, dates, organisation
    questionnaire_extractor.py, parsers/questionnaire_parser.py
    preflight.py               host readiness checks
    audit/job_store.py         SQLite: audit_jobs, finding_feedback, record_corrections
    cartograph/
      intake.py                bounded worker pool with waiting-row heartbeat
      tasks.py                 audit_case: fetch, keep packet, extract with retry, adapt, deliver, re-run
      documents.py             presigned-URL fetch, attachment sniffing, packet assembly with spans
      adapter.py               extraction result to ingest payload
      directory.py             directory suggestions and account last four
      manifest.py              link payload rows to Cartograph's existing records
      checklist.py             checklist rows to matches
      identity.py              per-member DOB and SSN rows
      environments.py          per-environment secrets and URLs
      client.py                signed POST to the ingest; failure reports
      signing.py               HMAC sign and verify
      resume.py                re-run cases interrupted by a stop
      maintenance.py           retention, extraction, output and watchdog sweeps; retryable-error test
scripts/
  engine.sh                    supervisor: start, stop, restart, status
  preflight.py                 host readiness
  replay_corpus.py             corpus regression against the baseline digest
  score_calibration.py         reviewer verdicts against delivered scores
  taxonomy_sweep.py            taxonomy and checklist-row gaps from the job store
eval/                          extraction-quality harness: gold values, run_eval.py
tests/                         pytest suites, corpus_baseline.json, checklist row label fixture
deliverables/                  the Cartograph contract documents
mock_cartograph.py             local stand-in for Cartograph
```

---

## Glossary

| Term | Meaning |
|---|---|
| Packet | The merged PDF of all documents sent for a case |
| Certification form | The LIHTC TIC, HUD 50059, RD 3560-8 or Section 8 form that certifies the household's income and rent |
| MI / AR / IR / AR-SC | Move-in, annual recertification, interim recertification, annual self-certification |
| TIC | Tenant Income Certification, the LIHTC certification form |
| EIV | HUD's Enterprise Income Verification report |
| Work Number | Equifax's employment and income verification service |
| VOI / VOE / VOA / VOD | Verification of income, employment, assets, deposit |
| Source | One payer of income to one member (an employer, a benefit) |
| Finding | A statement about the file with a code, subject, pages and stable key |
| Finding key | The derived identity of a finding: same code and subject, same key |
| Item code | Cartograph's checklist item identifier, present on the checklist rows in the request; not carried on findings today |
| Manifest | The records Cartograph already holds for the case, sent with the request |
| Directory | Cartograph's employer and bank reference list, the relevant part sent with each request |
| Environment | One Cartograph deployment (production, staging) with its own secrets and ingest URL |
| Owned row | A job in `queued`, `extracting` or `extracted`, with a live heartbeat |
| Historical | Income evidence about a period before the certification, reported as a finding, not as income |
