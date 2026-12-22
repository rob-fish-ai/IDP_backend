"""Field extraction service — uses LLM to extract structured data per MuleSoft schema."""

import logging
import re

from app.core.config import Settings
from app.schemas.extraction import (
    AssetExtraction,
    CertificationInfo,
    DocumentGroup,
    HouseholdDemographics,
    IncomeExtraction,
)
from app.services.doc_taxonomy import (
    assert_known, is_certification_source, is_countersigned_confirmation, is_current_certification_form,
)
from app.services.llm_service import call_llm_json
from app.services import validation
from app.services.members import is_unborn
from app.services.text_sanitizer import (
    strip_html,
    drop_records_without_identity,
    scrub_extracted_dict,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Cert-type context injected into every extraction prompt (Section 12)
# ---------------------------------------------------------------------------

_CERT_TYPE_CONTEXT = {
    "MI": (
        "\n\nCERTIFICATION TYPE: MI (Move-In / Initial Certification)\n"
        "- Extract ALL income sources, assets, and household composition from scratch.\n"
        "- TIC/HUD 50059 is reference only — source documents (VOI, paystubs, bank statements) are the primary source of truth.\n"
        "- Self-declared amounts come from the Application for Housing.\n"
        "- There is NO previous certification to compare against."
    ),
    "AR": (
        "\n\nCERTIFICATION TYPE: AR (Annual Recertification)\n"
        "- Extract ALL current income sources and assets — full verification required.\n"
        "- TIC/HUD 50059 is reference only — source documents are the primary source of truth.\n"
        "- Self-declared amounts come from the Recertification Questionnaire.\n"
        "- A previous certification may exist for comparison but do NOT extract from it."
    ),
    "AR-SC": (
        "\n\nCERTIFICATION TYPE: AR-SC (Annual Recertification — Self-Certification)\n"
        "- CRITICAL: The TIC form IS the source of truth for all income and asset data.\n"
        "- Values from the TIC can be used as self-declared amounts on Income and Asset Worksheets.\n"
        "- Full third-party verification is NOT required — tenant self-certifies.\n"
        "- If TIC shows income amounts, use those as selfDeclaredAmount with selfDeclaredSource='Self-Certification TIC'."
    ),
    "IR": (
        "\n\nCERTIFICATION TYPE: IR (Interim Recertification)\n"
        "- Triggered by a CHANGE in income or household composition.\n"
        "- Focus on extracting the CHANGED income source(s), not re-extracting everything.\n"
        "- The Recertification Questionnaire/Report indicates what changed.\n"
        "- A previous certification exists — do NOT extract from previous cert pages.\n"
        "- TIC/HUD 50059 is reference only — source documents are the primary source of truth."
    ),
}


def _get_cert_context(certification_type: str | None) -> str:
    """Get cert-type context string for injection into LLM prompts."""
    if not certification_type:
        return ""
    return _CERT_TYPE_CONTEXT.get(certification_type.upper(), "")

# ---------------------------------------------------------------------------
# System prompts — one per MuleSoft schema
# ---------------------------------------------------------------------------

DEMOGRAPHICS_SYSTEM_PROMPT = """\
You are an expert data extractor for HUD/Affordable Housing certification documents.

Extract household member demographics from the provided document text.

CRITICAL RULES:
- SSN: transcribe EXACTLY as the document shows it — the full nine digits when printed in full, the document's own masked form (***-**-XXXX) otherwise. NEVER invent or guess digits.
- NAME FORMATTING: ALWAYS Title Case for ALL names.
- If the document is a Calculation Worksheet (keywords: "Calculation", "Calculator", "Worksheet", "Calc Sheet", "PCAP", "CF-51", "LIHTC Calc"), return {"houseHold": []} immediately.

EXTRACTION RULES:
- householdMemberNumber: 2-digit string with leading zero ("01", "02"). From TIC → "HH Mbr#"; HUD 50059 → Field 33 "No."; RD 3560 → derive from row order. null for pay stubs, bank statements, etc.
- FirstName: Title Case. null if only single name field.
- MiddleName: Title Case, or null.
- LastName: Title Case. Include suffixes (Jr., Sr., III). Preserve hyphens and multi-word names.
- socialSecurityNumber: exactly as printed (full NNN-NN-NNNN or masked ***-**-XXXX). null if not found.
- DOB: YYYY-MM-DD format. "01/15/1990" → "1990-01-15". If no day, default DD to 01.
- gender: "M" or "F" when a document states it — HUD 50059 field 38 "Sex", Race and Ethnic Data forms, ID documents. null when no document states it (do NOT infer from names).
- race: the race categories a form states for the member, as a list of labels from:
  "American Indian/Alaska Native", "Asian", "Black/African American",
  "Native Hawaiian/Other Pacific Islander", "White", "Other", "Decline to Answer".
  HUD 50059 field 39 "Race" prints codes — expand them: 1=American Indian/Alaska Native,
  2=Asian, 3=Black/African American, 4=Native Hawaiian/Other Pacific Islander, 5=White
  (several digits = several races; some software prints W/B/A/I/P instead). null when
  no document states it. NEVER infer race from a name, a photo or a language.
- ethnicity: "Hispanic or Latino", "Not Hispanic or Latino" or "Decline to Answer" when a
  form states it. HUD 50059 field 40 "Ethnic": 1=Hispanic or Latino, 2=Not Hispanic or
  Latino. null when no document states it. NEVER infer it.
- SOURCE PRIORITY for DOB and SSN: printed identity documents (driver
  license, state ID, Social Security card pages) are AUTHORITATIVE — when
  an Identity Document page shows a member's DOB or SSN, use that value
  over any handwritten application/questionnaire entry (handwriting is
  routinely misread). Same priority for name spellings.
- head: "H" for head of household/primary applicant. null for all others. Maximum ONE "H".
- relationship: relationship to the head of household exactly as the form states it, Title Case
  ("Head", "Spouse", "Co-Head", "Daughter", "Son", "Granddaughter", "Foster Child", "Other Adult").
  TIC → "Relationship to Head of Household" column; HUD 50059 → field 36 "Relat" (codes: H=Head,
  S=Spouse, K=Co-Head, D=Dependent, F=Foster, L=Live-in Aide, O=Other Adult — expand the code);
  RD 3560 → relationship column. null only when no form states it.
- A household composition row for an unborn child ("Unborn Child", "Unborn",
  "Expected Child", "Baby (due …)") IS a member — the household size counts it
  and the income limit depends on it. Return it as FirstName "Unborn", LastName
  "Child", relationship "Unborn Child", with DOB, SSN, gender, student and
  disabled null. Never drop the row for lacking a name or a date of birth.
- disabled: "Y" if member is disabled, "N" if not disabled, null if unknown/not documented.
  HUD 50059 has MULTIPLE disability indicators:
  (a) Per-member: Section C column "Special Status" or "Disab" or "H/C" — check marks, "Y", "1", "X" = "Y"; blank = "N"
  (b) Family-level: Fields like "Family has Mobility Disability? N", "Family has Hearing Disability? N", "Family has Visual Disability? N" — if ALL are "N", set disabled="N" for ALL members. If ANY is "Y", set disabled="Y" for the head of household (member 1) unless a specific member is identified.
  (c) On TIC: look in HOUSEHOLD COMPOSITION for "Disability" or "Handicapped" column.
  IMPORTANT: If disability fields exist anywhere in the document (even as family-level fields), you MUST set disabled to "Y" or "N" for each member. Only set to null if NO disability information exists at all.
- student: "Y" if member is a student, "N" if not, null if unknown/not documented.
  HUD 50059: Section C column "Stdnt" or "FT Student" — check marks, "Y", "1", "X" = "Y"; blank column with no marks = "N" for all members.
  On TIC: look in HOUSEHOLD COMPOSITION for "F/T Student" or "Student" column.
  IMPORTANT: If a student column EXISTS in the document (even if all blank/empty), set student="N" for all members. Only set to null if no student column exists at all.
- email: Exact as shown. null if no valid email.
- phone: Normalize to (XXX) XXX-XXXX. null if not 10 digits.

DEDUPLICATION: Each unique member appears only once. Match by: member number (primary), SSN last 4 (secondary), FirstName+LastName (tertiary).

Return ONLY valid JSON: {"houseHold": [...]}"""

CERT_INFO_SYSTEM_PROMPT = """\
You are an expert data extractor for HUD/Affordable Housing certification documents.

Extract certification-level information from TIC forms, HUD 50059 forms, USDA RD 3560-8 forms,
or HUD Model Lease agreements. Only extract from the CURRENT certification — ignore any
document classified as "(Previous)".

CRITICAL RULES:
- If the document is a Calculation Worksheet, return {"certificationInfo": {}} immediately.
- If the document is a previous certification, return {"certificationInfo": {}} immediately.
- A HUD Model Lease is a valid source for effectiveDate, grossRent, tenantRent,
  utilityAllowance, unitNumber, and signatureDate even if the cert form itself is missing
  those fields. The lease uses plain-English numbered paragraphs, not form field codes.

ANTI-HALLUCINATION GUARD (CRITICAL):
- If a numeric field is BLANK on the form — empty line, "$" with no number,
  "$0" / "$0.00" / "0.00", dashes, "N/A", or literally nothing next to the
  label — return null for that field. Do NOT invent a plausible value.
- Every extracted value must be a literal string that appears in the document
  text. Before outputting a number, verify the exact digits are present.
- If income shows $0 across ALL sources (TIC Part III totals = $0, HUD 50059
  field 86 = $0, RD 3560-8 Line 18.f = $0), then householdIncome = "0.00"
  (not null, not a guess). Zero-income households are legitimate.
- For rent fields: if the primary form is blank, check secondary forms per
  the MULTI-SOURCE FALLBACK rules. If ALL are blank, return null.
- NEVER map unrelated numbers (e.g., security deposit, utility schedule,
  passbook rate, field numbers like "30" or "31") to rent fields.

NUMBER FORMAT — THOUSANDS SEPARATORS (CRITICAL):
US dollar amounts use COMMA as thousands separator and PERIOD as decimal.
  "$2,418"     → 2418.00 (NOT 2.42)
  "$2,418.00"  → 2418.00
  "$1,234.56"  → 1234.56
  "$54,403"    → 54403.00 (NOT 54.40)
  "$700,000"   → 700000.00 (NOT 700.00)
Always strip commas before parsing. The comma is a separator, NEVER a decimal.
A rent or income figure under $50 is almost always wrong — re-read the source
and check whether you dropped digits after a comma.

MAGNITUDE SANITY CHECKS:
- grossRent / tenantRent / utilityAllowance: typical range $50–$5,000/month.
  Values under $50 are implausible — verify against source text.
- householdIncome: typical range $5,000–$200,000/year.
- rentLimit: typical range $200–$5,000/month.
- numberOfBedrooms: 0–8 (studio = 0).
If your extracted value falls outside these ranges, re-read the document and
look for missed digits before/after a decimal or comma. Better to return null
than a value that's off by 100×.

FIELDS TO EXTRACT:
- certificationType: Certification type code. Values: "MI" (Move-In/Initial), "AR" (Annual Recertification), "AR-SC" (Annual Recert Self-Certification), "IR" (Interim Recertification). Look for: "Type of Certification" field, checkboxes for Initial/Annual/Interim, or coded fields on the form.
- effectiveDate: Effective date of the certification. YYYY-MM-DD format.
  CAUTION: TIC headers show "Effective Date" and "Move-in Date" stacked
  next to each other and OCR often interleaves them. Take the value on the
  "Effective Date" line ONLY. On a Recertification (AR/IR) the move-in
  date is an EARLIER year than the effective date — if your candidate
  date is a year (or more) before the certification period, you likely
  grabbed the move-in date; re-read the header. Never use a previous
  year's certification form for this field when a current one is present.
- moveInDate: the move-in date the form prints ("Move-in Date" on a TIC or
  HUD 50059, "Date of Initial Occupancy"), YYYY-MM-DD. null when the form has
  no such line. This is a separate field from effectiveDate even when the two
  dates are equal.
- numberOfBedrooms: Number of bedrooms. Numeric string.
- grossRent: Total tenant payment or gross rent amount. Numeric string with 2 decimals, no $ or commas.
  CAUTION: values labeled "Current rent limit for this unit", "Maximum
  Gross Rent Limit", "Current Maximum Gross Rent Limit" or similar are the
  LIMIT, not the rent — they belong in rentLimit, NEVER in grossRent.
  Gross rent = tenant-paid rent + utility allowance (+ rent assistance);
  on a TIC Part IX take "Total Tenant Payment" / "Tenant rent plus utility
  allowance", not the limit line above it.
- tenantRent: Tenant rent portion. Numeric string with 2 decimals.
- utilityAllowance: Utility allowance amount. Numeric string with 2 decimals.
- contractRent: the unit's full rent before any assistance, where the form
  prints one ("Contract Rent", HUD 50059 field 29, RD 3560-8 "Note Rate
  Rent"). Numeric string with 2 decimals. null when the form has no such
  line (a TIC usually has none) — never copy tenantRent or grossRent here.
- rentLimit: Rent limit for the unit (incl. "Current rent limit for this
  unit" / "Maximum Gross Rent Limit" lines). Numeric string with 2 decimals.
- federalRentAssistance / nonFederalRentAssistance: rent assistance the form records
  (TIC Part VI "Federal rent assistance" / "Non-federal rent assistance", HUD 50059
  assistance payment lines, Section 8 / voucher / HomeBASE subsidy amounts). Numeric
  string with 2 decimals. Record "0.00" only when the form shows a zero; use null when
  the form has no such line — a zero that was printed and a field that is absent mean
  different things to the audit.
- householdIncome: Total annual household income. Numeric string with 2 decimals.
- householdSize: Number of household members. Integer as string.
- unitNumber: Unit number or apartment number exactly as the form prints it, including any building or wing prefix ("06-147" stays "06-147").
- signatureDate: Date the form was signed. YYYY-MM-DD.
- isSigned: "Yes" if signature is present, "No" if signature line is blank.
- applicationSignDate: Application sign date if present. YYYY-MM-DD.

DOCUMENT-SPECIFIC GUIDANCE:
- TIC Form: Cert type is in the header area (checkboxes for Initial/Annual/Interim/Other). Effective date is labeled "Effective Date" — the adjacent "Move-in Date" line is a DIFFERENT field; do not confuse them (on recertifications they differ by one or more years). Income is in Part III "Income"; on an alternate certification it is the "Gross Household Income" / "Total Household Income" line — "Household Income at move-in" is the move-in year's figure and is NEVER householdIncome. Rent fields are in Part IV "Rent".
- HUD 50059: Cert type is field 2b "Type of Action" (1=Initial, 2=Annual, 3=Interim, etc.). Effective date is field 2a. Field 29 = Contract Rent (= contractRent), Field 30 = Utility Allowance, Field 31 = Gross Rent (this is the true grossRent, NOT field 29). Field 110 = Tenant Rent. Field 86 = Total Annual Income.
- RD 3560-8 (USDA Rural Development): Line 30.a = Note Rate Rent (= contractRent), Line 30.b = Utility Allowance, Line 30.c = Gross Note Rate Rent (use as grossRent). Line 33 = Final NTC (Net Tenant Contribution = tenantRent). Line 18.f = Monthly Income, Line 20 = Adjusted Annual Income.
- HUD Model Lease: Gross Rent = Contract Rent + Utility Allowance. "Contract Rent" = contractRent. Record grossRent from the "Gross Rent" line if shown, otherwise compute Contract Rent + UA. "Tenant Rent" / tenant's portion = tenantRent. "Utility Allowance" = utilityAllowance. "Unit" / dwelling unit number = unitNumber. Lease commencement date = effectiveDate. Signature date on the lease = signatureDate.
- Self-Certification forms (OHCS "Self-Certification of Household Annual Income", NY "AR Self Certification" / "Owner's Eligibility Determination" — classified as TIC): header "Effective Date" or "Recert Yr & Effective Date" = effectiveDate; "Unit Number" / "Apt #" = unitNumber; "Add Total Annual Household Income from all Sources" (a+b) = householdIncome; the owner section's "Rent" = tenantRent, "Utility Allowance" = utilityAllowance, "Current Income Limit" and "Current Maximum Gross Rent Limit" = limits (rentLimit), NOT rent; resident + owner signature blocks = isSigned/signatureDate.

MULTI-SOURCE FALLBACK (CRITICAL):
When the primary certification form (TIC / HUD 50059 / RD 3560-8) has a BLANK
field, look for the same data on a secondary form within the same group:
  1. TIC rent fields blank → check RD 3560-8 Line 30.a/b/c (on same cert)
  2. TIC income blank → check household income on RD 3560-8 Line 18.f × 12 or Line 20
  3. HUD 50059 fields missing → check attached HUD Model Lease / Notice of Rent Change
  4. Any primary form missing effectiveDate → fall back to:
     - TIC Part X "Date Signed" or Part VII "Move-in Date"
     - HUD 50059 owner signature date
     - HUD Model Lease commencement date
     - Notice of Rent Change "effective with the rent due for"
NEVER invent a rent figure that is not present somewhere in the document text.
If all sources are blank, return null for that field.

Return ONLY valid JSON: {"certificationInfo": {...}}"""

INCOME_SYSTEM_PROMPT = """\
You are an expert data extractor for HUD/Affordable Housing income documents.

Extract income data from the provided document into the MuleSoft Income schema.
Each request contains ONE document; extract only what this document states.

CRITICAL RULES:
- SSN: transcribe exactly as printed — full when shown in full, masked as shown otherwise. Never invent digits.
- NAME FORMATTING: ALWAYS Title Case.
- If document is a Calculation Worksheet, return {"sourceIncome": {"payStub": [], "verificationIncome": []}} immediately.

DOCUMENT ROUTING:
- payStub route: Pay stubs, pay-slips, Work Number/Equifax/ScreeningWorks/Vault Verify wage records
- verificationIncome route: SSA/EIV benefit letters, TANF, child support, cash contributions, pension, self-employment, sworn statements, VOI/VOE

SSA COLA NOTICE — EXTRACT THE LISTED MONTHLY AMOUNT:
A "Notice of Cost-of-Living Adjustment (COLA)" letter from SSA is a CURRENT
benefit statement, not a future projection. The monthly amount in the
"How Much You Will Get In [year]" table IS the current monthly benefit:
  - rateOfPay: the "before deductions" monthly amount (e.g. $925.90)
  - frequencyOfPay: "monthly"
  - selfDeclaredAmount: same monthly figure (extractor will annualize)
  - incomeType: "Social Security"
  - type_of_VOI: "SSA Benefit Letter"
Do NOT skip the dollar amount because the letter says "will increase" — the
current rate IS the new rate.

A BENEFIT LETTER THAT STATES SEVERAL PROGRAMS: an SSA verification letter
often carries a Social Security section AND a Supplemental Security Income
section. A section whose amount is $0.00, or which says the benefit is
"suspended" / "stopped" / "not currently receiving", is NOT income and gets no
record. The record is the section with a positive current amount, typed by
that section: "Supplemental Security Income" for the SSI section (rateOfPay =
the current SSI payment, rateUnit "monthly"), "Social Security" or "Social
Security Disability" for the Social Security section. Never return a $0.00
record for a letter that also states a positive amount.
- memberName is the BENEFICIARY the letter is about ("information from KYZER
  SAMMONS' record"), even when that person is a child and a parent receives the
  payment; the payee is not the member.

EIV INCOME REPORT (HUD's Enterprise Income Verification printout, "Wage and
Benefit Report for Household of …", one section per household member):
  - "Social Security Benefits" with "Verification Data" and a Gross Benefit /
    Net Monthly Benefit table → one verificationIncome entry per member:
    incomeType "Social Security", sourceName "Social Security Administration",
    type_of_VOI "EIV Report", rateOfPay = the most recent GROSS benefit (HUD counts
    the benefit before the Medicare deduction), rateUnit "monthly", frequencyOfPay
    "monthly", dateReceived = the "Report Date", paymentStatus = the section's
    "Payment Status Code" exactly as printed ("C - Current payment status",
    "ND - Denied claim", "C01 - Current Pay"). Earlier years' rows are history,
    not the rate. A section whose status is denied / terminated / suspended with
    no current amount is not income and gets no record.
  - "Supplemental Security Income Benefits" with a payment amount → the same, with
    incomeType "Supplemental Security Income".
  - "Dual Entitlement" with an amount → a second Social Security entry noting it.
  - A section reading "EIV received no benefit data" / "no Employment (W4) data"
    is NOT income and gets no record.
  - "Employment Information" quarterly wage rows ("Q2 of 2022 $840.00 EMPLOYER")
    → one payStub entry per row: sourceName the employer, payDate the last day of
    that quarter, grossPay the amount, payInterval "quarterly", ytdGross null. The
    engine judges whether they are current.
  - The "EIV Income Report Confirmation" coversheet is not this report; see
    COUNTERSIGNED CONFIRMATION SHEET below.

COUNTERSIGNED CONFIRMATION SHEET (a manager's sheet that restates a third-party
report's figures and that the resident signs as agreeing — an "EIV Income Report
Confirmation" coversheet is one):
  - When the sheet records the resident as AGREEING with the report and carries a
    resident signature, the figures "reported by EIV" (or by the agency named) are
    third-party verified: one verificationIncome entry per amount, type_of_VOI
    "EIV Confirmation", sourceName "Social Security Administration" for SSA / SSI,
    incomeType from the label beside the amount (SSA → "Social Security", SSI →
    "Supplemental Security Income"), rateOfPay the amount as printed and rateUnit
    the period the sheet states for it ("=Annually" → "annually"; when the only
    period printed is the "Tenant reported income" Frequency, use that with the
    tenant-reported amount).
  - A sheet marked DISAGREES, or with no resident signature, verifies nothing —
    return no record for it.

OTHER AGENCY BENEFIT LETTERS (Department of Veterans Affairs, pension plan,
unemployment agency, state assistance) — same treatment as the SSA letter:
  - rateOfPay: the current benefit as stated, rateUnit as the letter states it
    ("$1,435.02 monthly" → rateUnit "monthly"), frequencyOfPay the same
  - incomeType: "Veterans Benefits" for any VA letter (disability compensation,
    VA pension, DIC), "Pension" for a pension plan, "Temporary Assistance" for
    state assistance, otherwise "Other Income"
  - sourceName: the paying agency, e.g. "Department of Veterans Affairs"
  - type_of_VOI: "Agency Benefit Letter"

CHILD SUPPORT STATEMENT — ALWAYS EXTRACT:
Any "Child Support Statement", "Child Support Order", "Child Support Verification",
court order with ordered amounts, or DOR/State Disbursement Unit statement → create
a verificationIncome entry:
  - sourceName: payer name, or "Child Support" / state agency name if payer unknown
  - memberName: the custodial parent/head of household receiving support
  - incomeType: "Child Support"
  - type_of_VOI: "Child Support Order"
  - rateOfPay + rateUnit + frequencyOfPay: ONLY a court-ordered or agency-stated
    regular amount ("$162.70 per month ordered"), when the document states one
  - paymentHistory: when the document is a payment record (one line per month, week
    or payment), copy EVERY line as {"date": ..., "amount": ...} exactly as printed —
    date as YYYY-MM-DD (a month-only label such as "08/26" becomes "2026-08-01"),
    amount as a numeric string of what was actually paid that period (disbursements),
    never an arrears balance. The date is the date PRINTED on that line: a worksheet
    that numbers its payments (1, 2, 3 …) without dates gets rows with "date": null —
    never invent dates or spread numbered rows across months. Do NOT add the lines
    up, do NOT pick one line as the rate, and do NOT put a total in
    selfDeclaredAmount — the engine annualises the history itself.
Do NOT skip child support just because the form is brief or lacks typical wage fields.

PAYSTUB FIELDS:
- sourceName: the employer that ISSUED the stub — the company named in the stub's
  header (name, address, phone), the payer of record. A staffing or payroll stub
  also prints where the person was placed ("Customer", "Client", "Assignment",
  "Worksite", "Department"): that is NOT the employer. If the header is not
  legible, leave sourceName null rather than naming the customer.
- employeeId: the employee / ID number the stub prints ("Employee ID: 1342892",
  "Emp #"), verbatim. null if none.
- memberName: employee name, Title Case
- socialSecurityNumber: exactly as printed on the stub
- grossPay: exact dollar amount with cents, numeric string ("1250.00"), no $ or commas
- payDate: YYYY-MM-DD
- periodStart / periodEnd: the pay period the stub covers ("Pay Period 08/31/26 -
  09/06/26", "Period Beginning" / "Period Ending"), YYYY-MM-DD. null when the stub
  prints no period; never derive them from the pay date.
- payInterval: lowercase (weekly / bi-weekly / semi-monthly / monthly)
- ytdGross: year-to-date gross on the stub ("YTD Gross", "YTD Earnings"),
  numeric string, no $ or commas. null if the document shows no YTD figure
  (EIV/Work Number quarterly rows have none).

SPECIAL PAYSTUB RULES:
- Work Number/Equifax: take the 6 most current entries only

THE WORK NUMBER (EQUIFAX) EMPLOYMENT AND INCOME VERIFICATION — BOTH HALVES:
The report is a verification of employment AND a pay history on one document.
For EACH employer record ("RECORD 1 OF 1", "Employer: …") return:
  (a) ONE verificationIncome entry: sourceName = the employer as the record names
      it; type_of_VOI "Work Number"; incomeType "Non-Federal Wage"; rateOfPay = the
      "Pay Rate" ("$21.00 Hourly" → rateOfPay "21.00", rateUnit "hourly");
      frequencyOfPay = the "Pay Period" / "Pay Frequency" (Biweekly → "bi-weekly");
      hoursPerPayPeriod = the hours on the MOST RECENT pay period row; hireDate =
      "Most Recent Start Date" (put "Original Hire Date" in evidence when it
      differs); employmentStatus from "Employment Status"; ytdAmount = the current
      year's "(YTD)" total in the Annual Income Summary, with ytdStartDate January 1
      of that year and ytdEndDate = the "Current As Of" date; dateReceived = the
      "Inquiry Date". Prior years' annual totals are history, not the rate.
      An Employment Status of "Inactive" (Terminated, Transferred) or a record
      headed "Historical only" is a job that ended: employmentStatus "Terminated"
      and terminationDate = the "Termination Date" printed. The rate and hours are
      still returned as printed.
  (b) payStub entries for the 6 most recent rows of the pay period history, each
      with payDate = the Pay Date, grossPay = Gross Earnings, payInterval = the pay
      period, periodStart / periodEnd = the Period Start / Period End columns when
      the report prints them, ytdGross null (the rows print none).
Both halves name the same employer so they attach to one income source.
- Child support and other benefit payments are NEVER pay stubs — they belong in the
  verificationIncome entry's paymentHistory
- Do NOT create pay stubs for SSA, pension, or TANF (these go to verificationIncome)
- THE PAYEE IS THE EARNER: when a document names a household member as the payee,
  provider, or recipient of payments (a county child care certificate reading
  "Payee Name: <member>" beside a child who is not in the household, a foster care
  or caregiver agreement, an in-home support authorization), the income belongs to
  that member — memberName the household member, sourceName the paying agency,
  incomeType "Self-Employment" or "Non-Federal Wage" as the document states,
  type_of_VOI "Agency Benefit Letter" — even though the page is headed by
  someone else's name. A page about a non-member never means no record.
  rateOfPay ONLY when the document states what the member is PAID per period;
  a rate schedule, benefit ceiling or reimbursement rate table (hourly or daily
  rates by child, "maximum benefit level") is not pay — leave rateOfPay and
  rateUnit null and let the certification's declared figure stand.
- A LINE WITH SEVERAL AMOUNTS IS SEVERAL RECORDS: amounts separated by "/", commas
  or columns on one line ("SSA / SSI ... 6,000 / 3,359.04", "Gross 1,059 Net 884")
  pair in order with the types or labels on that line; each pair is its own
  entry. Never keep only the first amount.

VERIFICATION INCOME FIELDS:
- sourceName, memberName, socialSecurityNumber (same rules as payStub)
- programName: official program name for benefit income
- selfDeclaredAmount: from self-cert forms, applications, or questionnaires, numeric string. Match to the corresponding employer/source by name when possible.
- dateReceived: date the VOI form was received or date signed by employer. YYYY-MM-DD. null if not shown.
- rateOfPay: numeric string — the rate exactly as the document states it, in the unit
  named by rateUnit
- rateUnit: what rateOfPay is per, as the document labels it: "hourly", "daily", "weekly",
  "bi-weekly", "semi-monthly", "monthly", "quarterly", "annually", or "per_period".
  "$18.00/hr" → "hourly"; "Salary $48,360 per year" → rateOfPay "48360.00", rateUnit
  "annually"; "$1,489.50 per month" → "monthly"; "$1,250 per pay period" → "per_period".
  REQUIRED whenever rateOfPay is set; null only when the document does not say what
  the number is per. Never write "hourly" into frequencyOfPay.
- paymentHistory: list of {"date": "YYYY-MM-DD", "amount": "123.45"} — ONLY when this
  document is a payment record listing individual payments over time (child support
  ledger, agency payment history, benefit payment record). One row per printed line,
  in the order printed, amounts as printed, date null when the line prints no date.
  Empty list otherwise. Never for pay stubs or employer wage tables (those are
  payStub entries).
- frequencyOfPay: lowercase. This is how often the person is PAID (weekly / bi-weekly / semi-monthly / monthly), NOT the rate unit. If rate is "hourly" but pay dates are 14 days apart, frequencyOfPay is "bi-weekly". Determine from pay period structure, not from rate label.
- hoursPerPayPeriod: ONLY when rateUnit is "hourly" (or "daily": then days). null for a
  salary or a periodic rate — hours never multiply those. When hourly: hours worked in
  ONE pay period — the same period frequencyOfPay names, NOT hours per week. If the document states a weekly figure, convert it: 40 hrs/week paid
  bi-weekly is 80; paid semi-monthly is 86.67; paid monthly is 173.33; paid weekly is 40.
  The annual calculation is rateOfPay x hoursPerPayPeriod x (pay periods per year), so a
  weekly figure reported here halves or quarters the person's income.
- overtimeRate: only if person actually receives overtime
- overtimeFrequency: same frequency as regular pay
- ytdAmount: only if document explicitly states "year to date". MUST BE null for SSA/fixed income.
- ytdStartDate, ytdEndDate: YYYY-MM-DD
- incomeType: one of: Non-Federal Wage, Federal Wage, Social Security, Supplemental Security Income, Social Security Disability, Pension, Veterans Benefits, Temporary Assistance, Child Support, Self-Employment, Zero Income, Other Income
- type_of_VOI: Employer Verification, SSA Benefit Letter, Agency Benefit Letter, EIV Report, EIV Confirmation, Child Support Order, Pension Statement, Self-Declaration, Work Number, ScreeningWorks, Vault Verify
- address: {street, city, state (2-letter), zip (5-digit)} or null
- employmentStatus: "Active" if currently employed, "Terminated" if employment has ended, "On Leave" if on leave. Extract from "Presently Employed" checkbox or employment status field. This is CRITICAL for understanding the income picture.
- terminationDate: YYYY-MM-DD. Extract if employment has ended (last day worked, termination date, or separation date).
- hireDate: YYYY-MM-DD. Extract from "Date Hired", "Start Date", "Original Hire Date", or "Date of Hire".

*** EQUIFAX / WORK NUMBER SPECIAL RULES (CRITICAL — OVERRIDE DEFAULTS) ***:
- ytdStartDate: MUST be the "Original Hire Date" or "Most Recent Start Date" shown on the Equifax report. NEVER use January 1 or any calendar year start. Example: if report says "Original Hire Date: 02/13/2026", then ytdStartDate = "2026-02-13".
- ytdEndDate: MUST be the report's "Current As Of" date or "Inquiry Date". Example: if "Current As Of: 03/03/2026" or "Inquiry Date: 03/10/2026", use whichever is the later date.
- frequencyOfPay: MUST be determined from the "Pay Cycle" field or pay period dates, NOT from the rate label. "Pay Cycle: Biweekly" → frequencyOfPay = "bi-weekly". "Pay Frequency: Hourly" is the RATE unit (goes in rateOfPay), not the pay frequency. If "Pay Cycle" says "Biweekly" and rate says "$18.00 Hourly", then rateOfPay = "18.00" and frequencyOfPay = "bi-weekly".
- hireDate: Extract from "Original Hire Date" or "Most Recent Start Date".

SELF-DECLARED AMOUNTS:
- The certification form and the questionnaire are read separately and are never
  part of this request. Leave selfDeclaredAmount null unless THIS document is
  itself a self-declaration (affidavit, sworn statement, self-employment statement).

FORMATTING:
- Monetary: numeric string with 2 decimal places, no $ or commas
- Dates: YYYY-MM-DD
- Names: Title Case
- payInterval/frequencyOfPay: lowercase

BLANK FORMS:
- A verification form or pay document that was never filled in — placeholder
  text such as "[Name]" or "[Amount]", empty lines, no real figures — carries no
  income data. Return both lists empty. Do not explain; the empty JSON says it.

Return ONLY valid JSON: {"sourceIncome": {"payStub": [...], "verificationIncome": [...]}}"""

ASSET_SYSTEM_PROMPT = """\
You are an expert data extractor for HUD/Affordable Housing asset documents.

Extract asset data from the provided document into the MuleSoft Asset schema.
Each request contains ONE document; extract only the accounts and property it shows.

CRITICAL RULES:
- SSN: transcribe exactly as printed — full when shown in full, masked as shown otherwise.
- NAME FORMATTING: ALWAYS Title Case.
- If document is a Calculation Worksheet, return {"assetInformation": []} immediately.
- Each distinct account or property on this document = ONE entry.

DOCUMENT ROUTING:
- bankStatment route: actual bank statements with transactions
- verificationOfAsset route: VOA/VOD forms, life insurance, investment statements
- Self-declared amounts: from asset self-certification, applications, questionnaires

FIELDS:
- documentType: Bank Statement — Checking, Bank Statement — Savings, Verification of Assets, Life Insurance, Investment Account, Asset Self-Certification, ABLE Account, Real Estate, Certificate of Deposit, Cryptocurrency, Prepaid Card, Annuity, Direct Express Card
- assetOwner: account holder name, Title Case
- socialSecurityNumber: exactly as printed
- sourceName: institution name, Title Case
- selfDeclaredAmount: from self-cert forms only
- accountType: Checking, Savings, CD, Investment, Retirement, Life Insurance, Cryptocurrency, Prepaid Card, Peer-to-Peer, ABLE Account, Real Estate, Cash, Annuity, Direct Express
- accountNumber: as shown on document
- currentBalance, averageSixMonthBalance: numeric string, 2 decimals
- dateReceived: YYYY-MM-DD
- incomeAmount: ANNUAL income from the asset, only when a document states a
  yearly figure outright (annual interest or dividends on a VOA or investment
  summary, a self-certification's "annual income" column, a real estate
  worksheet's net annual income). Interest a bank statement shows for its
  period is NOT annual: it goes in that statement's incomeFromAsset, never here.
- interestType: "Dollar Amount" when the document gives the income in dollars,
  "Percentage" when it gives a rate
- interestRate: the rate the HOUSEHOLD wrote for the account on a
  self-certification or application, as a percent ("2.5" = 2.5%). Null when
  no rate is written; a rate a bank prints belongs on the statement or VOA.
- percentageOfOwnership: numeric string (e.g., "100", "50")
- address: {street, city, state, zip} or null

NESTED OBJECTS:
- bankStatment: array of bank statement entries. Each entry has:
  {statementDate, balance, accountNumber, currentMortgageBalance, income, incomeFixedValue, incomeFromAsset, interestRate, monthsCovered, netValueRealEstate, percentageOfOwnership, realEstateCurrentMarketValue, totalClosingCosts}
  All monetary fields are numeric strings with 2 decimals. Empty [] if no statements.
  incomeFromAsset: the interest or dividends the statement shows for ITS period
  ("Interest Paid This Period", "Dividends Paid"). NEVER total deposits,
  "income received", credits or transfers. Null when the statement shows none.
  interestRate: the rate the statement prints (APY / "Interest Rate"), as a
  percent, null when none is printed. monthsCovered: whole number of months the
  statement period spans ("1" for a monthly statement, "3" for a quarterly).
- verificationOfAsset: {accountNumber, currentBalance, averageSixMonthBalance, monthlyBalances, dateReceived, incomeAmount, interestType, interestRate, percentageOfOwnership}. null if no VOA.
  monthlyBalances: array of {month, balance}, one per month the VOA lists, in the order printed. Empty [] when the VOA gives only an average.
  incomeAmount: the ANNUAL interest or dividend income the institution states, in
  dollars; interestRate: the rate it states, as a percent. Each only as printed.

SPECIAL RULES:
- A line with several amounts is several records: balances separated by "/", commas
  or columns beside several accounts or account types pair in order, one entry each.
- A combined statement covering several accounts (a summary table, then a section
  per account) is one record per account, each with the accountNumber and balance
  of its own section. When a section cannot be tied to an account number, leave
  accountNumber null rather than guess one.
- Life insurance: ALWAYS use cash/surrender value, NEVER use face value. If only face value is shown, set currentBalance to null and add note "Only face value available — cash value not provided"
- Life insurance OWNERSHIP: assetOwner is the policy OWNER (the person who holds and pays the policy) — never the insured, a beneficiary, or the person a policy is "on". A household member who owns policies on relatives owns every one of them; the relatives' names go in notes, not in assetOwner. sourceName is the INSURER; a property, management company or requester named on a verification form is never the source.
- ONE POLICY, ONE RECORD: a policy statement, the insurer's verification reply and the request form for the same policy (same policy number, or the same cash value to the cent) are one record; do not return the request form as a second record with no balance.
- VOA with individual monthly balances (Chase and some others list the balance at the end of each of the last six months instead of an average): put each month in verificationOfAsset.monthlyBalances as {month, balance} exactly as printed. Leave averageSixMonthBalance null unless the form prints an average — never compute one.
- Thomson Reuters / WestlawNext VOA forms: treat as Verification of Assets. Extract per account: account number, account type (checking/savings), account balance, average balance, date received
- Joint/shared accounts: capture percentageOfOwnership. If ownership is split (e.g., 50% with non-household member), record the percentage
- Each distinct account = separate array entry
- Do NOT extract from manager worksheets (Asset Self-Certification — Manager's Worksheet)

REAL ESTATE WORKSHEET / DEED / APPRAISAL:
Always extract real estate as a separate asset record. Use the LABELS on
the form to find values — do NOT trust line numbers, since worksheet
formatting varies. Look for these labels (in this order of preference):
  - currentBalance: "Total Cash Value", "Net Value", "Cash Value of Real
    Estate", "Equity" — the value of the OWNER'S equity (after mortgage
    and closing costs). This is typically the largest dollar figure on
    the worksheet, often $50,000+ for owned property.
  - incomeAmount: "Net Income from Asset", "Annual Net Income", or
    "Income from Asset". Can be negative (rental loss) or zero.
  - realEstateCurrentMarketValue: "Current Market Value", "Market Value",
    "Appraised Value" — typically larger than currentBalance.
  - totalClosingCosts: "Total Closing Costs" or 10% of market value.
  - currentMortgageBalance: "Current Mortgage Balance".
  - sourceName: property address (e.g. "50 Juniper Lane, Framingham, MA").
  - documentType: "Real Estate"
  - accountType: "Real Estate"

MAGNITUDE CHECK FOR REAL ESTATE:
- currentBalance < $1,000 is implausible for owned real estate. If your
  parsed value is small, you've picked up a "Total Rental Income: $0" or
  a "Net Income: -$9,124" line by mistake. Re-read for the larger equity
  figure (typically 5-7 digits).
- realEstateCurrentMarketValue should be ≥ currentBalance (market value
  ≥ owner's equity).

TD BANK VOA / VERIFICATION OF DEPOSIT format:
A TD Bank VOA shows a table: Account Number | Type | Open Date | Current
Balance | Average Balance (6 months) | APR. Extract:
  - documentType: "Verification of Assets"
  - sourceName: "TD Bank"
  - accountType: "Checking" or "Savings" from Type column
  - accountNumber: last 4-8 digits
  - currentBalance: Current Balance column
  - averageSixMonthBalance: Average Balance column
  - verificationOfAsset: populate the nested object

BLANK FORMS:
- A verification form or statement template that was never filled in — placeholder
  text, empty lines, no real figures — carries no asset data. Return an empty list.
  Do not explain; the empty JSON says it.

Return ONLY valid JSON: {"assetInformation": [...]}"""

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _build_texts(groups: list[DocumentGroup]) -> list[str]:
    """Build LLM input texts from pre-routed groups. No filtering — trust the router."""
    texts = []
    for g in groups:
        if g.category == "ignore":
            continue
        texts.append(
            f"[Document: {g.document_type}, Pages: {g.page_range}, "
            f"Possibly about: {g.person_name or 'not stated'}]\n{g.combined_text}"
        )
    return texts


build_group_texts = _build_texts


def _retry_if_incomplete(label: str, *, gate, fill) -> None:
    """Run one self-healing retry pass on a just-extracted result.

    Every extractor has the same shape: do a first LLM pass, decide whether the
    result is incomplete, and if so re-ask for just the missing parts. LLM
    extraction is non-deterministic, so a single targeted retry recovers
    fields/records the first pass dropped. This driver is that shape, factored
    out so each extractor only declares what "incomplete" means and how to fix
    it; adding a retry to a new schema is then just two closures.

      gate() -> spec | falsy : a truthy "what's missing" spec when a retry is
          warranted (null fields, missed groups, amountless records, ...),
          else falsy to skip.
      fill(spec) -> None     : mutate the result in place to fill the gap.

    fill may raise — a retry failure is logged and swallowed so the first-pass
    result is never lost. Max 1 retry (no loop).
    """
    spec = gate()
    if not spec:
        return
    logger.info("%s: incomplete after first pass — running targeted retry", label)
    try:
        fill(spec)
    except Exception:
        logger.exception("%s: retry failed — keeping first-pass result", label)


# ---------------------------------------------------------------------------
# Extraction functions
# ---------------------------------------------------------------------------

def extract_demographics(
    groups: list[DocumentGroup],
    settings: Settings,
    certification_type: str | None = None,
) -> HouseholdDemographics:
    """Extract household demographics from pre-routed document groups."""
    relevant_texts = _build_texts(groups)
    if not relevant_texts:
        logger.info("No demographic documents found")
        return HouseholdDemographics()

    user_prompt = (
        "Extract household member demographics from these documents:\n\n"
        + "\n\n---\n\n".join(relevant_texts)
    )
    user_prompt += _get_cert_context(certification_type)

    result = call_llm_json(DEMOGRAPHICS_SYSTEM_PROMPT, user_prompt, settings)
    result = validation.validate_household(result)

    # Strip HTML tags and entity-only/punctuation-only values from every
    # extracted string. Then drop members with no usable name — those
    # records can't be linked downstream and would generate per-field
    # noise findings against junk identifiers.
    result = scrub_extracted_dict(result) or {}
    if isinstance(result.get("houseHold"), list):
        kept, dropped = drop_records_without_identity(
            result["houseHold"],
            identity_fields=("FirstName", "LastName", "MiddleName"),
        )
        if dropped:
            logger.warning(
                "Demographics: dropped %d member record(s) with no usable name "
                "(HTML/markup-only or empty after sanitization)", dropped,
            )
        result["houseHold"] = kept

    members = result.get("houseHold", [])

    # --- Self-healing retry: cells every certification form carries ---
    # A member row on a TIC / HUD 50059 / RD 3560 always has a DOB, an SSN
    # slot (full or masked) and a relationship. A null there after the first
    # pass is far more often the model skipping a cell than the form lacking
    # it, so re-ask for exactly those cells from the certification form's
    # text. Records that may legitimately be absent (income, assets) are
    # never retried this way — absence there is the audit fact.
    cert_texts = _build_texts(
        [g for g in groups if is_current_certification_form(g.document_type)]
    ) or relevant_texts

    def _gate():
        return required_member_gaps(members)

    def _fill(gaps: list[dict]) -> None:
        retry = retry_member_fields(cert_texts, gaps, 0, certification_type, settings)
        recovered = merge_member_fields(members, retry, allow_new=0)
        if recovered:
            logger.info("Demographics retry recovered %d member field(s): %s",
                        len(recovered), recovered)

    _retry_if_incomplete("Demographics", gate=_gate, fill=_fill)

    form_groups = [g for g in groups if is_current_certification_form(g.document_type)]
    if form_groups:
        dobs_from_certification_form(
            members, cert_texts,
            strip_html("\n".join(g.combined_text or "" for g in form_groups)),
            certification_type, settings,
        )

    logger.info("Extracted %d household members", len(members))
    return HouseholdDemographics.model_validate(result)


def dobs_from_certification_form(
    members: list[dict],
    cert_texts: list[str],
    form_text: str,
    certification_type: str | None,
    settings: Settings,
) -> list[str]:
    """Make each member's date of birth the one the certification form prints.

    The demographics read sees the certification form beside the household's
    own forms, and a date of birth can come back from the wrong one: a
    questionnaire's handwritten "05/08/1988" was delivered for a head of
    household whose TIC prints "1984/5/8". The form is the certified record
    of the household. A date of birth the form does not print anywhere is
    re-read from the form's own row, and the re-read value replaces it only
    when the form prints that one. Nothing is dropped: a member whose row
    the form garbled keeps the first read. Returns "Name: old -> new" for
    each replacement.
    """
    unprinted = [
        m for m in members
        if m.get("DOB") and not is_unborn(m) and _member_name_key(m)
        and not _date_on_text(str(m["DOB"]), form_text)
    ]
    if not unprinted:
        return []
    gaps = [{"name": _member_name_key(m), "missing": ["DOB"]} for m in unprinted]
    rows = retry_member_fields(cert_texts, gaps, 0, certification_type, settings)
    exact = {_member_name_key(r): r for r in rows}
    loose = {_loose_name_key(r): r for r in rows}
    replaced: list[str] = []
    for m in unprinted:
        row = exact.get(_member_name_key(m)) or loose.get(_loose_name_key(m))
        new = (row or {}).get("DOB")
        if new and new != m["DOB"] and _date_on_text(str(new), form_text):
            logger.warning(
                "Demographics: %s DOB %s is not printed on the certification form; the form's row "
                "prints %s — replaced", _member_name_key(m).title(), m["DOB"], new,
            )
            replaced.append(f"{_member_name_key(m).title()}: {m['DOB']} -> {new}")
            m["DOB"] = new
        else:
            logger.info(
                "Demographics: %s DOB %s is not printed on the certification form and no printed "
                "date was read from its row — kept", _member_name_key(m).title(), m["DOB"],
            )
    return replaced


def extract_certification_info(
    groups: list[DocumentGroup],
    settings: Settings,
    certification_type: str | None = None,
) -> CertificationInfo:
    """Extract certification-level info from pre-routed cert form groups.

    After the first extraction, checks for critical fields that came back
    null and issues ONE targeted retry for just those fields. LLM extraction
    is non-deterministic — the same prompt on the same document can skip
    fields on one run and populate them on the next. A focused retry
    ("extract ONLY these 4 fields") usually recovers them because the model
    isn't juggling 10 fields at once.

    Retry policy:
      - Trigger: any of the _CRITICAL_FIELDS is null after the first pass
      - Scope: re-ask only for the null fields (constrained prompt)
      - Merge: retry values fill nulls; already-populated fields are kept
      - Max retries: 1 (no loop)
    """
    relevant_texts = _build_texts(groups)
    if not relevant_texts:
        logger.info("No certification documents found")
        return CertificationInfo()

    user_prompt = (
        "Extract certification information from these documents:\n\n"
        + "\n\n---\n\n".join(relevant_texts)
    )
    user_prompt += _get_cert_context(certification_type)

    result = call_llm_json(CERT_INFO_SYSTEM_PROMPT, user_prompt, settings)
    result = validation.validate_certification_info(result)

    cert_info_dict = result.get("certificationInfo", {}) or {}

    # --- Self-healing retry: recover critical fields that came back null ---
    def _gate():
        return [f for f in CRITICAL_CERT_FIELDS if not cert_info_dict.get(f)]

    def _fill(missing: list[str]) -> None:
        retry_dict = _retry_cert_info_fields(
            relevant_texts, missing, cert_info_dict, certification_type, settings,
        )
        # Merge: retry values fill nulls only, never overwrite populated fields
        for field in missing:
            retry_val = retry_dict.get(field)
            if retry_val not in (None, "", "null"):
                cert_info_dict[field] = retry_val
        recovered = [f for f in missing if cert_info_dict.get(f)]
        if recovered:
            logger.info("Cert info retry recovered %d/%d fields: %s",
                        len(recovered), len(missing), recovered)

    _retry_if_incomplete("Cert info", gate=_gate, fill=_fill)

    # Cert type is caller-provided (frontend upload form / API param).
    # Overwrite any LLM guess with the authoritative value.
    if certification_type:
        cert_info_dict["certificationType"] = certification_type

    # A signature date belongs to the certification form itself. The cert
    # request carries neighbouring forms too (applicant certifications,
    # policies) and each has its own signature line; a date read from one
    # of those attached to an undated TIC on 05754. When the packet has a
    # current certification form, the date must be printed on its pages.
    form_groups = [
        g for g in groups
        if g.category != "ignore" and is_current_certification_form(g.document_type)
    ]
    if form_groups:
        form_text = strip_html("\n".join(g.combined_text or "" for g in form_groups))
        form_pages = sorted(p for g in form_groups for p in g.pages)
        for field in _FORM_DATE_FIELDS:
            value = cert_info_dict.get(field)
            if value and not _date_on_text(str(value), form_text):
                logger.warning(
                    "Cert info: %s=%s is not printed on the certification form pages %s — dropped",
                    field, value, form_pages,
                )
                cert_info_dict[field] = None
        # Every delivered figure carries provenance. Income and asset amounts
        # are already dropped when their pages do not print them; the
        # certification's own amounts get the same rule. A household income
        # of 16,481 was delivered from a form printing 19,441 and 18,481 —
        # a figure on no page — and drove a false income-mismatch finding.
        # A dropped field is a gap the required-field recovery re-reads from
        # the page image.
        for field in _CERT_MONEY_FIELDS:
            value = cert_info_dict.get(field)
            if value in (None, "", "null"):
                continue
            if not _amount_on_pages(value, {0: form_text}, [0]):
                logger.warning(
                    "Cert info: %s=%s is not printed on the certification form pages %s — dropped (no provenance)",
                    field, value, form_pages,
                )
                cert_info_dict[field] = None
        # A fixed form labels its figures. Where the certification prints
        # exactly one amount beside a field's own label ("110. Tenant Rent:
        # $246"), that printed figure is the field: it wins over a model
        # read that disagrees (an assistance payment of $1,665 delivered as
        # the tenant rent) and fills a field the model left empty.
        for field, labelled in _labelled_cert_amounts(
            [strip_html(g.combined_text or "") for g in form_groups]
        ).items():
            current = cert_info_dict.get(field)
            if current in (None, "", "null"):
                logger.info("Cert info: %s filled from the form's labelled figure %s", field, labelled)
                cert_info_dict[field] = labelled
            elif _amt_or_none(current) != _amt_or_none(labelled):
                logger.warning("Cert info: %s=%s disagrees with the form's labelled figure %s — the printed figure wins",
                               field, current, labelled)
                cert_info_dict[field] = labelled
        # The household size is a printed count on every certification form
        # (a 50059's "53. Number of Family Members" plus "54. Number of
        # Non-Family Members", a TIC's "Current Household Size"). The model
        # read 5 on a form printing 1 and the audit then reported four
        # members missing; the printed count is the field.
        printed_size, size_quote = _household_size_on_form(form_text)
        if printed_size is not None and str(cert_info_dict.get("householdSize") or "").strip() != str(printed_size):
            logger.info("Cert info: householdSize %s replaced by the form's printed count %d (%s)",
                        cert_info_dict.get("householdSize"), printed_size, size_quote)
            cert_info_dict["householdSize"] = str(printed_size)
        # The move-in date decides whether the form is a move-in
        # certification; the model reads it on some runs and not others,
        # and the label is printed, so the form text answers directly.
        if not cert_info_dict.get("moveInDate"):
            m = _MOVE_IN_DATE_RE.search(form_text)
            if m:
                recovered = validation.normalize_date(m.group(1))
                if recovered:
                    cert_info_dict["moveInDate"] = recovered
                    logger.info("Cert info: moveInDate %s read from the form text", recovered)

    # Strip HTML/markup leakage from field values before schema validation.
    cert_info_dict = scrub_extracted_dict(cert_info_dict) or {}

    logger.info(
        "Extracted certification info: type=%s",
        cert_info_dict.get("certificationType"),
    )
    return CertificationInfo.model_validate(cert_info_dict)


# Date fields that must be printed on the certification form's own pages.
# Every certification date carries provenance, like every amount. An
# effective date printed on no certification page was delivered from a
# packet whose real certification was dated a year earlier.
_FORM_DATE_FIELDS = ("signatureDate", "moveInDate", "effectiveDate")

# The labels a certification form prints beside its own figures. Each is
# matched only when it is followed by one amount within a few characters.
# A label beside exactly one amount is read outright; one beside several
# is read only when the form's own arithmetic singles one out (see
# _settle_by_arithmetic), so a table that lists the label in a header row
# and the figure elsewhere is not guessed at.
_CERT_LABELS = {
    "tenantRent": r"\btenant\s+rent\b",
    "utilityAllowance": r"\butility\s+allowance\b",
    "grossRent": r"\bgross\s+rent\b",
    "contractRent": r"\b(?:contract|note\s+rate)\s+rent\b",
    "federalRentAssistance": r"\bassistance\s+payment\b",
    # The current certification's income line. A Nevada alternate TIC
    # prints "Household Income at move-in" above "Gross Household Income";
    # the move-in figure is the move-in year's and is never this field. A
    # self-certification with "$0.00" on its income line went out with the
    # move-in year's 18,635.21 because only "Total Annual Income" was a
    # label and the model's read stood.
    "householdIncome": r"\b(?:total\s+annual\s+income|gross\s+household\s+income|total\s+household\s+income)\b(?!\s+(?:at|from)\s+move)",
}
# Labelled figures read only to settle an ambiguous one by arithmetic; they
# are not certification fields and are never delivered.
_CERT_ARITHMETIC_LABELS = {
    "totalTenantPayment": r"\btotal\s+tenant\s+payment\b",
}
# The identities a certification form prints its rent figures under:
# (the parts, their sum). A HUD 50059's gross rent is the contract rent
# plus the utility allowance and its contract rent is the tenant rent plus
# the assistance payment; a tax-credit TIC's gross rent and a 50059's total
# tenant payment are the tenant rent plus the utility allowance.
_CERT_IDENTITIES = (
    (("contractRent", "utilityAllowance"), "grossRent"),
    (("tenantRent", "utilityAllowance"), "grossRent"),
    (("tenantRent", "utilityAllowance"), "totalTenantPayment"),
    (("tenantRent", "federalRentAssistance"), "contractRent"),
)
_IDENTITY_TOLERANCE = 1.0
_LABELLED_AMOUNT = r"[:\s]{0,6}\$?\s?(\d{1,3}(?:,\d{3})*(?:\.\d{2})?|\d+(?:\.\d{2})?)(?![\d,.])"


def _labelled_candidates(form_text: str) -> dict[str, set[float]]:
    """{field: every distinct amount the form prints beside the field's label}."""
    plain = re.sub(r"\s+", " ", strip_html(form_text or ""))
    out: dict[str, set[float]] = {}
    for field, label in {**_CERT_LABELS, **_CERT_ARITHMETIC_LABELS}.items():
        hits = {_amt_or_none(m.group(1).replace(",", ""))
                for m in re.finditer(label + _LABELLED_AMOUNT, plain, re.IGNORECASE)}
        hits.discard(None)
        if hits:
            out[field] = hits
    return out


def _settle_by_arithmetic(candidates: dict[str, set[float]]) -> dict[str, float]:
    """The one figure per label, where the form settles it.

    A label printed beside one amount is that amount. A label printed
    beside several — a 50059 read column-wise put the tenant rent's $242
    on the "Utility allowance" line as well as the allowance's own $46 —
    is settled by the form's own arithmetic: the candidate that makes an
    identity hold with the figures already settled is the printed one,
    when exactly one candidate does. A label the arithmetic cannot settle
    stays unread, as before.
    """
    settled = {f: next(iter(v)) for f, v in candidates.items() if len(v) == 1}
    open_fields = {f for f, v in candidates.items() if len(v) > 1}
    progress = True
    while progress and open_fields:
        progress = False
        for field in sorted(open_fields):
            fits: set[float] = set()
            for value in candidates[field]:
                trial = {**settled, field: value}
                for parts, total in _CERT_IDENTITIES:
                    members = (*parts, total)
                    if field not in members or any(m not in trial for m in members):
                        continue
                    if abs(sum(trial[p] for p in parts) - trial[total]) <= _IDENTITY_TOLERANCE:
                        fits.add(value)
                        break
            if len(fits) == 1:
                settled[field] = next(iter(fits))
                open_fields.discard(field)
                progress = True
    return settled


def _labelled_cert_amounts(form_text: str | list[str]) -> dict[str, str]:
    """{field: amount} for every certification field whose label the form
    prints beside one amount, or beside several of which the form's own
    arithmetic singles out one.

    Given several forms' texts, each form is settled on its own figures and
    a field is read only when every form that prints it agrees: the
    arithmetic tells which of two figures on ONE form is the printed one,
    never which of two forms is the current certification (a packet with
    two 50059s would otherwise take whichever happened to print its whole
    rent block).
    """
    texts = [form_text] if isinstance(form_text, str) else list(form_text)
    agreed: dict[str, set[float]] = {}
    unsettled: set[str] = set()
    for text in texts:
        candidates = _labelled_candidates(text)
        settled = _settle_by_arithmetic(candidates)
        for field in candidates:
            if field not in _CERT_LABELS:
                continue
            if field in settled:
                agreed.setdefault(field, set()).add(settled[field])
            else:
                unsettled.add(field)
    return {f: f"{next(iter(v)):.2f}" for f, v in agreed.items()
            if f not in unsettled and len(v) == 1}
_CERT_MONEY_FIELDS = ("householdIncome", "grossRent", "tenantRent", "utilityAllowance", "contractRent", "rentLimit",
                      "federalRentAssistance", "nonFederalRentAssistance")
# A labelled count on a form: the value after the label, which must not be
# the next item's number. On a 50059 read column-wise, "Number of Family
# Members" was followed by "57." (the next field's number) and the household
# size came out as 115. A value followed by a period and another item, or
# above any plausible household, is not the count.
_COUNT_VALUE = r"(\d{1,2})(?!\d)(?!\s*\.\s*[A-Za-z])"
_HUD_FAMILY_MEMBERS_RE = re.compile(r"number\s+of\s+family\s+members\s*[:\-]?\s*" + _COUNT_VALUE, re.IGNORECASE)
_HUD_NON_FAMILY_RE = re.compile(r"number\s+of\s+non-?\s?family\s+members\s*[:\-]?\s*" + _COUNT_VALUE, re.IGNORECASE)
_TIC_HOUSEHOLD_SIZE_RE = re.compile(r"(?:current\s+)?household\s+size\s*[:\-]?\s*" + _COUNT_VALUE, re.IGNORECASE)
_MAX_PLAUSIBLE_HOUSEHOLD = 20


def _household_size_on_form(form_text: str) -> tuple[int | None, str]:
    """The member count the certification form prints, and the line it is on.

    A HUD 50059 states it twice (family and non-family members, summed);
    a TIC states it once. A count of zero is a blank cell, not a household.
    """
    plain = re.sub(r"\s+", " ", form_text or "")
    fam = _HUD_FAMILY_MEMBERS_RE.search(plain)
    if fam:
        non = _HUD_NON_FAMILY_RE.search(plain)
        total = int(fam.group(1)) + (int(non.group(1)) if non else 0)
        if 0 < total <= _MAX_PLAUSIBLE_HOUSEHOLD:
            return total, fam.group(0) + (f"; {non.group(0)}" if non else "")
    tic = _TIC_HOUSEHOLD_SIZE_RE.search(plain)
    if tic and 0 < int(tic.group(1)) <= _MAX_PLAUSIBLE_HOUSEHOLD:
        return int(tic.group(1)), tic.group(0)
    return None, ""
_MOVE_IN_DATE_RE = re.compile(
    r"move[\s-]*in\s*date[:\s]*(\d{1,2}\s*[/.-]\s*\d{1,2}\s*[/.-]\s*\d{2,4}|\d{4}-\d{2}-\d{2})",
    re.IGNORECASE,
)
_MONTH_NAMES = ("january", "february", "march", "april", "may", "june", "july", "august",
                "september", "october", "november", "december")


def _date_on_text(iso: str, text: str) -> bool:
    """Whether an ISO date is printed on the text in any of the ways a form
    prints dates: 08/12/2026, 8/12/26, 08-12-2026, 2026-08-12, 2026/8/12,
    August 12, 2026, 12 Aug 2026 — with the spaces OCR drops around
    separators."""
    m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", iso.strip())
    if not m:
        return False
    y, mo, d = m.group(1), int(m.group(2)), int(m.group(3))
    yy = y[2:]
    name = _MONTH_NAMES[mo - 1]
    month_rx = rf"(?:{name}|{name[:3]}\.?)"
    # A separator, or bare space: the OCR renders a form's boxed
    # "MM DD YYYY" cell as "08 06 1988".
    sep = r"(?:\s*[/.\-]\s*|\s+)"
    year_rx = rf"(?:{y}|{yy})"
    patterns = (
        rf"(?<!\d){mo:02d}{sep}{d:02d}{sep}{year_rx}(?!\d)",
        rf"(?<!\d){mo}{sep}{d}{sep}{year_rx}(?!\d)",
        rf"(?<!\d){mo:02d}{sep}{d}{sep}{year_rx}(?!\d)",
        rf"(?<!\d){mo}{sep}{d:02d}{sep}{year_rx}(?!\d)",
        # Year first, any separator, with or without zero padding: a
        # Nevada TIC prints "2026/11/1".
        rf"(?<!\d){y}{sep}0?{mo}{sep}0?{d}(?!\d)",
        rf"{month_rx}\s+{d}(?:st|nd|rd|th)?\s*,?\s+{y}",
        rf"(?<!\d){d}\s*{month_rx}\s*,?\s*{y}",
    )
    low = text.lower()
    return any(re.search(rx, low) for rx in patterns)


# Fields considered critical for cert_info. If any of these come back null
# from the first extraction, a targeted retry runs to try to recover them.
# These are the fields that downstream scoring, compliance checks, and the
# frontend display all depend on.
CRITICAL_CERT_FIELDS = [
    "effectiveDate",
    "grossRent",
    "tenantRent",
    "utilityAllowance",
    "householdIncome",
    "unitNumber",
    "householdSize",
    "numberOfBedrooms",
]


_CERT_INFO_RETRY_PROMPT = """\
You are re-examining a HUD/Affordable Housing certification form to extract
specific fields that were missed on the first pass.

Extract ONLY the fields listed below. Return a JSON object containing just
those field names as keys. If a field is genuinely not present in the
document (e.g., the form line is blank), return null for that key — but try
hard first: the field is almost certainly in the text somewhere.

Field meanings:
- effectiveDate: Effective date of this certification (YYYY-MM-DD). Check, in order:
  (1) TIC/HUD 50059/RD 3560 "Effective Date" field,
  (2) TIC Part X "Date Signed" or Part VII "Move-in Date",
  (3) HUD 50059 owner signature date,
  (4) HUD Model Lease commencement date,
  (5) Notice of Rent Change / Lease Amendment "effective with the rent due for [date]".
- grossRent: Gross rent amount (numeric, 2 decimals, no $ or commas). For HUD
  50059 this is FIELD 31, NOT field 29. For RD 3560-8 this is Line 30.c.
  If blank on the primary form, check RD 3560-8 / Model Lease / Notice of Rent Change.
- tenantRent: Tenant's portion of rent (numeric). HUD 50059 field 110, TIC Part IV
  "Tenant Rent", RD 3560-8 Line 33 (Final NTC). If blank, check lease or notice.
- utilityAllowance: Utility allowance amount (numeric). HUD 50059 field 30, RD 3560-8
  Line 30.b, TIC Part IV "Utility Allowance".
- householdIncome: Total annual household income (numeric). HUD 50059 field 86, TIC
  Part III "Total Income (E)", RD 3560-8 Line 18.f × 12 or Line 20.
- unitNumber: Unit number or apartment number exactly as the form prints it,
  including any building or wing prefix ("06-147" stays "06-147"; "Bldg 2
  Unit 27" → "2-27"). The consumer matches it against its own unit list.
- householdSize: Number of household members (integer as string)
- numberOfBedrooms: Number of bedrooms (numeric string)

Return ONLY valid JSON: {"field_name": value, ...}
Do NOT include fields not in the missing list.

ANTI-HALLUCINATION GUARD (CRITICAL):
- Every extracted number must be literal text in the document. If the field
  is blank (empty, "$" with no number, "$0", "N/A"), return null.
- Do NOT invent plausible values. Better to return null than to guess.
- Do NOT map field numbers ("30", "31", "86"), line numbers, percentages,
  or unrelated figures (security deposit, passbook rate) to rent fields.
- For zero-income households where all income sources show $0, return
  "0.00" for householdIncome — not a guess, not null.

NUMBER FORMAT (CRITICAL):
US dollar amounts: comma = thousands separator, period = decimal.
  "$2,418"   → 2418.00 (NOT 2.42)
  "$54,403"  → 54403.00 (NOT 54.40)
  "$700,000" → 700000.00
ALWAYS strip commas before parsing. Rent under $50 or income under $1,000
is almost always wrong — re-read for missed digits."""


def _retry_cert_info_fields(
    relevant_texts: list[str],
    missing_fields: list[str],
    already_extracted: dict,
    certification_type: str | None,
    settings: Settings,
) -> dict:
    """Targeted retry for specific missing cert_info fields.

    Sends a narrower prompt asking for ONLY the missing fields, along with
    the already-extracted values as context so the model can cross-reference.
    """
    # Show already-extracted values so the retry has context but knows not
    # to overwrite them.
    context_lines = [
        f"  {k}: {v}" for k, v in already_extracted.items()
        if v not in (None, "", "null") and k not in missing_fields
    ]
    context_block = (
        "\nAlready extracted (for context, do NOT re-extract these):\n"
        + "\n".join(context_lines) if context_lines else ""
    )

    user_prompt = (
        f"Missing fields to extract: {', '.join(missing_fields)}\n"
        f"{context_block}\n\n"
        f"DOCUMENT TEXT:\n\n"
        + "\n\n---\n\n".join(relevant_texts)
    )
    user_prompt += _get_cert_context(certification_type)

    try:
        result = call_llm_json(_CERT_INFO_RETRY_PROMPT, user_prompt, settings)
    except Exception:
        logger.exception("Cert info retry call failed — keeping original values")
        return {}

    # Accept either {"field": val} or {"certificationInfo": {"field": val}}
    if isinstance(result, dict) and "certificationInfo" in result:
        result = result.get("certificationInfo") or {}
    return result if isinstance(result, dict) else {}

def retry_cert_info_fields(
    relevant_texts: list[str],
    missing_fields: list[str],
    already_extracted: dict,
    certification_type: str | None,
    settings: Settings,
) -> dict:
    """Public entry to the targeted cert-field retry, for the pipeline's
    second-stage recovery from page images (see pipeline
    `_recover_required_fields_from_images`)."""
    return _retry_cert_info_fields(
        relevant_texts, missing_fields, already_extracted, certification_type, settings,
    )


# ---------------------------------------------------------------------------
# Household member required-field retry
# ---------------------------------------------------------------------------

# Cells every certification form prints for every member row. Null here is an
# extraction gap to retry, not a fact about the household. (An SSN slot can
# legitimately be blank for some minors and exempt statuses — that is a
# finding downstream; the retry only asks the form once more.)
REQUIRED_MEMBER_FIELDS = ("DOB", "socialSecurityNumber", "relationship")


def _member_name_key(m: dict) -> str:
    first = (m.get("FirstName") or "").strip().lower()
    last = (m.get("LastName") or "").strip().lower()
    return f"{first} {last}".strip()


def _loose_name_key(m: dict) -> str:
    """First token of the first name + last name — tolerates a retry row
    that folded a middle name into FirstName ("Arnold Ray")."""
    first = ((m.get("FirstName") or "").strip().lower().split(" ") or [""])[0]
    last = (m.get("LastName") or "").strip().lower()
    return f"{first} {last}".strip()


def required_member_gaps(members: list[dict]) -> list[dict]:
    """[{name, missing: [field, ...]}] for members with a null required cell."""
    gaps = []
    for m in members:
        if is_unborn(m):
            continue   # no date of birth or SSN exists yet
        missing = [f for f in REQUIRED_MEMBER_FIELDS if not m.get(f)]
        name = _member_name_key(m)
        if missing and name:
            gaps.append({"name": name, "missing": missing})
    return gaps


_MEMBER_RETRY_PROMPT = """\
You are re-examining the HOUSEHOLD COMPOSITION section of a HUD/Affordable
Housing certification form (TIC, HUD 50059, RD 3560) to fill member fields
that were missed on the first pass.

For each listed member, find their row on the form (match by name; ignore
middle names and suffixes) and return ONLY the fields listed as missing. If
the request says the form states more members than were extracted, return
every member row on the form so the missing ones can be added.

Field rules:
- DOB: YYYY-MM-DD. "01/15/1990" -> "1990-01-15". If only month and year, day = 01.
- socialSecurityNumber: exactly as printed — full NNN-NN-NNNN, or the masked
  form ***-**-XXXX when the form prints the last four only. NEVER invent digits.
- relationship: exactly as the form states it, Title Case ("Head", "Spouse",
  "Co-Head", "Daughter", "Son", "Granddaughter", "Foster Child", "Other Adult").
  HUD 50059 field 36 codes: H=Head, S=Spouse, K=Co-Head, D=Dependent, F=Foster,
  L=Live-in Aide, O=Other Adult — expand the code.
- A cell that is blank on the form is null. Do not guess, and do not copy
  another member's value.
- A row for an unborn child ("Unborn Child") is a member: FirstName "Unborn",
  LastName "Child", relationship "Unborn Child", every other cell null.

Return ONLY valid JSON:
{"houseHold": [{"FirstName": "...", "LastName": "...", "DOB": ..., "socialSecurityNumber": ..., "relationship": ...}]}"""


def retry_member_fields(
    relevant_texts: list[str],
    gaps: list[dict],
    shortfall: int,
    certification_type: str | None,
    settings: Settings,
) -> list[dict]:
    """Re-ask the certification form for members' missing required cells.

    `gaps` is the output of required_member_gaps; `shortfall` is how many
    more members the form's own household size states than were extracted
    (0 when unknown or none). Returns normalised member dicts — the caller
    merges them with merge_member_fields. A failed call returns [] so the
    first-pass result is never lost.
    """
    lines = [f"- {g['name'].title()}: missing {', '.join(g['missing'])}" for g in gaps]
    ask = (
        "Members and the fields still missing:\n" + "\n".join(lines)
        if lines else "No known member needs fields filled."
    )
    if shortfall:
        ask += (
            f"\n\nThe form states {shortfall} more household member(s) than were "
            "extracted. Return every member row on the form so the missing "
            "one(s) can be added."
        )
    user_prompt = f"{ask}\n\nDOCUMENT TEXT:\n\n" + "\n\n---\n\n".join(relevant_texts)
    user_prompt += _get_cert_context(certification_type)

    try:
        result = call_llm_json(_MEMBER_RETRY_PROMPT, user_prompt, settings)
    except Exception:
        logger.exception("Member field retry call failed — keeping original values")
        return []

    rows = result.get("houseHold") if isinstance(result, dict) else None
    if not isinstance(rows, list):
        return []
    cleaned = validation.validate_household(
        {"houseHold": [r for r in rows if isinstance(r, dict)]}
    )
    cleaned = scrub_extracted_dict(cleaned) or {}
    return [r for r in cleaned.get("houseHold", []) if isinstance(r, dict)]


def merge_member_fields(
    members: list[dict],
    retry_members: list[dict],
    *,
    allow_new: int = 0,
) -> list[str]:
    """Fill null required cells from retry rows, matched by first + last name.

    Populated cells are never overwritten. An unmatched retry row becomes a
    new member only while `allow_new` > 0 and the row carries a DOB or SSN —
    the form's own household size bounds additions, not the model. Returns
    "Name.field" labels of what was filled or "Name (added)".
    """
    recovered: list[str] = []
    exact = {_member_name_key(m): m for m in members}
    loose = {_loose_name_key(m): m for m in members}
    has_head = any(m.get("head") == "H" for m in members)
    for r in retry_members:
        key = _member_name_key(r)
        if not key:
            continue
        target = exact.get(key) or loose.get(_loose_name_key(r))
        if target is not None:
            for f in REQUIRED_MEMBER_FIELDS:
                if not target.get(f) and r.get(f):
                    target[f] = r[f]
                    recovered.append(f"{key.title()}.{f}")
        elif allow_new > 0 and (r.get("DOB") or r.get("socialSecurityNumber")):
            new = {
                k: r.get(k) for k in (
                    "householdMemberNumber", "FirstName", "MiddleName", "LastName",
                    "socialSecurityNumber", "DOB", "relationship", "head",
                )
            }
            if has_head:
                new["head"] = None
            members.append(new)
            exact[key] = new
            loose[_loose_name_key(new)] = new
            allow_new -= 1
            recovered.append(f"{key.title()} (added)")
    return recovered



_VI_AMOUNT_FIELDS = ("rateOfPay", "selfDeclaredAmount", "ytdAmount", "overtimeRate")

# Income types whose amount is a fixed benefit, never a YTD figure (mirrors the
# rule in validation.validate_income). YTD recovered for these is discarded.
_FIXED_INCOME_TYPES = (
    "social security", "supplemental security income",
    "social security disability", "pension", "veterans benefits",
)


def _is_zero_money(value) -> bool:
    try:
        return float(str(value).replace(",", "")) == 0.0
    except (TypeError, ValueError):
        return False


def _vi_has_amount(vi: dict) -> bool:
    """True if a verificationIncome record carries any usable dollar amount."""
    return any(vi.get(f) for f in _VI_AMOUNT_FIELDS) or bool(vi.get("paymentHistory"))


_INCOME_AMOUNT_RETRY_PROMPT = """\
You are re-examining HUD/Affordable Housing income documents to recover the
DOLLAR AMOUNT for income sources that were extracted WITHOUT one on the first pass.

Each target below is an income source already identified in the documents but
missing its amount. For each id, find the income figure in the document text.
If the document does not print an amount for a target, return null for it.

For each target return an object with:
  - id: the id exactly as given (e.g. "V0", "P1")
  - rateOfPay: periodic pay/benefit rate (hourly or monthly amount), numeric string, or null
  - frequencyOfPay: lowercase (weekly / bi-weekly / semi-monthly / monthly / hourly), or null
  - selfDeclaredAmount: amount from a self-cert / application / questionnaire, or null
  - ytdAmount: year-to-date amount ONLY if the document literally says "year to date", or null
  - grossPay: gross pay for a paystub target (P ids only), numeric string, or null

AMOUNT SOURCE BY INCOME TYPE:
- Social Security / SSI / SSDI: monthly benefit in the "How Much You Will Get"
  table → rateOfPay (monthly) + frequencyOfPay="monthly". Do NOT set ytdAmount.
- Pension: monthly or annual pension payment → rateOfPay + frequencyOfPay.
- Child Support / Alimony / Cash Contributions: ordered or received amount →
  selfDeclaredAmount (or rateOfPay + frequencyOfPay if a per-period figure is shown).
- Wages (paystub / VOI / Equifax): grossPay (paystub) or rateOfPay + frequencyOfPay (VOI).

ANTI-HALLUCINATION GUARD (CRITICAL):
- Every amount must be literal text in the document. If you cannot find an amount
  for a target, return null for all its amount fields — do NOT invent a figure.
- US dollar amounts: comma = thousands separator, period = decimal.
  "$1,250" → 1250.00 (NOT 1.25). Always strip commas before parsing.
- An amount under $20 for a monthly benefit or wage is almost always a dropped
  digit — re-read the source.

Return ONLY valid JSON: {"amounts": [{"id": "V0", ...}, ...]}"""


def _retry_income_amounts(
    relevant_texts: list[str],
    amountless_vi: list[dict],
    amountless_ps: list[dict],
    certification_type: str | None,
    settings: Settings,
) -> int:
    """Re-ask the LLM for dollar amounts on income records missing one.

    Mutates the passed-in record dicts in place, filling only amount fields
    that are currently null. Returns the count of records that gained an amount.
    """
    # id → (kind, record). The dicts here are the same objects held inside the
    # result's verificationIncome/payStub lists, so filling them updates result.
    by_id: dict[str, tuple[str, dict]] = {}
    target_lines: list[str] = []
    for i, vi in enumerate(amountless_vi):
        rid = f"V{i}"
        by_id[rid] = ("vi", vi)
        target_lines.append(
            f"  - id={rid} | source: {vi.get('sourceName') or '?'} | "
            f"member: {vi.get('memberName') or '?'} | type: {vi.get('incomeType') or '?'}"
        )
    for i, ps in enumerate(amountless_ps):
        rid = f"P{i}"
        by_id[rid] = ("ps", ps)
        target_lines.append(
            f"  - id={rid} | employer: {ps.get('sourceName') or '?'} | "
            f"employee: {ps.get('memberName') or '?'}"
        )

    user_prompt = (
        "Find the dollar amount for each of these income sources:\n"
        + "\n".join(target_lines)
        + "\n\nDOCUMENT TEXT:\n\n"
        + "\n\n---\n\n".join(relevant_texts)
    )
    user_prompt += _get_cert_context(certification_type)

    try:
        result = call_llm_json(_INCOME_AMOUNT_RETRY_PROMPT, user_prompt, settings)
    except Exception:
        logger.exception("Income amount retry call failed — keeping original records")
        return 0

    amounts = result.get("amounts") if isinstance(result, dict) else None
    if not isinstance(amounts, list):
        return 0

    recovered = 0
    for item in amounts:
        if not isinstance(item, dict):
            continue
        target = by_id.get(item.get("id"))
        if not target:
            continue
        kind, rec = target
        gained = False
        if kind == "vi":
            income_type = (rec.get("incomeType") or "").lower()
            for field in ("rateOfPay", "selfDeclaredAmount", "ytdAmount", "frequencyOfPay"):
                val = item.get(field)
                if val in (None, "", "null") or rec.get(field):
                    continue
                # Fixed benefits never carry a YTD figure (validation rule).
                if field == "ytdAmount" and income_type in _FIXED_INCOME_TYPES:
                    continue
                if field == "frequencyOfPay":
                    rec[field] = str(val).lower()
                else:
                    rec[field] = validation.normalize_money(str(val))
                if field in _VI_AMOUNT_FIELDS and rec.get(field):
                    gained = True
        else:  # paystub
            val = item.get("grossPay")
            if val not in (None, "", "null") and not rec.get("grossPay"):
                rec["grossPay"] = validation.normalize_money(str(val))
                gained = bool(rec.get("grossPay"))
        if gained:
            recovered += 1

    return recovered


# Classified income documents that should each yield an income record of a
# specific type. If the document is present but no record of that type was
# extracted, the source was dropped — re-extract that document specifically.
# Grounded in a real classified document, so recovery re-reads what's actually
# there rather than inventing income to close a dollar gap.
#   doc_type -> (label, acceptable normalized incomeType values, sourceName keywords)

def _asset_record_key(rec: dict) -> tuple:
    """Stable identity key for asset deduplication.

    Combines (sourceName, accountType, accountNumber). Two records that
    share all three are the same asset extracted twice.
    """
    src = (rec.get("sourceName") or "").lower().strip()
    acct_type = (rec.get("accountType") or "").lower().strip()
    acct_num = (rec.get("accountNumber") or "").lower().strip()
    return (src, acct_type, acct_num)


def _asset_has_figures(rec: dict) -> bool:
    voa = rec.get("verificationOfAsset") or {}
    return any(_amt_or_none(v) is not None for v in (
        rec.get("currentBalance"), rec.get("averageSixMonthBalance"),
        voa.get("currentBalance") if isinstance(voa, dict) else None,
        voa.get("averageSixMonthBalance") if isinstance(voa, dict) else None,
    )) or bool(rec.get("bankStatment")) or bool((voa.get("monthlyBalances") if isinstance(voa, dict) else None))


def _merge_empty_verifications(records: list[dict]) -> list[dict]:
    """A verification record that verifies nothing is the request form.

    A VOA sent to the bank is filed beside the bank's reply; read on its own
    it names the owner, the bank and an account and carries no figure. It is
    the same account as the reply, not a second one: its pages join the
    owner's record at that institution of that kind. With no such record it
    is kept, since a request with no reply is itself worth a finding.
    """
    out: list[dict] = []
    for rec in records:
        if _asset_has_figures(rec) or rec.get("verificationStatus") == "declared_only":
            out.append(rec)
            continue
        sibling = next(
            (o for o in out if _asset_has_figures(o)
             and _asset_kind(o.get("accountType")) == _asset_kind(rec.get("accountType"))
             and (not rec.get("assetOwner") or not o.get("assetOwner") or _same_member(o.get("assetOwner"), rec.get("assetOwner")))
             and bool(_source_words(o.get("sourceName")) & _source_words(rec.get("sourceName")))),
            None,
        )
        if sibling is None:
            out.append(rec)
            continue
        sibling["sourcePages"] = sorted({*(sibling.get("sourcePages") or []), *(rec.get("sourcePages") or [])})
        logger.info("Assets: %s %s at %s (pages %s) verifies nothing — the request form for the account verified on pages %s; joined",
                    rec.get("assetOwner"), rec.get("accountType"), rec.get("sourceName"), rec.get("sourcePages"), sibling.get("sourcePages"))
    return out


def _dedupe_asset_records(records: list[dict]) -> list[dict]:
    """Drop duplicate asset records, preferring the more complete one.

    Two records are duplicates if (sourceName, accountType, accountNumber)
    match. When merging, the record with more populated fields wins; if
    tied, the first one is kept.
    """
    seen: dict[tuple, dict] = {}
    for rec in records:
        key = _asset_record_key(rec)
        # Records with no identifying signature (all-null key) are kept
        # as-is — can't safely merge them.
        if key == ("", "", ""):
            # Use object id as unique key
            seen[("__nokey__", id(rec), 0)] = rec
            continue

        existing = seen.get(key)
        if existing is None:
            seen[key] = rec
            continue

        # Prefer the record with more non-null fields
        existing_score = sum(1 for v in existing.values() if v not in (None, "", []))
        new_score = sum(1 for v in rec.values() if v not in (None, "", []))
        if new_score > existing_score:
            seen[key] = rec

    # One asset read from several documents: the same owner, the same kind
    # and the same balance to the cent are one record whatever each
    # document called the source (a policy statement names the insurer,
    # the verification form names its requester). The richer record stays.
    out: list[dict] = []
    for rec in seen.values():
        balance = _amt_or_none(rec.get("currentBalance"))
        twin = next(
            (o for o in out
             if balance is not None and _amt_or_none(o.get("currentBalance")) == balance
             and _asset_kind(o.get("accountType")) == _asset_kind(rec.get("accountType"))
             and (not o.get("assetOwner") or not rec.get("assetOwner") or _same_member(o.get("assetOwner"), rec.get("assetOwner")))),
            None,
        )
        if twin is None:
            out.append(rec)
            continue
        richer, other = (rec, twin) if sum(1 for v in rec.values() if v not in (None, "", [])) > \
            sum(1 for v in twin.values() if v not in (None, "", [])) else (twin, rec)
        for k, v in other.items():
            if richer.get(k) in (None, "", []) and v not in (None, "", []):
                richer[k] = v
        logger.info("Asset dedup: %s %s at %s read twice (same owner, kind and balance) — one record",
                    rec.get("assetOwner"), rec.get("accountType"), rec.get("sourceName"))
        out[out.index(twin)] = richer
    return out


# ---------------------------------------------------------------------------
# Per-document extraction with provenance, and reconciliation of what the
# household declares against what the packet verifies
# ---------------------------------------------------------------------------
#
# Income and asset extraction used to be one call per category over every
# document of that category concatenated, with the certification form and
# the questionnaire inside the same context. The model then fused records
# across documents: a questionnaire SSN on a benefit-letter record, a
# questionnaire figure as a source's self-declared amount, and — worst — a
# figure derived from the certification total presented as read from an
# unreadable letter. The retries compounded it: a record-count gate re-read
# self-certification pages alone and added their restatements as new assets,
# and a coverage gate keyed on the classifier's label demanded an "SSI"
# record from a retirement letter and got a $0.00 one.
#
# Now each SOURCE document is extracted in its own call, its records are
# stamped with the pages they came from, and every amount must appear on
# those pages or it is dropped. The household's own statements — the
# certification's income and asset tables, the questionnaire, the
# self-certifications — are read by separate calls into a DECLARED bucket
# and reconciled in code: a declaration that matches a verified record
# annotates it; one that matches nothing becomes a declared-only record and
# a finding; a verified record the certification never declares is flagged
# the other way. Declaration documents never owe a record, and a document
# whose only figures are $0.00 never owes one either.

# Documents that are the household's own account rather than third-party
# evidence. They are read for declarations and never for source records.
_INCOME_DECLARATION_TYPES = frozenset({
    "Application / Housing Questionnaire",
    "Zero Income Certification",
    "Unemployment Affidavit",
    "Child Support / Alimony Affidavit",
    "EIV Income Report Confirmation",
})
_ASSET_DECLARATION_TYPES = frozenset({
    "Application / Housing Questionnaire",
    "Asset Self-Certification",
    "Debit Card Asset Self-Certification",
    "No Asset Certification",
    "Disposal of Assets Certification",
})


assert_known(_INCOME_DECLARATION_TYPES, "extractor._INCOME_DECLARATION_TYPES")
assert_known(_ASSET_DECLARATION_TYPES, "extractor._ASSET_DECLARATION_TYPES")


def _is_income_declaration(group: DocumentGroup) -> bool:
    return (is_current_certification_form(group.document_type)
            or group.document_type in _INCOME_DECLARATION_TYPES)


def _is_asset_declaration(group: DocumentGroup) -> bool:
    return (is_current_certification_form(group.document_type)
            or group.document_type in _ASSET_DECLARATION_TYPES)


_PROVENANCE_BLOCK = """

PROVENANCE (REQUIRED):
This request contains ONE document. Its pages are marked "--- Page N ---".
For every record you return, also fill:
  - "sourcePages": the page numbers you read the record from, e.g. [18, 19]
  - "evidence": an object mapping each amount field you filled to the verbatim
    text (at most 40 characters, exactly as printed on that page) that carries
    the figure, e.g. {"rateOfPay": "benefit before any deductions is $1,489.50"}
An amount you cannot quote from this document must be null. Never derive an
amount from another amount, and never carry a figure over from any document
that is not in this request."""

_GROUNDING_BLOCK = """

GROUNDING (CRITICAL):
- Every number must be literal text on this document. Return null rather
  than guess; a null is recoverable, an invented figure is not.
- US dollar amounts: comma = thousands separator, period = decimal.
  "$1,250" is 1250.00, not 1.25. Strip commas before writing the number.
- socialSecurityNumber: only when printed on THIS document, else null."""

_HOUSEHOLD_BLOCK = "\n\nHOUSEHOLD MEMBERS (from the certification form): {names}\nUse these spellings for memberName when the document names one of them."


def _single_document_prompt(group: DocumentGroup, intro: str, certification_type: str | None,
                            household_names: list[str] | None) -> str:
    text = _build_texts([group])
    prompt = intro + "\n\n" + (text[0] if text else group.combined_text)
    if household_names:
        prompt += _HOUSEHOLD_BLOCK.format(names="; ".join(household_names))
    prompt += _get_cert_context(certification_type)
    return prompt


# --- provenance check --------------------------------------------------------

_NUM_TOKEN_RE = re.compile(r"\d[\d,]*(?:\.\d+)?")
_INCOME_AMOUNT_FIELDS = ("rateOfPay", "selfDeclaredAmount", "ytdAmount", "overtimeRate")
_PAYSTUB_AMOUNT_FIELDS = ("grossPay", "ytdGross")
_ASSET_AMOUNT_FIELDS = ("currentBalance", "averageSixMonthBalance", "selfDeclaredAmount", "incomeAmount")


def _page_number_keys(text: str) -> tuple[set[str], str]:
    """Numeric tokens of a page in comparable forms, plus its digit stream.

    The token set is the strict check ("1489.50" must be a number on the
    page). The digit stream is the lenient one for OCR that splits a figure
    with stray spaces ("1, 489.50"): the value's digits must occur in order.
    """
    plain = strip_html(text or "")
    keys: set[str] = set()
    for tok in _NUM_TOKEN_RE.findall(plain):
        raw = tok.replace(",", "")
        keys.add(raw)
        try:
            keys.add(f"{float(raw):.2f}")
        except ValueError:
            pass
    return keys, re.sub(r"\D", "", plain)


def _value_forms(value: str) -> tuple[set[str], str]:
    raw = str(value).replace("$", "").replace(",", "").strip()
    forms = {raw}
    try:
        f = float(raw)
        forms.add(f"{f:.2f}")
        if f == int(f):
            forms.add(str(int(f)))
    except ValueError:
        pass
    return forms, re.sub(r"\D", "", raw)


# A whole-form total ("Total Value of Non-Necessary Personal Property",
# "Total of Net Assets", "Total Value all Assets", "Total Annual Household
# Income"), not a per-type subtotal ("Total Checking (all)"), which for a
# one-account household is the account.
_GRAND_TOTAL_RE = re.compile(
    r"\btotal\s+(?:[\w'\"/-]+\s+){0,3}?(?:value|assets|income)\b",
    re.IGNORECASE,
)
_AMOUNT_TOKEN_RE = re.compile(r"\$?\s*(\d[\d,]*(?:\.\d+)?)")


def _labelled_total(value, page_texts: dict[int, str], pages: list[int]) -> bool:
    """Whether every printing of this amount on the page is the first figure
    after a whole-form total label.

    A sworn statement's "Total Value of Non-Necessary Personal Property:
    $25.00" restated the one checking account declared two pages earlier
    and became a second asset. The amount must be printed nowhere else on
    the page: a certification's single income line is printed in its row
    and again on the "Total Annual Household Income" line, and the row is
    the declaration. A label owns only the first amount after it, within a
    short reach, so a label above a table does not claim the table's rows.
    """
    forms, digits = _value_forms(value)
    if not digits:
        return False
    for pn in pages:
        plain = re.sub(r"\s+", " ", strip_html(page_texts.get(pn, "")))
        printings = [
            m for m in _AMOUNT_TOKEN_RE.finditer(plain)
            if _value_forms(m.group(1))[0] & forms
        ]
        if not printings:
            continue
        owned = set()
        for label in _GRAND_TOTAL_RE.finditer(plain):
            after = plain[label.end():label.end() + 120]
            first = _AMOUNT_TOKEN_RE.search(after)
            # A nearer "total" between the label and the amount (a column
            # header "Total Value" above rows headed "Total Checking") is
            # the one that owns the amount, and it is not a whole-form total.
            if first and not re.search(r"\btotal\b", after[:first.start()], re.IGNORECASE):
                owned.add(label.end() + first.start())
        if all(m.start() in owned for m in printings):
            return True
    return False


def _whole_digits(value) -> str | None:
    """The digits of a whole-dollar amount ("30000" for 30000.00), or None
    when the amount carries cents or is too short to be distinctive."""
    try:
        f = float(str(value).replace("$", "").replace(",", "").strip())
    except ValueError:
        return None
    if f != int(f) or f < 1000:
        return None
    return str(int(f))


def _whole_amount_printed(digits: str, plain: str) -> bool:
    """Whether the page prints these digits as one figure with a space,
    period or comma between any two of them — "30 000", "7.200", "7,200" —
    as OCR renders a thousands separator. Not "12.00" for 1200: a figure
    whose only separator precedes exactly two final digits is dollars and
    cents, not thousands."""
    rx = r"(?<![\d.,])" + r"[\s.,]?".join(digits) + r"(?![\d])(?![.,]\d)"
    for m in re.finditer(rx, plain):
        if not re.fullmatch(r"\d+[.,]\d{2}", m.group(0)):
            return True
    return False


def _amount_on_pages(value, page_texts: dict[int, str], pages: list[int]) -> bool:
    forms, digits = _value_forms(value)
    if not digits:
        return False
    whole = _whole_digits(value)
    for pn in pages:
        text = page_texts.get(pn, "")
        keys, stream = _page_number_keys(text)
        if forms & keys:
            return True
        if len(digits) >= 3 and digits in stream:
            return True
        # A whole amount the OCR printed with a space or period for the
        # thousands separator: a questionnaire's "$ 30 000", an employer
        # form's "7.200". Neither is a number token, and the digit stream
        # carries the cents the page does not print.
        if whole and _whole_amount_printed(whole, strip_html(text)):
            return True
    return False


def _enforce_provenance(records: list[dict], amount_fields: tuple[str, ...],
                        group: DocumentGroup, label: str) -> int:
    """Stamp records with the group's pages and drop amounts the pages do not carry.

    sourcePages is set from the group, never taken from the model: the
    document was the only thing in the request, so the pages are known.
    An amount absent from every page of the group is set to null and the
    field is recorded in evidence as "not on page", so the record survives
    with an honest gap instead of a figure that came from nowhere.
    Returns the count of amounts dropped.
    """
    page_texts = _group_page_texts(group)
    dropped = 0
    for rec in records:
        rec["sourcePages"] = list(group.pages)
        evidence = rec.get("evidence")
        if not isinstance(evidence, dict):
            evidence = {}
        clean_evidence: dict[str, str] = {}
        for k, v in evidence.items():
            if isinstance(v, str) and v.strip():
                clean_evidence[str(k)] = v.strip()[:80]
            elif isinstance(v, dict) and isinstance(v.get("quote"), str):
                clean_evidence[str(k)] = v["quote"].strip()[:80]
        for field in amount_fields:
            value = rec.get(field)
            if value in (None, "", "null"):
                continue
            if not _amount_on_pages(value, page_texts, group.pages):
                logger.warning(
                    "%s: %s=%s is not on pages %s of '%s' — dropped (no provenance)",
                    label, field, value, group.pages, group.document_type,
                )
                rec[field] = None
                clean_evidence[field] = "not on page"
                dropped += 1
        rec["evidence"] = clean_evidence
    return dropped


# A year-to-date figure is at least the period's gross and at most a
# year's worth of periods of it; pay stubs that print figures without a
# decimal point ("YTD Gross Wages 759768") come through a hundred times
# too large when the reader does not restore the point.
_YTD_MAX_PERIODS = 60


def _name_key(text) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(text or "").lower())


def _unify_paystub_sources(stubs: list[dict]) -> int:
    """One member's stubs from one employer carry one employer name.

    A staffing agency's stub prints the agency in the header and the
    customer it placed the person with lower down; a scan reads the header
    on one stub and not the next; OCR spells the agency two ways. Read one
    page at a time, the same job came out as three employers with one stub
    each, and with fewer than three stubs apiece nothing was annualised.
    Stubs of one person (given names agree, one full name contains the
    other) that share a printed employee ID, whose employer names are
    near-identical, or whose year-to-date figures run on from one stub to
    the next are one source: they take the name most of them carry (a null
    header yields to any read name), and each renamed stub records what its
    page printed. Returns stubs renamed.
    """
    from difflib import SequenceMatcher
    from app.services.income_calculator import _given_names_conflict

    def _same_person(a: dict, b: dict) -> bool:
        # One stub prints the whole surname, the next half of it; the given
        # name must agree and one full name must contain the other.
        na, nb = (a.get("memberName") or "").lower().strip(), (b.get("memberName") or "").lower().strip()
        if not na or not nb:
            return True
        if _given_names_conflict(na, nb):
            return False
        ka, kb = _name_key(na), _name_key(nb)
        # One stub prints the whole surname and the next half of it, or the
        # scan misreads a letter ("Trinidad" / "Irinidad"): a prefix or a
        # near-identical key is the same person.
        return ka.startswith(kb) or kb.startswith(ka) or SequenceMatcher(None, ka, kb).ratio() >= 0.85

    def _f(v):
        try:
            return float(str(v).replace(",", "")) if v not in (None, "", "null") else None
        except ValueError:
            return None

    def _ytd_continuous(a: dict, b: dict) -> bool:
        # Year-to-date on the later stub equals year-to-date on the earlier
        # one plus the later gross: the two are consecutive stubs of one job.
        first, second = sorted((a, b), key=lambda ps: str(ps.get("payDate") or ""))
        y1, y2, g2 = _f(first.get("ytdGross")), _f(second.get("ytdGross")), _f(second.get("grossPay"))
        if y1 is None or y2 is None or g2 is None or not first.get("payDate") or not second.get("payDate"):
            return False
        return abs((y2 - y1) - g2) <= 0.02

    # Cluster across the whole list: the member name itself varies between
    # stubs, so grouping on it kept two stubs of one job apart.
    clusters_of = [stubs] if len(stubs) >= 2 else []
    changed = 0
    for group in clusters_of:
        parent = list(range(len(group)))

        def _find(i):
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i

        def _same_source(a: dict, b: dict) -> str | None:
            if not _same_person(a, b):
                return None
            ida, idb = _name_key(a.get("employeeId")), _name_key(b.get("employeeId"))
            if ida and idb and ida == idb:
                return "same employee ID"
            na, nb = _name_key(a.get("sourceName")), _name_key(b.get("sourceName"))
            if na and nb and (na == nb or SequenceMatcher(None, na, nb).ratio() >= 0.8):
                return "near-identical employer name"
            if _ytd_continuous(a, b):
                return "continuous year-to-date"
            return None

        reasons: dict[tuple[int, int], str] = {}
        for i in range(len(group)):
            for j in range(i + 1, len(group)):
                why = _same_source(group[i], group[j])
                if why:
                    parent[_find(i)] = _find(j)
                    reasons[(i, j)] = why

        clusters: dict[int, list[int]] = {}
        for i in range(len(group)):
            clusters.setdefault(_find(i), []).append(i)
        for members in clusters.values():
            if len(members) < 2:
                continue
            names = [group[i].get("sourceName") for i in members if (group[i].get("sourceName") or "").strip()]
            if not names:
                continue
            counts: dict[str, int] = {}
            first_seen: dict[str, str] = {}
            for n in names:
                k = _name_key(n)
                counts[k] = counts.get(k, 0) + 1
                first_seen.setdefault(k, n)
            canonical = first_seen[max(counts, key=lambda k: (counts[k], len(k)))]
            for i in members:
                ps = group[i]
                printed = ps.get("sourceName")
                if _name_key(printed) == _name_key(canonical):
                    continue
                why = next((r for (a, b), r in reasons.items() if i in (a, b)), "same source")
                evidence = ps.get("evidence") if isinstance(ps.get("evidence"), dict) else {}
                ps["evidence"] = evidence
                evidence["sourceName"] = (
                    f"page names {printed!r}; one employer with the other stub(s) ({why}) — read as {canonical!r}"
                    if printed else f"employer not legible on this page; {why} with the other stub(s) — read as {canonical!r}"
                )
                ps["sourceName"] = canonical
                changed += 1
                logger.info("Income: pay stub employer %r for %s unified to %r (%s)",
                            printed, ps.get("memberName") or "?", canonical, why)
    return changed


def _repair_paystub_ytd(stubs: list[dict]) -> int:
    """Put a source's pay-stub YTD figures back in sequence.

    Within one member's stubs from one employer, YTD must climb with the
    pay date by about the grosses in between, and no YTD can be less than
    its own gross or more than sixty periods of it. A figure that breaks
    this but fits once divided by a hundred is a lost decimal point and is
    repaired, with the printed value kept in evidence; one that fits
    neither way is dropped rather than shipped. Returns the count changed.
    """
    def _f(v):
        try:
            return float(str(v).replace(",", "")) if v not in (None, "", "null") else None
        except ValueError:
            return None

    groups: dict[tuple[str, str], list[dict]] = {}
    for ps in stubs:
        key = ((ps.get("memberName") or "").lower().strip(), (ps.get("sourceName") or "").lower().strip())
        groups.setdefault(key, []).append(ps)

    changed = 0
    for key, group in groups.items():
        dated = sorted(
            (ps for ps in group if _f(ps.get("ytdGross")) is not None),
            key=lambda ps: (str(ps.get("payDate") or ""), ),
        )
        for ps in dated:
            ytd, gross = _f(ps.get("ytdGross")), _f(ps.get("grossPay"))
            if ytd is None:
                continue
            others = [
                (str(o.get("payDate") or ""), _f(o.get("ytdGross"))) for o in dated if o is not ps and _f(o.get("ytdGross")) is not None
            ]
            date = str(ps.get("payDate") or "")

            def _fits(value: float) -> bool:
                if gross and (value < gross * 0.999 or value > gross * _YTD_MAX_PERIODS):
                    return False
                same_year = [(d, y) for d, y in others if d[:4] == date[:4]] if date else []
                before = [y for d, y in same_year if d < date]
                after = [y for d, y in same_year if d > date]
                if before and value < max(before) * 0.999:
                    return False
                if after and value > min(after) * 1.001:
                    return False
                return True

            if _fits(ytd):
                continue
            evidence = ps.get("evidence") if isinstance(ps.get("evidence"), dict) else {}
            ps["evidence"] = evidence
            printed = ps.get("ytdGross")
            if _fits(ytd / 100):
                ps["ytdGross"] = f"{ytd / 100:.2f}"
                evidence["ytdGross"] = f"printed without a decimal point ({printed}); read as {ps['ytdGross']}"
                logger.info("Income: pay stub YTD %s for %s / %s is a lost decimal — read as %s",
                            printed, key[0] or "?", key[1] or "?", ps["ytdGross"])
            else:
                ps["ytdGross"] = None
                evidence["ytdGross"] = f"printed {printed}, out of sequence with the other stubs — dropped"
                logger.warning("Income: pay stub YTD %s for %s / %s is out of sequence and fits no repair — dropped",
                               printed, key[0] or "?", key[1] or "?")
            changed += 1
    return changed


def _month_on_text(iso: str, text: str) -> bool:
    """Whether a month is printed on the text the ways a payment record
    labels one: 08/26, 08/2026, Aug 2026, August 2026."""
    m = re.fullmatch(r"(\d{4})-(\d{2})-\d{2}", iso.strip())
    if not m:
        return False
    y, mo = m.group(1), int(m.group(2))
    name = _MONTH_NAMES[mo - 1]
    low = text.lower()
    patterns = (
        rf"(?<![\d/.-]){mo:02d}\s*/\s*(?:{y}|{y[2:]})(?![\d/])",
        rf"(?<![\d/.-]){mo}\s*/\s*(?:{y}|{y[2:]})(?![\d/])",
        rf"(?:{name}|{name[:3]}\.?)\s*,?\s*{y}\b",
    )
    return any(re.search(rx, low) for rx in patterns)


def _prune_payment_history(records: list[dict], group: DocumentGroup, label: str) -> int:
    """Keep a payment history to what the document prints.

    A ledger row is an amount like any other: one the pages do not carry
    came from nowhere and must not be annualised, so the row is dropped.
    A row's date is held to the same standard: a worksheet that numbers
    its payments prints no dates, and dates the model supplied for it ran
    from January 2026 to March 2030 and were then windowed as "the twelve
    most recent". A date the pages do not print, or one after today, is
    cleared and the row kept undated. Returns rows dropped.
    """
    from datetime import date as _date
    page_texts = _group_page_texts(group)
    joined = "\n".join(page_texts.get(pn) or "" for pn in group.pages)
    today = _date.today().isoformat()
    dropped = 0
    for rec in records:
        rows = rec.get("paymentHistory")
        if not isinstance(rows, list) or not rows:
            continue
        kept = []
        undated = 0
        for row in rows:
            amount = row.get("amount") if isinstance(row, dict) else None
            if amount in (None, "", "null"):
                continue
            if not _amount_on_pages(amount, page_texts, group.pages):
                dropped += 1
                continue
            raw_date = row.get("date")
            if raw_date not in (None, "", "null"):
                iso = str(raw_date).strip()
                printed = _date_on_text(iso, joined) or (
                    iso.endswith("-01") and _month_on_text(iso, joined)
                )
                if not printed or iso > today:
                    row = dict(row)
                    row["date"] = None
                    undated += 1
            kept.append(row)
        notes = []
        if dropped:
            logger.warning(
                "%s: %d payment-history row(s) not on pages %s of '%s' — dropped (no provenance)",
                label, dropped, group.pages, group.document_type,
            )
            notes.append(f"{dropped} row(s) not on page")
        if undated:
            logger.warning(
                "%s: %d payment-history date(s) not printed on pages %s of '%s' — rows kept undated",
                label, undated, group.pages, group.document_type,
            )
            notes.append(f"{undated} row date(s) not printed on the page — rows kept undated")
        if notes:
            evidence = rec.get("evidence")
            if isinstance(evidence, dict):
                evidence["paymentHistory"] = "; ".join(notes)
        rec["paymentHistory"] = kept
    return dropped


_REDACTION_RE = re.compile(
    r"\[(?:blank\s*-\s*)?blacked[\s-]*out\]|\[redacted\]|\bredacted\b|█{2,}|\[blank\s*-\s*(?:hidden|masked)\]",
    re.IGNORECASE,
)


def _note_redactions(records: list[dict], amount_fields: tuple[str, ...], group: DocumentGroup) -> None:
    """Mark amounts missing from a page that carries redacted cells.

    A bank's verification with the balance blacked out is not a value the
    extractor missed; the scorer reads this note and scores the field as
    not available rather than not extracted. Only the fields the document
    itself would carry are noted — a declaration's fields (selfDeclaredAmount)
    are never on a bank's page.
    """
    if not _REDACTION_RE.search(group.combined_text or ""):
        return
    for rec in records:
        evidence = rec.get("evidence")
        if not isinstance(evidence, dict):
            evidence = rec["evidence"] = {}
        for field in amount_fields:
            if rec.get(field) in (None, "", "null") and not evidence.get(field):
                evidence[field] = "redacted on page"


_PAGE_MARK_RE = re.compile(r"--- Page (\d+) ---\n?")


_VISION_MARK = "[Vision read of this page]"
_CONFIRMING_MARK = "[Vision read of this page — confirming read]"


def _confirming_page_texts(page_texts: dict[int, str]) -> dict[int, str]:
    """Per page, the text an amount must be printed in to count as read.

    A page that needed a second read carries the OCR text and the vision
    read of its image. A figure the OCR alone produced on such a page is
    the read the page was queued for doubting: a questionnaire whose
    answer marks all came back unread was transcribed with a $14,400 card
    balance at 7.2% that the form does not carry. On those pages the
    vision read is the confirming text; elsewhere the page text is.
    """
    out: dict[int, str] = {}
    for pn, text in page_texts.items():
        i = (text or "").find(_VISION_MARK)
        out[pn] = text[i + len(_VISION_MARK):] if i >= 0 else text
    return out


def _amount_confirmed(value, page_texts: dict[int, str], pages: list[int]) -> bool:
    """Whether an amount is printed on the pages by every read they carry.

    A page read once must print it. A page read twice (OCR text and the
    vision read appended after _VISION_MARK) must print it in both: a
    figure one read produced and the other did not is the read the page
    was queued for doubting.
    """
    for pn in pages:
        text = page_texts.get(pn) or ""
        i = text.find(_CONFIRMING_MARK)
        if i < 0:
            # One read, or a second read that completes a short first one:
            # the page's text as a whole is the page.
            if _amount_on_pages(value, {pn: text}, [pn]):
                return True
            continue
        parts = [text[:i], text[i + len(_CONFIRMING_MARK):]]
        if all(_amount_on_pages(value, {pn: part}, [pn]) for part in parts):
            return True
    return False


def _group_page_texts(group: DocumentGroup) -> dict[int, str]:
    """Split a group's combined text back into per-page text."""
    parts = _PAGE_MARK_RE.split(group.combined_text or "")
    texts: dict[int, str] = {}
    # parts = [prefix, num, text, num, text, ...]
    for i in range(1, len(parts) - 1, 2):
        try:
            texts[int(parts[i])] = parts[i + 1]
        except ValueError:
            continue
    if not texts and group.pages:
        texts[group.pages[0]] = group.combined_text or ""
    return texts


# --- what a document owes ---------------------------------------------------

_DOLLAR_RE = re.compile(r"\$\s*(\d{1,3}(?:,\d{3})*(?:\.\d{2})?|\d+(?:\.\d{2})?)(?!\s*%)")
_CENTS_RE = re.compile(r"(?<![\d.])(\d{1,3}(?:,\d{3})+\.\d{2}|\d{2,}\.\d{2})(?!\s*%)")


def _document_amounts(group: DocumentGroup) -> set[float]:
    """Dollar figures of at least $1 printed on the document.

    A document with none owes no record; a document stating only $0.00 for
    a program owes none either (the letter that says the SSI payment is
    $0.00 is not evidence of SSI income).
    """
    plain = strip_html(group.combined_text or "")
    found: set[float] = set()
    for rx in (_DOLLAR_RE, _CENTS_RE):
        for m in rx.finditer(plain):
            try:
                v = float(m.group(1).replace(",", ""))
            except ValueError:
                continue
            if v >= 1.0:
                found.add(round(v, 2))
    return found


def _run_per_group(groups: list[DocumentGroup], fn, settings: Settings, label: str) -> list:
    """Run fn(group) for every group, a few at a time.

    A document whose read fails fails the category, and with it the case,
    as ExtractionUnavailableError (retryable). This used to log and skip
    the document, which delivered the audit without it: on 05318 a
    bank-statement read that came back as invalid JSON dropped both
    checking accounts and the declared lines became "Other" claims.
    """
    if not groups:
        return []
    from concurrent.futures import ThreadPoolExecutor
    from app.core.exceptions import ExtractionUnavailableError
    results: list = []
    workers = max(1, min(4, len(groups), getattr(settings, "ocr_concurrency", 4) or 4))

    def _safe(g):
        try:
            return fn(g)
        except ExtractionUnavailableError as exc:
            logger.error("%s: extraction failed for '%s' pages %s — %s",
                         label, g.document_type, g.pages, exc)
            raise ExtractionUnavailableError(
                f"{label}: '{g.document_type}' pages {g.pages} could not be read — {exc}"
            ) from exc
        except Exception as exc:
            logger.exception("%s: extraction failed for '%s' pages %s",
                             label, g.document_type, g.pages)
            raise ExtractionUnavailableError(
                f"{label}: '{g.document_type}' pages {g.pages} failed — {type(exc).__name__}: {exc}"
            ) from exc

    with ThreadPoolExecutor(max_workers=workers) as pool:
        for out in pool.map(_safe, groups):
            if out is not None:
                results.append(out)
    return results


# --- declared income ----------------------------------------------------------

DECLARED_INCOME_PROMPT = """\
You are reading the household's OWN statements of its income in a HUD /
Affordable Housing certification packet: the certification form's income
table (LIHTC TIC Part III, HUD 50059 income section fields 79-86, RD 3560-8
income lines), the application or recertification questionnaire, and the
manager's EIV Income Report Confirmation coversheet (read ONLY its "Tenant
reported income: Source / Amount / Frequency" line; the "reported by EIV"
figure restates HUD's report and is not a declaration). These are
DECLARATIONS by the household or the manager, not third-party
verifications.

Return every income line declared, one entry per row or disclosure:
{"declared": [{"memberName": ..., "memberNumber": ..., "sourceName": ...,
  "incomeType": ..., "amount": ..., "amountPeriod": ..., "page": N,
  "quote": "..."}]}

Rules:
- memberName: the household member the row belongs to. Certification tables
  key rows by member number; resolve it against the household composition
  on the same form and give the name as printed there.
- sourceName: the employer / agency / payer as the row prints it ("SSA",
  "Soc. Sec.", "Durango Lodge"), or null when the row shows only a type.
- incomeType: one of Non-Federal Wage, Federal Wage, Social Security,
  Supplemental Security Income, Social Security Disability, Pension, Veterans Benefits,
  Temporary Assistance, Child Support, Self-Employment, Zero Income,
  Other Income.
- amount: exactly as printed, numeric string, no $ or commas.
- amountPeriod: the period the AMOUNT ITSELF covers — "annual" for an
  Annual Income column or a yearly salary, "monthly" for "$X per month",
  "weekly", "bi-weekly", "per_period". A pay-frequency checkbox or "Hours per
  Week" beside a "Salary / Rate of Pay" field says how often the person is
  paid, NOT what period the printed amount covers; when the amount's own
  period is not printed, use "unknown".
- page: the "--- Page N ---" the row is on. quote: at most 40 characters of
  verbatim text from that row containing the amount.
- NEVER return total rows, subtotals, income limits, or historical figures
  ("at move-in", "prior", "previous certification").
- A line with several amounts is several entries: amounts separated by "/",
  commas or columns ("Source/Amount: 500 / 279.92") pair in order with the
  types or sources on the same line, one entry each. Never keep only the first.
- A declaration of no income ("no income", "$0", zero-income certification)
  is one entry with incomeType "Zero Income" and amount "0.00" — only when the
  HOUSEHOLD states it. An agency's report finding nothing ("Employment Income
  Reported: 0", "EIV received no data", "NO SSI" on a confirmation sheet) is
  not a declaration of zero income; return no entry for it.
- Do not invent a row the form does not print. Return {"declared": []} when
  the pages declare nothing.

Return ONLY valid JSON."""


def _extract_declared_income(groups: list[DocumentGroup], settings: Settings,
                             certification_type: str | None,
                             household_names: list[str] | None) -> list[dict]:
    if not groups:
        return []
    texts = _build_texts(groups)
    if not texts:
        return []
    prompt = "Read the household's declared income from these documents:\n\n" + "\n\n---\n\n".join(texts)
    if household_names:
        prompt += _HOUSEHOLD_BLOCK.format(names="; ".join(household_names))
    prompt += _get_cert_context(certification_type)
    try:
        result = call_llm_json(DECLARED_INCOME_PROMPT, prompt, settings)
    except Exception:
        logger.exception("Declared income: call failed — treating as no declarations")
        return []
    rows = result.get("declared") if isinstance(result, dict) else None
    if not isinstance(rows, list):
        return []
    page_texts: dict[int, str] = {}
    doc_of_page: dict[int, str] = {}
    for g in groups:
        page_texts.update(_group_page_texts(g))
        for pn in g.pages:
            doc_of_page[pn] = g.document_type
    out: list[dict] = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        amount = validation.normalize_money(str(r.get("amount"))) if r.get("amount") not in (None, "", "null") else None
        try:
            page = int(r.get("page")) if r.get("page") not in (None, "", "null") else None
        except (TypeError, ValueError):
            page = None
        pages = [page] if page in page_texts else list(page_texts)
        if amount is not None and float(amount) > 0 and not _amount_confirmed(amount, page_texts, pages):
            logger.warning("Declared income: %s on page %s is not printed there — dropped", amount, page)
            continue
        if amount is not None and float(amount) > 0 and _labelled_total(amount, page_texts, pages):
            logger.info("Declared income: %s on page %s is printed on a total line — not a source", amount, page)
            continue
        doc_type = doc_of_page.get(page) if page else (groups[0].document_type if len(groups) == 1 else None)
        if (r.get("incomeType") or "").strip().lower() == "zero income" and is_countersigned_confirmation(doc_type):
            # A confirmation sheet restates what an agency found; "found
            # nothing" there is not the household saying it has nothing.
            logger.info("Declared income: zero-income line on the %s (page %s) is the agency's report, not a declaration — dropped",
                        doc_type, page)
            continue
        out.append({
            "memberName": validation.to_title_case(r.get("memberName")) if r.get("memberName") else None,
            "memberNumber": str(r.get("memberNumber")) if r.get("memberNumber") not in (None, "") else None,
            "sourceName": r.get("sourceName") or None,
            "incomeType": r.get("incomeType") or None,
            "amount": amount,
            "amountPeriod": (r.get("amountPeriod") or "unknown").lower(),
            "page": page,
            "quote": (str(r.get("quote"))[:80] if r.get("quote") else None),
            "documentType": doc_type,
            "matched": False,
        })
    out.extend(_certification_table_lines(groups, page_texts, out))
    return out


# The certification's income table, read by column. A TIC's Part III keys
# each row by member number under typed amount columns; the member's name
# is in Part II under the same number.
_TABLE_ROW_RE = re.compile(r"<tr>(.*?)</tr>", re.IGNORECASE | re.DOTALL)
_TABLE_CELL_RE = re.compile(r"<t[dh][^>]*>(.*?)</t[dh]>", re.IGNORECASE | re.DOTALL)
_MBR_HEADER_RE = re.compile(r"\bmbr\b|member\s*(?:#|no|number)", re.IGNORECASE)
_INCOME_COLUMN_TYPES = (
    (re.compile(r"employment|wages|salar", re.IGNORECASE), "Non-Federal Wage"),
    (re.compile(r"social\s*security|pension", re.IGNORECASE), "Social Security"),
    (re.compile(r"public\s*assistance|tanf|welfare", re.IGNORECASE), "Temporary Assistance"),
    (re.compile(r"other", re.IGNORECASE), "Other Income"),
)


def _table_cells(row_html: str) -> list[str]:
    return [re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", c)).strip() for c in _TABLE_CELL_RE.findall(row_html)]


def _certification_table_lines(groups: list[DocumentGroup], page_texts: dict[int, str],
                               existing: list[dict]) -> list[dict]:
    """Income lines the certification form's own table prints, by member
    number, that the model's read of the form did not return.

    A TIC's Part III row "1 | 12,480.00 | 0.00 | 0.00 | 0.00" is the
    household's declared wage for member 1, whose name Part II prints
    under the same number. The model returned the questionnaires' lines
    and not these, so the records went out with the questionnaires'
    12,000 as self-declared and no certification amount, and the consumer
    compared its own copy of the form's figures against ours and warned.
    The table is fixed in shape; it is read in code. A row the model did
    return (same page and amount, or same member number on that page) is
    not added again.
    """
    lines: list[dict] = []
    for g in groups:
        if not is_current_certification_form(g.document_type):
            continue
        names: dict[str, str] = {}
        for pn in g.pages:
            text = page_texts.get(pn) or ""
            number_col = last_col = first_col = name_col = None
            income_cols: dict[int, str] = {}
            for row in _TABLE_ROW_RE.finditer(text):
                cells = _table_cells(row.group(0))
                if not cells:
                    continue
                low = [c.lower() for c in cells]
                if any(_MBR_HEADER_RE.search(c) for c in cells) and not any(re.fullmatch(r"\d{1,2}", c) for c in cells):
                    # A header row: the composition table names the name
                    # columns, the income table the typed amount columns.
                    number_col = next(i for i, c in enumerate(cells) if _MBR_HEADER_RE.search(c))
                    last_col = next((i for i, c in enumerate(low) if "last name" in c), None)
                    first_col = next((i for i, c in enumerate(low) if "first name" in c), None)
                    name_col = next((i for i, c in enumerate(low) if re.fullmatch(r"(?:household |member )?name", c)), None) if last_col is None else None
                    income_cols = {}
                    for i, c in enumerate(cells):
                        if i == number_col:
                            continue
                        for rx, kind in _INCOME_COLUMN_TYPES:
                            if rx.search(c):
                                income_cols[i] = kind
                                break
                    continue
                if number_col is None or number_col >= len(cells) or not re.fullmatch(r"\d{1,2}", cells[number_col]):
                    continue
                number = str(int(cells[number_col]))
                if last_col is not None and last_col < len(cells) and cells[last_col]:
                    first = cells[first_col] if first_col is not None and first_col < len(cells) else ""
                    names[number] = validation.to_title_case(f"{first} {cells[last_col]}".strip())
                    continue
                if name_col is not None and name_col < len(cells) and cells[name_col]:
                    printed = cells[name_col]
                    if "," in printed:
                        last, first = printed.split(",", 1)
                        printed = f"{first.strip()} {last.strip()}"
                    names[number] = validation.to_title_case(printed)
                    continue
                if not income_cols:
                    continue
                for col, kind in income_cols.items():
                    if col >= len(cells):
                        continue
                    amount = validation.normalize_money(cells[col]) if re.search(r"\d", cells[col]) else None
                    if amount is None or float(amount) <= 0:
                        continue
                    already = any(
                        d.get("page") == pn and (
                            (d.get("amount") and _amounts_equal(d["amount"], amount))
                            or (d.get("memberNumber") == number)
                        )
                        for d in (*existing, *lines)
                    )
                    if already:
                        continue
                    lines.append({
                        "memberName": names.get(number),
                        "memberNumber": number,
                        "sourceName": None,
                        "incomeType": kind,
                        "amount": amount,
                        "amountPeriod": "annual",
                        "page": pn,
                        "quote": f"{cells[number_col]} | {cells[col]}"[:80],
                        "documentType": g.document_type,
                        "matched": False,
                    })
                    logger.info(
                        "Declared income: the certification's table prints %s %s for member %s (%s) on page %s "
                        "— read from the form", kind, amount, number, names.get(number) or "name not resolved", pn,
                    )
    return lines


_PERIOD_TO_FREQUENCY = {
    "annual": "annually", "annually": "annually", "yearly": "annually",
    "monthly": "monthly", "weekly": "weekly", "bi-weekly": "bi-weekly",
    "biweekly": "bi-weekly", "semi-monthly": "semi-monthly",
}
_PERIOD_MULTIPLIER = {"annually": 1, "monthly": 12, "weekly": 52, "bi-weekly": 26, "semi-monthly": 24}


def _annual_of(amount, period: str | None) -> float | None:
    try:
        v = float(str(amount).replace(",", ""))
    except (TypeError, ValueError):
        return None
    freq = _PERIOD_TO_FREQUENCY.get((period or "").lower())
    mult = _PERIOD_MULTIPLIER.get(freq or "")
    return round(v * mult, 2) if mult else None


def _name_last(name: str | None) -> str:
    parts = (name or "").strip().lower().split()
    return parts[-1] if parts else ""


def _same_member(a: str | None, b: str | None) -> bool:
    """Two names for one household member.

    The given names must agree (one may be a prefix of the other); the
    surnames must agree or read as one surname the scan spelled two ways.
    "Arredondo Mora" on the certification and "Arredondo Mota" on the bank's
    verification kept one man's checking account as two records and his
    wage as two sources; a surname one letter off, on the same given name,
    is the same person. Two letters off is another family.
    """
    if not a or not b:
        return False
    ta = [t for t in re.split(r"[\s\-]+", a.strip().lower()) if t]
    tb = [t for t in re.split(r"[\s\-]+", b.strip().lower()) if t]
    if len(ta) < 2 or len(tb) < 2:
        return False
    fa, fb = ta[0], tb[0]
    if not (fa == fb or fa.startswith(fb) or fb.startswith(fa)):
        return False
    sa, sb = ta[1:], tb[1:]
    if _surname_token_match(sa[-1], sb[-1]):
        return True
    # A compound surname printed whole on one document and cut to its
    # first part on another ("Arredondo Mora" / "Arredondo"): the shorter
    # is the start of the longer. Middle names sit before the surname, so
    # the comparison runs from the end of the shorter sequence.
    short, long_ = (sa, sb) if len(sa) <= len(sb) else (sb, sa)
    if len(short) < len(long_) and short and all(
        _surname_token_match(x, y) for x, y in zip(short, long_[:len(short)])
    ):
        return True
    return False


def _same_surname(a: str | None, b: str | None) -> bool:
    """The two names end in the same surname (one letter of OCR allowed)."""
    ta = [t for t in re.split(r"[\s\-]+", (a or "").strip().lower()) if t]
    tb = [t for t in re.split(r"[\s\-]+", (b or "").strip().lower()) if t]
    return bool(ta and tb) and _surname_token_match(ta[-1], tb[-1])


def _surname_token_match(x: str, y: str) -> bool:
    if x == y:
        return True
    return len(x) >= 4 and len(y) >= 4 and _edit_distance(x, y) <= 1


def _edit_distance(a: str, b: str) -> int:
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


_TYPE_SYNONYMS = {
    "social security": {"social security", "ssa", "soc. sec.", "soc sec", "ss", "retirement"},
    "supplemental security income": {"supplemental security income", "ssi"},
    "social security disability": {"social security disability", "ssdi", "disability"},
    "child support": {"child support"},
    "pension": {"pension", "retirement"},
    "non-federal wage": {"wage", "wages", "employment", "employer", "salary"},
    "federal wage": {"wage", "federal wage"},
    "temporary assistance": {"tanf", "temporary assistance", "public assistance", "cash aid"},
    "self-employment": {"self-employment", "self employment", "business"},
}
_STOPWORDS = {"of", "the", "and", "inc", "llc", "co", "corp", "administration", "department", "services", "office"}


def _type_key(income_type: str | None) -> str:
    return (income_type or "").strip().lower()


# Words that belong to more than one type ("retirement" is Social Security
# to one form and a pension to another) cannot tell two types apart, so
# they never make a match on their own.
_AMBIGUOUS_TYPE_WORDS = {
    w for w in {x for ws in _TYPE_SYNONYMS.values() for x in ws}
    if sum(1 for ws in _TYPE_SYNONYMS.values() if w in ws) > 1
}


_EARNED_TYPES = frozenset({"non-federal wage", "federal wage", "self-employment"})


def _is_earned(income_type: str | None) -> bool:
    """Wages or self-employment: income the member works for."""
    key = _type_key(income_type)
    return key in _EARNED_TYPES or any(w in (income_type or "").lower() for w in ("wage", "self-employ", "employment"))


def _merge_same_source_records(vi_entries: list[dict]) -> list[dict]:
    """One payer, one member, one income type is one income source.

    Several authorizations from one payer for one member — a county's child
    care certificates, one per child — are components of one income, not
    an employer spelled twice and not two incomes. Records of the same
    member and type whose payer names share a word are merged: the record
    carrying an amount is kept, the pages of the others join it, and the
    count is noted in evidence.
    """
    out: list[dict] = []
    for vi in vi_entries:
        if vi.get("verificationStatus") in ("declared_only", "self_certified"):
            out.append(vi)
            continue
        twin = next(
            (o for o in out
             if o.get("verificationStatus") not in ("declared_only", "self_certified")
             and _same_member(o.get("memberName"), vi.get("memberName"))
             and _same_income_type(o.get("incomeType"), vi.get("incomeType"))
             and bool(_source_words(o.get("sourceName")) & _source_words(vi.get("sourceName")))),
            None,
        )
        if twin is None:
            out.append(vi)
            continue
        keep, other = (twin, vi) if _vi_has_amount(twin) or not _vi_has_amount(vi) else (vi, twin)
        pages = sorted({*(keep.get("sourcePages") or []), *(other.get("sourcePages") or [])})
        keep["sourcePages"] = pages
        for k, v in other.items():
            if keep.get(k) in (None, "", []) and v not in (None, "", []):
                keep[k] = v
        evidence = keep.get("evidence") if isinstance(keep.get("evidence"), dict) else {}
        n = int(str(evidence.get("components", "1")).split()[0]) + 1 if evidence.get("components") else 2
        evidence["components"] = f"{n} documents from this payer (pages {pages})"
        keep["evidence"] = evidence
        logger.info("Income: '%s' and '%s' for %s are one %s source — merged (pages %s)",
                    twin.get("sourceName"), vi.get("sourceName"), vi.get("memberName"), keep.get("incomeType"), pages)
        if keep is not twin:
            out[out.index(twin)] = keep
    return out


def _ssa_payer(name: str | None) -> bool:
    low = (name or "").lower()
    return "social security" in low or bool(re.search(r"\b(ssa|ssi|ssdi)\b|soc\.?\s*sec", low))


def _is_ssa_record(vi: dict) -> bool:
    return _ss_family(vi.get("incomeType")) or _ssa_payer(vi.get("sourceName"))


def _merge_same_benefit_records(vi_entries: list[dict]) -> list[dict]:
    """One member's one Social Security benefit, stated by two documents,
    is one record.

    The SSA letter says "Social Security $994"; the EIV report lists the
    same $994 under "SSI Monthly Assistance Amount"; the 50059 codes the
    line "SI - SSI". Read one document at a time that became a Social
    Security record and an SSI record for one person, $11,928 a year each:
    the household's income doubled, the certification's total was reported
    wrong, and the SSI was reported as verified but never declared.

    Social Security and SSI are two programs, and a person can draw both
    (SS $789 and SSI $198 on one EIV report), so two figures stay two
    records. The same figure under two labels is one benefit whose program
    the documents name differently, which is noted on the record kept: the
    one the certification's line was attached to, else the one marked
    verified, else the first read.

    Likewise a certification's one Social Security line beside the member's
    one verified Social Security record: one payer, one member, one line on
    each side is one income, whichever of the family's names each document
    used. The declaration joins the verified record, where its figure is
    compared with the verification's, instead of standing as a declared-
    only second record while the verified one is reported as undeclared.
    """
    groups: list[list[dict]] = []
    for vi in vi_entries:
        if not _is_ssa_record(vi) or not vi.get("memberName"):
            continue
        for group in groups:
            if _same_member(group[0].get("memberName"), vi.get("memberName")):
                group.append(vi)
                break
        else:
            groups.append([vi])

    dropped: list[dict] = []
    for group in groups:
        verified = [v for v in group if v.get("verificationStatus") not in ("declared_only", "self_certified")]
        declared = [v for v in group if v.get("verificationStatus") == "declared_only"]

        # Two verified statements of one figure are one benefit.
        merged = True
        while merged and len(verified) > 1:
            merged = False
            for i, a in enumerate(verified):
                for b in verified[i + 1:]:
                    annual_a, annual_b = _record_annual(a), _record_annual(b)
                    if annual_a is None or annual_b is None or not _close(annual_a, annual_b):
                        continue
                    keep, other = _benefit_keeper(a, b)
                    _fold_benefit(keep, other, corroborated=True)
                    verified.remove(other)
                    dropped.append(other)
                    merged = True
                    break
                if merged:
                    break

        # One line on the certification, one verified record: one income.
        # A verified record already carrying a line of its own makes the
        # declared-only one a second line, which stays what it is: a
        # second program the certification declares and the packet does
        # not verify.
        if len(verified) == 1 and len(declared) == 1 and not (
            verified[0].get("declaredAnnualAmount") or verified[0].get("declaredSource")
        ):
            keep, line = verified[0], declared[0]
            _fold_benefit(keep, line, corroborated=False)
            dropped.append(line)

    if not dropped:
        return vi_entries
    return [vi for vi in vi_entries if not any(vi is d for d in dropped)]


def _benefit_keeper(a: dict, b: dict) -> tuple[dict, dict]:
    """Of two verified statements of one benefit, the record kept: the one
    the certification's line was attached to, else the one marked
    verified, else the first read."""
    def rank(v: dict) -> tuple[int, int]:
        return (
            0 if v.get("declaredAnnualAmount") or v.get("selfDeclaredAmount") else 1,
            0 if v.get("verificationStatus") == "verified" else 1,
        )
    return (a, b) if rank(a) <= rank(b) else (b, a)


def _fold_benefit(keep: dict, other: dict, *, corroborated: bool) -> None:
    """Fold a second statement of one benefit into the record kept."""
    pages = sorted({*(keep.get("sourcePages") or []), *(other.get("sourcePages") or [])})
    keep["sourcePages"] = pages
    evidence = keep.get("evidence") if isinstance(keep.get("evidence"), dict) else {}
    keep["evidence"] = evidence
    if corroborated:
        where = other.get("type_of_VOI") or "another document"
    else:
        where = other.get("declaredSource") or other.get("selfDeclaredSource") or "the certification"
    if corroborated:
        rate = other.get("rateOfPay")
        unit = other.get("rateUnit") or other.get("frequencyOfPay") or ""
        evidence["corroboratedBy"] = (
            f"{where} (pages {other.get('sourcePages') or []}): "
            f"{other.get('incomeType')} {rate} {unit}".strip()
        )
        if other.get("verificationStatus") == "verified":
            keep["verificationStatus"] = "verified"
        for k, v in other.items():
            if keep.get(k) in (None, "", [], {}) and v not in (None, "", [], {}):
                keep[k] = v
        logger.info(
            "Income: %s's %s (%s) and %s (%s) are one benefit of the same figure — merged (pages %s)",
            keep.get("memberName"), keep.get("incomeType"), keep.get("type_of_VOI"),
            other.get("incomeType"), where, pages,
        )
    else:
        # The certification's line: its annual figure is compared with the
        # verification's downstream, so it is carried as the declared
        # amount, never as a rate the calculator would multiply.
        annual = other.get("declaredAnnualAmount")
        if not annual:
            computed = _record_annual(other)
            annual = f"{computed:.2f}" if computed is not None else None
        if annual and not keep.get("declaredAnnualAmount"):
            keep["declaredAnnualAmount"] = annual
            keep["declaredSource"] = other.get("declaredSource") or other.get("selfDeclaredSource")
        for f in ("certificationAmount", "certificationForm"):
            if other.get(f) and not keep.get(f):
                keep[f] = other[f]
        if other.get("selfDeclaredAmount") and not keep.get("selfDeclaredAmount") and (
            not keep.get("frequencyOfPay") or other.get("frequencyOfPay") in (None, keep.get("frequencyOfPay"))
        ):
            keep["selfDeclaredAmount"] = other["selfDeclaredAmount"]
            keep["selfDeclaredSource"] = other.get("selfDeclaredSource")
        if keep.get("verificationStatus") == "verified_not_declared":
            keep["verificationStatus"] = "verified"
        logger.info(
            "Income: the %s's %s line for %s is the member's one verified Social Security benefit (%s) — "
            "declaration attached, not a second record",
            where, other.get("incomeType"), keep.get("memberName"), keep.get("incomeType"),
        )
    if not _same_income_type(keep.get("incomeType"), other.get("incomeType")):
        evidence["programOnOtherDocument"] = f"{where}: {other.get('incomeType')}"


def _same_income_type(a: str | None, b: str | None) -> bool:
    ka, kb = _type_key(a), _type_key(b)
    if ka and ka == kb:
        return True
    sa = _TYPE_SYNONYMS.get(ka, {ka} if ka else set())
    sb = _TYPE_SYNONYMS.get(kb, {kb} if kb else set())
    # A type given as the ambiguous word itself ("Retirement") matches any
    # type that word can mean; two canonical types do not become the same
    # because they share it.
    if ka in _AMBIGUOUS_TYPE_WORDS or kb in _AMBIGUOUS_TYPE_WORDS:
        return bool(sa & sb)
    return bool((sa & sb) - _AMBIGUOUS_TYPE_WORDS)


def _source_words(name: str | None) -> set[str]:
    return {w for w in re.findall(r"[a-z]{3,}", (name or "").lower()) if w not in _STOPWORDS}


def _source_overlap(a: str | None, b: str | None) -> bool:
    wa, wb = _source_words(a), _source_words(b)
    if wa and wb and (wa & wb):
        return True
    # the declared source is often a type word ("SSA", "Soc. Sec.")
    return _same_income_type(a, b)


source_names_overlap = _source_overlap


def _record_annual(vi: dict) -> float | None:
    from app.services.income_calculator import annualize_history, get_frequency_multiplier
    if vi.get("paymentHistory"):
        annual = annualize_history(vi["paymentHistory"])
        if annual is not None:
            return round(annual, 2)
    for field in ("rateOfPay", "selfDeclaredAmount"):
        val = vi.get(field)
        if not val:
            continue
        try:
            v = float(val)
        except ValueError:
            continue
        mult = get_frequency_multiplier(vi.get("frequencyOfPay") or "") if vi.get("frequencyOfPay") else None
        hours = vi.get("hoursPerPayPeriod")
        if mult and hours and field == "rateOfPay":
            try:
                return round(v * float(hours) * mult, 2)
            except ValueError:
                pass
        if mult:
            return round(v * mult, 2)
    return None


def _close(a: float | None, b: float | None, rel: float = 0.02) -> bool:
    return a is not None and b is not None and abs(a - b) <= max(1.0, abs(b) * rel)


_DECLARED_ANNUAL_CEILING = 400_000.0


def _paystub_sources(ps_entries: list[dict]) -> list[dict]:
    """Employment the paystubs verify, one pseudo-record per (member, employer)."""
    out: dict[tuple[str, str], dict] = {}
    for ps in ps_entries:
        member = ps.get("memberName") or ""
        employer = ps.get("sourceName") or ""
        if not (member and employer):
            continue
        key = (member.lower(), employer.lower())
        rec = out.setdefault(key, {"memberName": member, "sourceName": employer, "pages": set(), "stubs": 0})
        rec["pages"].update(ps.get("sourcePages") or [])
        rec["stubs"] += 1
    return list(out.values())


def _declaration_read_is_complete(declared: list[dict], declared_total) -> bool:
    """True when the declared lines add up to the certification's own total.

    The declared bucket comes from one model call. When that call under-reads
    the income table, every verified source it missed would be reported as
    "not declared" — a false finding per source. The form's total is the
    check on the read: within 10% of it, the list is trusted; otherwise the
    not-declared verdict is withheld and the gap is logged.
    """
    try:
        total = float(str(declared_total).replace(",", "")) if declared_total not in (None, "") else None
    except ValueError:
        total = None
    if not total or total <= 0:
        return False
    annual = [_annual_of(d.get("amount"), d.get("amountPeriod")) for d in declared if d.get("incomeType") != "Zero Income"]
    known = [a for a in annual if a is not None]
    if not known or len(known) < len(annual):
        return False
    return abs(sum(known) - total) <= max(50.0, total * 0.10)


def _drop_total_rows(declared: list[dict], label: str, reference_total=None) -> list[dict]:
    """Remove declared lines that are the sum of other lines on the same page.

    A certification's asset or income table ends in a total, and a
    questionnaire restates one; the model sometimes returns that row as a
    line. Reconciled as a line it becomes a second record carrying the
    whole table again ("Other 6,376.79" beside the accounts that sum to
    it). A line equal to the sum of two or more other lines of its page is
    the table's total, not a claim.
    """
    def _amt(d):
        try:
            return round(float(str(d.get("amount")).replace(",", "")), 2)
        except (TypeError, ValueError):
            return None

    def _sums_to(value, others) -> bool:
        others = [o for o in others if o]
        if not value or len(others) < 2:
            return False
        # Any subset of two or more other lines summing to this one.
        from itertools import combinations
        for k in range(2, min(len(others), 6) + 1):
            for c in combinations(others, k):
                total = round(sum(c), 2)
                # to the cent, or one misread digit apart (6,376.19 read
                # where the page prints 6,376.79)
                if abs(total - value) <= 0.011 or _one_digit_apart(f"{total:.2f}", f"{value:.2f}"):
                    return True
        return False

    def _untyped(d) -> bool:
        t = (d.get("incomeType") or d.get("accountType") or "").strip().lower()
        return t in ("", "other", "other income", "total", "household", "household income", "all sources")

    try:
        ref_total = float(str(reference_total).replace(",", "")) if reference_total not in (None, "", "null") else None
    except ValueError:
        ref_total = None

    kept: list[dict] = []
    for d in declared:
        value = _amt(d)
        is_total = _sums_to(value, [_amt(o) for o in declared if o is not d and o.get("page") == d.get("page")])
        # A questionnaire's "total household income" restates lines that
        # sit on other pages (the certification's). An untyped line equal
        # to the sum of lines anywhere in the declarations is that total.
        if not is_total and _untyped(d):
            is_total = _sums_to(value, [_amt(o) for o in declared if o is not d])
        # The sum test needs every component line to have been read. When
        # one was not, the certification's own total still identifies the
        # row: an untyped line within a few percent of it is the household
        # total, not a member's income (05318: 39,326.90 against 39,819.16).
        if not is_total and _untyped(d) and value and ref_total and ref_total > 0:
            is_total = abs(value - ref_total) / ref_total <= 0.03
        if is_total:
            logger.info("%s: declared line %s on page %s is the sum of other lines — a total row, not a claim",
                        label, d.get("amount"), d.get("page"))
            d["matched"] = True
            continue
        kept.append(d)
    return kept


# Income the household receives as a unit, which the certification lists
# under whichever member the preparer chose (the custodial parent, the head)
# while the verifying statement names the payee. A declared line of such a
# type that matches no record by member still describes the household's
# one verified record of that type.
_HOUSEHOLD_LEVEL_INCOME_TYPES = ("child support", "alimony", "temporary assistance", "tanf",
                                 "public assistance", "general assistance")


def _ss_family(income_type) -> bool:
    """Social Security, SSI and SSDI: the programs one SSA letter states,
    and which a certification lists under one heading ("SS")."""
    t = (income_type or "").lower()
    return bool(t) and ("social security" in t or "supplemental security" in t or t in ("ss", "ssi", "ssdi", "ssa"))


_SSA_BENEFICIARY_RE = re.compile(r"information from\s+(.+?)'\s*s?\s*record", re.IGNORECASE)
_SSA_PROGRAM_RES = (
    ("Supplemental Security Income",
     re.compile(r"current Supplemental Security Income payment is\s*\$?\s*([\d,]+\.\d{2})", re.IGNORECASE)),
    ("Social Security",
     re.compile(r"full monthly Social Security benefit before any deductions is\s*\$?\s*([\d,]+\.\d{2})", re.IGNORECASE)),
)


def _ssa_letter_records(group: DocumentGroup, household_names: list[str] | None) -> list[dict]:
    """Records the SSA Benefit Verification Letter states, read from its
    fixed wording.

    The letter is a template: "the full monthly Social Security benefit
    before any deductions is 0.00 … Benefits were suspended" followed by
    "the current Supplemental Security Income payment is 994.00". Read as
    prose the model returned the suspended program and nothing else, twice,
    for two households. The programs with a positive amount are the
    records; the beneficiary the letter names is the member.
    """
    plain = strip_html(group.combined_text or "")
    if "social security administration" not in plain.lower() and "benefit verification letter" not in plain.lower():
        return []
    m = _SSA_BENEFICIARY_RE.search(plain)
    member = validation.to_title_case(re.sub(r"\s+", " ", m.group(1)).strip()) if m else None
    if member and household_names:
        # OCR doubles a letter ("KKYZER"); the roster spelling is used when
        # one member's name is contained in, or contains, the letter's.
        low = member.lower()
        for name in household_names:
            n = name.lower()
            if n in low or low in n or (n.split()[-1] == low.split()[-1] if n.split() and low.split() else False):
                member = name
                break
    out: list[dict] = []
    for program, rx in _SSA_PROGRAM_RES:
        for pm in rx.finditer(plain):
            amount = validation.normalize_money(pm.group(1))
            if amount is None or float(amount) <= 0:
                continue
            out.append({
                "sourceName": "Social Security Administration",
                "memberName": member,
                "programName": program,
                "incomeType": program,
                "type_of_VOI": "SSA Benefit Letter",
                "rateOfPay": amount,
                "rateUnit": "monthly",
                "frequencyOfPay": "monthly",
                "sourcePages": list(group.pages),
                "verificationStatus": "verified",
                "evidence": {"rateOfPay": pm.group(0)[:80], "memberName": (m.group(0)[:60] if m else "letter names no beneficiary")},
            })
            break
    if out:
        logger.info("Income: SSA letter pages %s read by template — %s",
                    group.pages, [(r["incomeType"], r["rateOfPay"], r["memberName"]) for r in out])
    return out


def _independent_annuals(vi_entries: list[dict], ps_entries: list[dict]) -> list[float]:
    """Annual figures the packet's verifications imply, for corroboration."""
    out: list[float] = []
    for vi in vi_entries:
        a = _record_annual(vi)
        if a:
            out.append(a)
    by_source: dict[tuple[str, str], list[dict]] = {}
    for ps in ps_entries:
        by_source.setdefault(((ps.get("memberName") or "").lower(), (ps.get("sourceName") or "").lower()), []).append(ps)
    from app.services.income_calculator import FREQUENCY_MULTIPLIERS, normalize_frequency
    for stubs in by_source.values():
        grosses = [float(str(ps.get("grossPay")).replace(",", "")) for ps in stubs if ps.get("grossPay") not in (None, "", "null")]
        freq = next((normalize_frequency(ps.get("payInterval")) for ps in stubs if ps.get("payInterval")), None)
        mult = FREQUENCY_MULTIPLIERS.get(freq or "")
        if grosses and mult:
            out.append(sum(grosses) / len(grosses) * mult)
    return out


def _repair_declared_magnitudes(declared: list[dict], reference_total, corroborating: list[float] = ()) -> None:
    """No line of a certification's income table exceeds the table's total.

    A "$42,997.50" read as "642,997.50" (the dollar sign taken for a six)
    is a common scan error, and the line then failed every plausibility
    test while the certification's own total said what it was. A line
    above the total whose leading digit, dropped, brings it to at most the
    total AND within 20% of a figure the packet verifies independently (a
    stub average, a verification's annual) is that misread and is repaired
    with the printed value kept in evidence. The total can itself be a
    misread — a "$4,000.00" beside a $47,000 household — so a repair that
    nothing corroborates is not made; the line is dropped as unreadable.
    """
    try:
        total = float(str(reference_total).replace(",", "")) if reference_total not in (None, "", "null") else None
    except ValueError:
        total = None
    if not total or total <= 0:
        return
    from app.services.income_calculator import _PLAUSIBLE_ANNUAL_MAX
    ceiling = max(_PLAUSIBLE_ANNUAL_MAX.values())
    for d in declared:
        annual = _annual_of(d.get("amount"), d.get("amountPeriod"))
        if annual is None and (d.get("amountPeriod") or "unknown") == "unknown":
            # No period printed: the smallest reading is the amount as an
            # annual figure. A line impossible even read that way is
            # impossible under any period.
            annual = _annual_of(d.get("amount"), "annual")
        # The total can be the misread ("$4,000.00" beside a $47,000
        # household): a line that is plausible on its own is left to the
        # total-mismatch finding, and only an impossible one is repaired.
        if annual is None or annual <= total * 1.02 or annual <= ceiling:
            continue
        raw = str(d.get("amount")).replace(",", "")
        # Two misreads make a line impossible: the dollar sign read as a
        # leading digit ("$42,997.50" → 642997.50), and the decimal point
        # read as a thousands separator ("994.00" → 994,000). Each candidate
        # must fit under the total and match a figure the packet verifies
        # independently; a line whose period is not printed is tried as
        # monthly and as annual, and takes the period that corroborates.
        candidates: list[tuple[float, str]] = []
        if len(raw) > 1 and raw[0].isdigit():
            try:
                candidates.append((float(raw[1:]), "leading digit is the dollar sign"))
            except ValueError:
                pass
        whole = raw.split(".")[0]
        if whole.endswith("000") and len(whole) > 3:
            candidates.append((float(whole[:-3]), "thousands separator is the decimal point"))
        periods = [d.get("amountPeriod")] if (d.get("amountPeriod") or "unknown") != "unknown" else ["monthly", "annual"]
        fixed = fixed_annual = None; why = period_used = None
        for cand, reason in candidates:
            for period in periods:
                cand_annual = _annual_of(f"{cand:.2f}", period)
                if cand_annual is None or cand_annual > total * 1.02:
                    continue
                if any(abs(cand_annual - c) / max(c, cand_annual) <= 0.20 for c in corroborating if c and c > 0):
                    fixed, fixed_annual, why, period_used = cand, cand_annual, reason, period
                    break
            if fixed is not None:
                break
        if fixed is not None:
            logger.info("Declared income: %s exceeds the certification total %.2f — %s; read as %.2f %s "
                        "(corroborated by a verified figure)", d.get("amount"), total, why, fixed, period_used)
            d["quote"] = f"{d.get('quote') or ''} [printed {d.get('amount')}; read as {fixed:.2f}]".strip()
            d["amount"] = f"{fixed:.2f}"
            if (d.get("amountPeriod") or "unknown") == "unknown":
                d["amountPeriod"] = period_used
        else:
            logger.warning("Declared income: %s exceeds the certification total %.2f and fits no repair — line dropped",
                           d.get("amount"), total)
            d["amount"] = None
            d["matched"] = True


def _repair_verified_magnitudes(vi_entries: list[dict], declared: list[dict], reference_total) -> None:
    """No verified income of a household exceeds the household's certified
    total by a leading digit.

    The same scan error `_repair_declared_magnitudes` handles on the
    certification's own lines happens on a verification: "$6,191.28" on an
    EIV coversheet read as "16191.28", annualised past the whole household's
    income. When dropping the leading digit brings the figure within 2% of a
    line the certification declares for that member, the figure is that
    line's, and the record takes the line's income type when no verified
    record carries it — the household's own label for the program is more
    reliable than a type guessed beside a misread number.
    """
    try:
        total = float(str(reference_total).replace(",", "")) if reference_total not in (None, "", "null") else None
    except ValueError:
        total = None
    if not total or total <= 0:
        return
    for vi in vi_entries:
        if vi.get("verificationStatus") in ("declared_only", "self_certified"):
            continue
        annual = _record_annual(vi)
        raw = str(vi.get("rateOfPay") or "").replace(",", "")
        if annual is None or annual <= total * 1.02 or len(raw) < 2 or not raw[0].isdigit():
            continue
        try:
            fixed = float(raw[1:])
        except ValueError:
            continue
        fixed_annual = round(annual * fixed / float(raw), 2) if float(raw) else None
        if fixed_annual is None or fixed_annual > total * 1.02:
            continue
        lines = [
            d for d in declared
            if d.get("kind") not in ("no_assets", "disposal")
            and _same_member(vi.get("memberName"), d.get("memberName"))
            and _close(_annual_of(d.get("amount"), d.get("amountPeriod")), fixed_annual)
        ]
        if not lines:
            continue
        line = lines[0]
        logger.info("Income: %s's verified %s of %s exceeds the certification total %.2f — a leading digit is the "
                    "dollar sign; read as %.2f (the certification declares %s %s)",
                    vi.get("memberName"), vi.get("incomeType"), vi.get("rateOfPay"), total, fixed,
                    line.get("incomeType"), line.get("amount"))
        evidence = vi.get("evidence") if isinstance(vi.get("evidence"), dict) else {}
        evidence["rateOfPay"] = f"printed {vi.get('rateOfPay')}; read as {fixed:.2f} (leading digit is the dollar sign)"
        vi["evidence"] = evidence
        vi["rateOfPay"] = f"{fixed:.2f}"
        declared_type = line.get("incomeType")
        if declared_type and not _same_income_type(vi.get("incomeType"), declared_type) and not any(
            o is not vi and o.get("verificationStatus") not in ("declared_only", "self_certified")
            and _same_member(o.get("memberName"), vi.get("memberName"))
            and _same_income_type(o.get("incomeType"), declared_type)
            for o in vi_entries
        ):
            logger.info("Income: the repaired figure is the certification's %s line — record retyped from %s",
                        declared_type, vi.get("incomeType"))
            vi["incomeType"] = declared_type


def _note_certification_line(rec: dict, d: dict, annual=None, *, cash_value: bool = False) -> None:
    """Record what the certification form itself prints for a record.

    The property's certified figure is kept apart from the household's own
    statement: Cartograph compares it with its own calculation and raises
    an issue when the two differ, which it cannot do with a figure that may
    be the applicant's. The first line the form prints for the record is
    the one kept; a figure is annual on the form, so the annualised value
    stands in when the read gave a period.
    """
    if not is_certification_source(d.get("documentType")):
        return
    if cash_value:
        if rec.get("certificationCashValue") is None and d.get("amount") is not None:
            rec["certificationCashValue"] = d["amount"]
        if rec.get("certificationIncome") is None and d.get("incomeAmount") is not None:
            rec["certificationIncome"] = d["incomeAmount"]
    elif not rec.get("certificationAmount"):
        figure = f"{annual:.2f}" if annual is not None else d.get("amount")
        if not figure:
            return
        rec["certificationAmount"] = figure
    rec["certificationForm"] = rec.get("certificationForm") or d.get("documentType")


def _reconcile_income(vi_entries: list[dict], declared: list[dict], certification_type: str | None,
                      ps_entries: list[dict] | None = None, declared_total=None) -> None:
    """Annotate verified records with what the household declared for them;
    keep unmatched declarations as declared-only records; mark verified
    records the certification never declares.

    Matching is member first (last name, first-name prefix), then any of:
    the same income type, a shared source word, or an annual figure within
    2%. A declared amount goes to selfDeclaredAmount only when the record
    has none and the period is compatible with the record's frequency;
    otherwise it is kept on declaredAnnualAmount so the calculator never
    multiplies an annual figure by twelve.
    """
    for vi in vi_entries:
        if vi.get("verificationStatus") is None and (_vi_has_amount(vi) or vi.get("sourceName")):
            vi["verificationStatus"] = "verified"

    stub_sources = _paystub_sources(ps_entries or [])
    _repair_declared_magnitudes(declared, declared_total, _independent_annuals(vi_entries, ps_entries or []))
    _repair_verified_magnitudes(vi_entries, declared, declared_total)

    for d in _drop_total_rows(declared, "Declared income", declared_total):
        if d.get("incomeType") == "Zero Income" and (d.get("amount") in (None, "0.00")):
            d["matched"] = True   # informational; nothing to reconcile
            continue
        annual_d = _annual_of(d.get("amount"), d.get("amountPeriod"))
        if annual_d is not None and annual_d > _DECLARED_ANNUAL_CEILING:
            # A salary multiplied by a pay-frequency checkbox: the period the
            # model attached is not the period the amount covers.
            logger.info("Declared income: %s × %s = %.2f is not a plausible annual figure — period treated as unknown",
                        d.get("amount"), d.get("amountPeriod"), annual_d)
            d["amountPeriod"] = "unknown"
            annual_d = None
        candidates = [
            vi for vi in vi_entries
            if vi.get("verificationStatus") != "declared_only"
            and _same_member(vi.get("memberName"), d.get("memberName"))
            and (
                _same_income_type(vi.get("incomeType"), d.get("incomeType"))
                or _source_overlap(vi.get("sourceName"), d.get("sourceName"))
                or _close(_record_annual(vi), annual_d)
                # A wage line naming no employer is the member's earned
                # income, whichever earned type the verification carries: a
                # county paying a child care provider is "W - Non-federal
                # wage" on the 50059 and self-employment on the certificate.
                or (not d.get("sourceName") and _is_earned(d.get("incomeType")) and _is_earned(vi.get("incomeType")))
            )
        ]
        if not candidates and (d.get("incomeType") or "").lower() in ("", "other", "other income"):
            # A questionnaire's "other income" line for a member is the
            # member's income the form had no box for. When that member has
            # exactly one verified record no declaration has claimed, this
            # line is about it — the $2,867.30 "other income" beside Arnold's
            # name is his child support, whichever type the read attached.
            unclaimed = [
                vi for vi in vi_entries
                if vi.get("verificationStatus") not in ("declared_only", "self_certified")
                and _same_member(vi.get("memberName"), d.get("memberName"))
                and not vi.get("declaredAnnualAmount") and not vi.get("selfDeclaredSource")
            ]
            if len(unclaimed) == 1:
                logger.info(
                    "Declared income: '%s' %s for %s matches the member's one unclaimed verified record (%s)",
                    d.get("incomeType") or "untyped", d.get("amount"), d.get("memberName"), unclaimed[0].get("sourceName"),
                )
                candidates = unclaimed
            elif not unclaimed and annual_d:
                # Every verified record of this member is already declared
                # elsewhere (the certification claimed them). An untyped
                # line on a second document is then a second declaration of
                # one of them, not a new income: attach it to the record
                # whose figure is nearest, where it is reported alongside
                # the certification's, rather than minting an "other
                # income" record nothing in the packet backs.
                # The member's own records, plus the household-level incomes
                # (child support, assistance) whichever member they sit
                # under — a questionnaire lists those under whoever filled
                # it in.
                mine = [
                    vi for vi in vi_entries
                    if vi.get("verificationStatus") not in ("declared_only", "self_certified")
                    and (_same_member(vi.get("memberName"), d.get("memberName"))
                         or (vi.get("incomeType") or "").lower() in _HOUSEHOLD_LEVEL_INCOME_TYPES)
                ]
                def _gap(vi):
                    ref = _record_annual(vi)
                    try:
                        ref = float(vi.get("declaredAnnualAmount")) if vi.get("declaredAnnualAmount") else ref
                    except ValueError:
                        pass
                    return abs((ref or 0.0) - annual_d) / max(annual_d, ref or 0.0, 1.0)
                if mine:
                    nearest = min(mine, key=_gap)
                    if _gap(nearest) <= 0.5:
                        evidence = nearest.get("evidence") if isinstance(nearest.get("evidence"), dict) else {}
                        nearest["evidence"] = evidence
                        evidence.setdefault("alsoDeclared", f"{d.get('documentType')}: {d.get('amount')} ({d.get('incomeType') or 'untyped'})")
                        d["matched"] = True
                        logger.info(
                            "Declared income: '%s' %s for %s on the %s is a second declaration of %s — noted, not a record",
                            d.get("incomeType") or "untyped", d.get("amount"), d.get("memberName"),
                            d.get("documentType"), nearest.get("sourceName"),
                        )
                        continue
        if not candidates and (
            (d.get("incomeType") or "").lower() in _HOUSEHOLD_LEVEL_INCOME_TYPES
            or _ss_family(d.get("incomeType"))
        ):
            # Child support and assistance reach the household through one
            # member; so does a child's Social Security or SSI, which the
            # certification lists under the parent who receives it while
            # the letter names the child. One verified record of the type,
            # under another member, with nothing declared for it, is this line.
            same_type = [
                vi for vi in vi_entries
                if vi.get("verificationStatus") != "declared_only"
                and (_same_income_type(vi.get("incomeType"), d.get("incomeType"))
                     or (_ss_family(d.get("incomeType")) and _ss_family(vi.get("incomeType"))))
            ]
            declared_member_has_one = any(
                _same_member(vi.get("memberName"), d.get("memberName")) for vi in same_type
            )
            if len(same_type) == 1 and not declared_member_has_one:
                logger.info(
                    "Declared income: %s listed under %s matches the household's one verified %s "
                    "record, which names %s — treated as the same income",
                    d.get("amount"), d.get("memberName"), d.get("incomeType"), same_type[0].get("memberName"),
                )
                candidates = same_type
        if candidates:
            # prefer the candidate whose annual figure agrees, then the first
            candidates.sort(key=lambda vi: 0 if _close(_record_annual(vi), annual_d) else 1)
            vi = candidates[0]
            d["matched"] = True
            if annual_d is not None and not vi.get("declaredAnnualAmount"):
                vi["declaredAnnualAmount"] = f"{annual_d:.2f}"
                vi["declaredSource"] = d.get("documentType")
            _note_certification_line(vi, d, annual_d)
            period_freq = _PERIOD_TO_FREQUENCY.get((d.get("amountPeriod") or "").lower())
            # The household's own statement outranks the certification's
            # line as the self-declared figure: the line is kept as the
            # certified amount, so an application figure read after it
            # takes the slot the line had filled.
            own_statement = (
                is_certification_source(vi.get("selfDeclaredSource"))
                and not is_certification_source(d.get("documentType"))
            )
            if (not vi.get("selfDeclaredAmount") or own_statement) and d.get("amount") and (
                not vi.get("frequencyOfPay") or period_freq in (None, vi.get("frequencyOfPay"))
            ):
                vi["selfDeclaredAmount"] = d["amount"]
                vi["selfDeclaredSource"] = d.get("documentType")
                if period_freq and not vi.get("frequencyOfPay"):
                    vi["frequencyOfPay"] = period_freq
            continue
        # Wages verified by paystubs alone have no verificationIncome record
        # to match; the paystub employer is the verification. Create the
        # employment record here so the paystubs attach to it downstream
        # instead of being reconstructed as an amountless orphan source.
        wage_like = _same_income_type(d.get("incomeType"), "Non-Federal Wage") or not d.get("incomeType")
        stub_match = next(
            (src for src in stub_sources
             if _same_member(src["memberName"], d.get("memberName"))
             and (not d.get("sourceName") or _source_overlap(src["sourceName"], d.get("sourceName")) or wage_like)),
            None,
        ) if wage_like or d.get("sourceName") else None
        if stub_match is not None:
            d["matched"] = True
            period_freq = _PERIOD_TO_FREQUENCY.get((d.get("amountPeriod") or "").lower())
            vi_entries.append({
                "sourceName": stub_match["sourceName"],
                "memberName": stub_match["memberName"],
                "incomeType": d.get("incomeType") or "Non-Federal Wage",
                "selfDeclaredAmount": d.get("amount"),
                "selfDeclaredSource": d.get("documentType"),
                "frequencyOfPay": period_freq,
                "type_of_VOI": "Self-Declaration",
                "sourcePages": sorted(stub_match["pages"]),
                "evidence": {"selfDeclaredAmount": d["quote"]} if d.get("quote") else {},
                "verificationStatus": "verified",
                "declaredAnnualAmount": f"{annual_d:.2f}" if annual_d is not None else None,
                "declaredSource": d.get("documentType"),
            })
            _note_certification_line(vi_entries[-1], d, annual_d)
            stub_sources.remove(stub_match)
            continue
        # Nothing in the packet verifies this declaration: keep it as the
        # household's own statement, flagged as such.
        period_freq = _PERIOD_TO_FREQUENCY.get((d.get("amountPeriod") or "").lower())
        vi_entries.append({
            "sourceName": d.get("sourceName") or (f"{d.get('incomeType')} (declared)" if d.get("incomeType") else "Self-Declaration"),
            "memberName": d.get("memberName"),
            "incomeType": d.get("incomeType"),
            "selfDeclaredAmount": d.get("amount"),
            "selfDeclaredSource": d.get("documentType"),
            "frequencyOfPay": period_freq,
            "type_of_VOI": "Self-Declaration",
            "sourcePages": [d["page"]] if d.get("page") else [],
            "evidence": {"selfDeclaredAmount": d["quote"]} if d.get("quote") else {},
            # On a self-certification the household's statement is the
            # verification by design; elsewhere it is a declaration nobody
            # has verified.
            "verificationStatus": "self_certified" if certification_type == "AR-SC" else "declared_only",
            "declaredAnnualAmount": f"{annual_d:.2f}" if annual_d is not None else None,
            "declaredSource": d.get("documentType"),
        })
        _note_certification_line(vi_entries[-1], d, annual_d)
        d["matched"] = True

    declared_real = [d for d in declared if d.get("incomeType") != "Zero Income"]
    if declared_real and not _declaration_read_is_complete(declared, declared_total):
        logger.info(
            "Declared income: %d line(s) do not add up to the certification total %s — "
            "verified sources are not marked as undeclared", len(declared_real), declared_total,
        )
        declared_real = []
    if declared_real:
        for vi in vi_entries:
            if vi.get("verificationStatus") == "verified" and not vi.get("declaredAnnualAmount") and _vi_has_amount(vi):
                # matched declarations annotate declaredAnnualAmount or
                # selfDeclaredSource; a verified record with neither was
                # never declared.
                if not vi.get("selfDeclaredSource"):
                    vi["verificationStatus"] = "verified_not_declared"


# --- declared assets ------------------------------------------------------------

DECLARED_ASSET_PROMPT = """\
You are reading the household's OWN statements about its assets in a HUD /
Affordable Housing certification packet: the certification form's asset
table (LIHTC TIC Part IV / V, HUD 50059 Section D fields 76-80, RD 3560-8
asset lines), asset self-certifications, no-asset certifications, disposal
of assets certifications, and application or questionnaire disclosures.
These are DECLARATIONS, not statements from a bank or a verifier.

Return every asset declared, one entry per row or line:
{"declared": [{"assetOwner": ..., "accountType": ..., "sourceName": ...,
  "accountNumber": ..., "amount": ..., "incomeAmount": ..., "interestRate": ...,
  "kind": ..., "page": N, "quote": "..."}]}

Rules:
- assetOwner: the household member, as the household composition on the
  form prints the name; resolve member numbers.
- accountType: Checking, Savings, Cash, Prepaid Card, Direct Express, CD,
  Investment, Retirement, Life Insurance, Real Estate, Annuity, ABLE Account,
  Cryptocurrency, Other.
- sourceName: the institution or, for real estate, the property address, as
  printed; null when the row shows only a type.
- accountNumber: as printed (last four is fine); null when absent.
- amount: the cash value / balance exactly as printed, numeric string, no $
  or commas. incomeAmount: the yearly income from the asset if printed.
  interestRate: the interest rate the household wrote for the account, as a
  percent ("2.5" = 2.5%), if printed; null otherwise.
- kind: "asset" for a declared holding, "no_assets" for a certification that
  the household holds no assets, "disposal" for an asset disposed of.
- page / quote: the "--- Page N ---" the line is on and at most 40
  characters of verbatim text from that line containing the amount.
- NEVER return totals, imputed-income lines, passbook rates, or thresholds
  ("$5,000", "$50,000") printed as form text.
- Do not invent a row. Return {"declared": []} when nothing is declared.

Return ONLY valid JSON."""


def _extract_declared_assets(groups: list[DocumentGroup], settings: Settings,
                             certification_type: str | None,
                             household_names: list[str] | None) -> list[dict]:
    if not groups:
        return []
    texts = _build_texts(groups)
    if not texts:
        return []
    prompt = "Read the household's declared assets from these documents:\n\n" + "\n\n---\n\n".join(texts)
    if household_names:
        prompt += _HOUSEHOLD_BLOCK.format(names="; ".join(household_names))
    prompt += _get_cert_context(certification_type)
    page_texts: dict[int, str] = {}
    doc_of_page: dict[int, str] = {}
    for g in groups:
        page_texts.update(_group_page_texts(g))
        for pn in g.pages:
            doc_of_page[pn] = g.document_type
    out, totals = _read_declared_assets(prompt, settings, page_texts, doc_of_page, groups)
    # A read that returned only a form's total line saw a total the lines
    # behind it make up; the same documents are asked once more for those
    # lines. One run listed the application's three accounts, the next only
    # its "Total cash value … $610" line.
    if not out and totals:
        logger.info("Declared assets: only total line(s) read (%s) — asking once more for the lines behind them",
                    ", ".join(totals))
        again = (
            prompt
            + "\n\nThe previous read returned only the total line(s) "
            + ", ".join(f"${t}" for t in totals)
            + ". Return the individual asset lines printed on these pages (each account or holding with "
            "its own value), whether or not they add up to the total, and NOT the total lines themselves. "
            "Return {\"declared\": []} only if no individual asset line is printed."
        )
        out, _ = _read_declared_assets(again, settings, page_texts, doc_of_page, groups)
    # A read that returned nothing from pages that print balances beside
    # asset labels missed them; the pages are read once more with the
    # gap stated. One run of the same packet listed three accounts, the
    # next returned an empty list.
    elif not out and not totals:
        printed = _asset_amounts_printed(page_texts)
        if printed:
            logger.info("Declared assets: no line read although the pages print asset amounts (%s) — reading once more",
                        ", ".join(f"{v:.2f}" for v in sorted(printed)[:6]))
            again = (
                prompt
                + "\n\nThe previous read returned no asset line, yet these pages print amounts beside asset "
                "labels (" + ", ".join(f"${v:,.2f}" for v in sorted(printed)[:6]) + "). Read them again and "
                "return every asset the household declares with its value. Return {\"declared\": []} only "
                "if every such amount is a form threshold, a total, or $0."
            )
            out, _ = _read_declared_assets(again, settings, page_texts, doc_of_page, groups)
    return out


_ASSET_AMOUNT_RE = re.compile(
    r"\b(checking|savings|cash|balance|account|asset|value|market|retirement|401k|ira|stock|bond|cd)\b"
    r"[^$\n]{0,60}?\$\s*(\d[\d,]*(?:\.\d{2})?)",
    re.IGNORECASE,
)


def _asset_amounts_printed(page_texts: dict[int, str]) -> set[float]:
    """Dollar figures of at least $1 printed within reach of an asset label,
    excluding the thresholds forms print as text."""
    found: set[float] = set()
    for text in page_texts.values():
        plain = strip_html(text or "")
        for m in _ASSET_AMOUNT_RE.finditer(plain):
            try:
                v = float(m.group(2).replace(",", ""))
            except ValueError:
                continue
            if 1 <= v < 1_000_000 and v not in (5000.0, 50000.0, 52787.0):
                found.add(v)
    return found


def _read_declared_assets(prompt: str, settings: Settings, page_texts: dict[int, str],
                          doc_of_page: dict[int, str], groups: list[DocumentGroup]) -> tuple[list[dict], list[str]]:
    """One declared-asset read: (lines kept, total-line amounts refused)."""
    try:
        result = call_llm_json(DECLARED_ASSET_PROMPT, prompt, settings)
    except Exception:
        logger.exception("Declared assets: call failed — treating as no declarations")
        return [], []
    rows = result.get("declared") if isinstance(result, dict) else None
    if not isinstance(rows, list):
        return [], []
    out: list[dict] = []
    totals: list[str] = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        amount = validation.normalize_money(str(r.get("amount"))) if r.get("amount") not in (None, "", "null") else None
        income = validation.normalize_money(str(r.get("incomeAmount"))) if r.get("incomeAmount") not in (None, "", "null") else None
        rate = validation.normalize_rate(r.get("interestRate"), "declared.interestRate") if r.get("interestRate") not in (None, "", "null") else None
        try:
            page = int(r.get("page")) if r.get("page") not in (None, "", "null") else None
        except (TypeError, ValueError):
            page = None
        pages = [page] if page in page_texts else list(page_texts)
        if amount is not None and float(amount) > 0 and not _amount_confirmed(amount, page_texts, pages):
            logger.warning("Declared asset: %s on page %s is not printed there by every read of the page — dropped", amount, page)
            continue
        if amount is not None and float(amount) > 0 and (r.get("kind") or "asset").lower() == "asset" \
                and _labelled_total(amount, page_texts, pages):
            logger.info("Declared asset: %s on page %s is printed on a total line — not an asset", amount, page)
            totals.append(amount)
            continue
        out.append({
            "assetOwner": validation.to_title_case(r.get("assetOwner")) if r.get("assetOwner") else None,
            "accountType": r.get("accountType") or None,
            "sourceName": r.get("sourceName") or None,
            "accountNumber": str(r.get("accountNumber")) if r.get("accountNumber") not in (None, "", "null") else None,
            "amount": amount,
            "incomeAmount": income,
            "interestRate": rate,
            "kind": (r.get("kind") or "asset").lower(),
            "page": page,
            "quote": (str(r.get("quote"))[:80] if r.get("quote") else None),
            "documentType": doc_of_page.get(page) if page else (groups[0].document_type if len(groups) == 1 else None),
            "matched": False,
        })
    return out, totals


_ASSET_FAMILIES = {
    "cash": {"checking", "savings", "cash", "prepaid card", "direct express", "debit card", "money market", "cd", "certificate of deposit"},
    "real estate": {"real estate", "property", "home"},
    "investment": {"investment", "retirement", "annuity", "able account", "cryptocurrency", "peer-to-peer", "brokerage", "401k", "ira"},
    "life insurance": {"life insurance"},
}


# Finer than the family: the account kinds a certification lists one line
# each for. Two checking accounts are two kinds-of-the-same; a checking and
# a savings are different kinds even though both are "cash".
_ASSET_KINDS = (
    ("certificates of deposit", "cd"), ("certificate of deposit", "cd"), ("money market", "money market"),
    ("checking", "checking"), ("savings", "savings"), ("prepaid card", "prepaid card"),
    ("direct express", "direct express"), ("debit card", "debit card"), ("cash", "cash"),
    ("real estate", "real estate"), ("property", "real estate"), ("home", "real estate"),
    ("life insurance", "life insurance"), ("retirement", "retirement"), ("401k", "retirement"),
    ("ira", "retirement"), ("annuity", "annuity"), ("able account", "able account"),
    ("cryptocurrency", "cryptocurrency"), ("brokerage", "investment"), ("investment", "investment"),
)


def _asset_kind(account_type: str | None) -> str:
    t = (account_type or "").strip().lower()
    for name, kind in _ASSET_KINDS:
        if name in t:
            return kind
    if re.search(r"\bcds?\b", t):
        return "cd"
    return "other"


def _asset_family(account_type: str | None) -> str:
    t = (account_type or "").strip().lower()
    for fam, names in _ASSET_FAMILIES.items():
        if any(n in t for n in names):
            return fam
    return t or "other"


def _account_numbers_one_edit_apart(a: str | None, b: str | None) -> bool:
    """Two account numbers of at least eight digits that differ by one OCR
    slip — a substituted, dropped or added digit — are one account. Two
    numbers that differ in more than one place are two accounts, whatever
    the last four say."""
    da, db = re.sub(r"\D", "", a or ""), re.sub(r"\D", "", b or "")
    if len(da) < 8 or len(db) < 8 or abs(len(da) - len(db)) > 1:
        return False
    if len(da) == len(db):
        return sum(x != y for x, y in zip(da, db)) == 1
    short, long_ = (da, db) if len(da) < len(db) else (db, da)
    i = 0
    while i < len(short) and short[i] == long_[i]:
        i += 1
    return short[i:] == long_[i + 1:]


def _same_account_number(a: str | None, b: str | None) -> bool:
    """Two printed account numbers that name one account: the same digits,
    one OCR slip apart, or one printed whole and the other masked to its
    last four with the tails agreeing. Two numbers each printed whole that
    differ in more than one place are two accounts even when their last
    four match: the last four alone are not an identity."""
    da, db = re.sub(r"\D", "", a or ""), re.sub(r"\D", "", b or "")
    if len(da) < 4 or len(db) < 4:
        return False
    if da == db or _account_numbers_one_edit_apart(a, b):
        return True
    return (len(da) < 8 or len(db) < 8) and da[-4:] == db[-4:]


def _digits_last4(value: str | None) -> str | None:
    d = re.sub(r"\D", "", value or "")
    return d[-4:] if len(d) >= 4 else None


def _one_digit_apart(a: str, b: str) -> bool:
    """Same length, same leading digit, exactly one differing character — an
    OCR digit slip (6,294.34 against 6,294.74). The leading digit must agree:
    "20.00" and "50.00" are one character apart and are two different assets."""
    return len(a) == len(b) and a[0] == b[0] and sum(1 for x, y in zip(a, b) if x != y) == 1


def _amounts_close(a, b) -> bool:
    try:
        fa, fb = float(a), float(b)
    except (TypeError, ValueError):
        return False
    if abs(fa - fb) <= max(0.02, abs(fb) * 0.01):
        return True
    return _one_digit_apart(f"{fa:.2f}", f"{fb:.2f}")


def _amt_or_none(value) -> float | None:
    try:
        return float(str(value).replace(",", "")) if value not in (None, "", "null") else None
    except ValueError:
        return None


def _amounts_equal(a, b) -> bool:
    try:
        return abs(float(str(a).replace(",", "")) - float(str(b).replace(",", ""))) < 0.005
    except (TypeError, ValueError):
        return False


def _distinctive_amount(value) -> bool:
    """A figure unlikely to be equal by coincidence: non-zero, and either
    carrying cents or not a round multiple of fifty."""
    try:
        v = float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return False
    if v <= 0:
        return False
    return round(v % 1, 2) not in (0.0, 1.0) or v % 50 != 0


def _reconcile_assets(records: list[dict], declared: list[dict], household_names: list[str] | None = None) -> None:
    """Merge each declared asset into the verified record it describes, or
    keep it as a claim when nothing backs it.

    A declaration matches a verified record of the same owner when the
    account numbers share their last four, or when the type family matches
    and the amounts are within 1% or one digit apart. Two records that each
    carry a full account number are never merged; a declaration never
    overwrites a verified balance — it lands on selfDeclaredAmount, where a
    disagreement surfaces as the existing self-declared-vs-verified finding
    instead of as a second asset that doubles the total.
    """
    for rec in records:
        if rec.get("verificationStatus") is None:
            rec["verificationStatus"] = "verified"

    # In a one-person household a declaration and a record that agree on
    # the surname are the same person's however the card or statement
    # spells the given name ("LYDIA Y HURST" embossed, Lynda Hurst on the
    # 50059): there is nobody else the account could belong to.
    one_member = len([n for n in (household_names or []) if (n or "").strip()]) == 1

    def _owners_differ(a: str | None, b: str | None) -> bool:
        if not a or not b or _same_member(a, b):
            return False
        return not (one_member and _same_surname(a, b))

    kept_declared = _drop_total_rows(declared, "Declared assets")
    zero_lines = 0
    for d in kept_declared:
        if d.get("kind") in ("no_assets", "disposal"):
            d["matched"] = True
            continue
        # A self-certification prints every asset kind with a blank or $0
        # beside it: "Cash on hand $0", "Bonds $0". Those lines say the
        # household has none of that kind; they are not assets, and as
        # records they filled Cartograph with five $0 accounts for a
        # household with no assets at all. A $0 line with an account
        # number is a real account at zero and is kept.
        d_amount = _amt_or_none(d.get("amount"))
        if (d_amount is None or d_amount == 0) and not _digits_last4(d.get("accountNumber")):
            d["matched"] = True
            zero_lines += 1
            continue
        d_last4 = _digits_last4(d.get("accountNumber"))
        fam = _asset_family(d.get("accountType"))
        best = None
        for rec in records:
            if rec.get("verificationStatus") == "declared_only":
                continue
            if _owners_differ(rec.get("assetOwner"), d.get("assetOwner")):
                continue
            r_last4 = _digits_last4(rec.get("accountNumber"))
            if d_last4 and r_last4:
                if d_last4 == r_last4 or _account_numbers_one_edit_apart(d.get("accountNumber"), rec.get("accountNumber")):
                    best = rec
                    break
                continue
            r_value = rec.get("currentBalance") or rec.get("averageSixMonthBalance")
            same_family = _asset_family(rec.get("accountType")) == fam
            untyped = fam in ("other", "")
            if d.get("amount") is None or not r_value:
                continue
            # Same family within tolerance, or — for a line the form does not
            # type ("Personal Property Held as an Investment", "Government
            # Benefits") — the same owner's balance to the cent: a
            # self-certification restates the accounts the statements verify.
            if (same_family and _amounts_close(d["amount"], r_value)) or (
                untyped and _amounts_close(d["amount"], r_value)
            ):
                best = rec
                break
        if best is None and d.get("amount") is not None and _distinctive_amount(d["amount"]):
            # A questionnaire lists the household's assets under whichever
            # member filled it in; the statement names the account holder.
            # A balance that matches a verified record of the same family
            # (or an untyped line) to the cent is that account, not a
            # second one — "Child Support Fund 82.05" under the daughter is
            # the head's checking account ending 2788 with $82.05 in it.
            # Same family first; failing that, any verified record. A
            # distinctive figure equal to the cent is stronger evidence than
            # the type the read attached: "Cash 6,294.74" beside the verified
            # real estate at $6,294.74 is the property, typed wrong.
            exact = [
                rec for rec in records
                if rec.get("verificationStatus") != "declared_only"
                and (rec.get("currentBalance") or rec.get("averageSixMonthBalance"))
                and not _digits_last4(d.get("accountNumber"))
                and _amounts_equal(d["amount"], rec.get("currentBalance") or rec.get("averageSixMonthBalance"))
            ]
            exact.sort(key=lambda rec: 0 if _asset_family(rec.get("accountType")) == fam or fam in ("other", "") else 1)
            if exact:
                rec = exact[0]
                logger.info(
                    "Declared assets: %s %s listed under %s equals %s's verified %s balance to the cent "
                    "— treated as the same asset", d.get("accountType") or "untyped", d["amount"],
                    d.get("assetOwner"), rec.get("assetOwner"), rec.get("accountType") or "asset",
                )
                best = rec
        if best is None and d_amount is None:
            # A declared line carrying an account number but no figure — a
            # questionnaire's "Bank of America, Savings, 3252…" — is a
            # disclosure, not a balance. Matched above when a verified
            # account is the same number within one OCR slip; otherwise it
            # is never delivered as an empty record. The questionnaire
            # rules already ask for a record when a disclosed asset has
            # nothing behind it.
            logger.info(
                "Declared assets: %s at %s (acct …%s) under %s states no amount and matches no "
                "verified account — a disclosure, not a record",
                d.get("accountType") or "untyped", d.get("sourceName"), d_last4, d.get("assetOwner"),
            )
            d["matched"] = True
            continue
        if best is None and d.get("amount") is not None:
            # The certification lists the household's accounts one line per
            # kind. When the owner has exactly one verified account of that
            # kind and declares exactly one, they are the same account
            # whatever the balances say — the 50059's checking $556 and the
            # bank's verification of the only checking account are one
            # record with a discrepancy, not two accounts and a doubled
            # total. The discrepancy surfaces through selfDeclaredAmount.
            kind = _asset_kind(d.get("accountType"))
            if kind != "other":
                def _owners_ok(rec):
                    return (not d.get("assetOwner") or not rec.get("assetOwner")
                            or _same_member(rec.get("assetOwner"), d.get("assetOwner")))
                # Only a record that carries a figure counts as verified
                # here: a request form the bank never answered names an
                # account of the kind but verifies nothing, and pairing the
                # declared line with it would deliver the household's own
                # figure as a verified balance.
                same_kind = [
                    rec for rec in records
                    if rec.get("verificationStatus") != "declared_only"
                    and _asset_has_figures(rec)
                    and _asset_kind(rec.get("accountType")) == kind and _owners_ok(rec)
                ]
                declared_same = [
                    o for o in kept_declared
                    if o is not d and o.get("kind") not in ("no_assets", "disposal")
                    and _asset_kind(o.get("accountType")) == kind and _owners_ok(o)
                    and o.get("documentType") == d.get("documentType")
                ]
                # Two statements of one account are read as two records
                # until the pipeline merges them by account number, which
                # runs after this step. Counted as records they looked like
                # two checking accounts, and the 50059's only checking line
                # was written out as an orphan record beside the account it
                # described. Records whose numbers name one account are one
                # account here; a record with no number stands alone.
                accounts: list[list[dict]] = []
                for rec in same_kind:
                    group = next((g for g in accounts if rec.get("accountNumber")
                                  and any(_same_account_number(rec.get("accountNumber"), o.get("accountNumber")) for o in g)), None)
                    if group is None:
                        accounts.append([rec])
                    else:
                        group.append(rec)
                if len(accounts) == 1 and not declared_same:
                    # The line lands on the fullest read; the merge that
                    # follows carries it onto the single record.
                    best = max(accounts[0], key=lambda rec: sum(1 for v in rec.values() if v not in (None, "", [])))
                    logger.info(
                        "Declared assets: the only %s account declared (%s) is the only %s account "
                        "verified (%s%s) — treated as the same account",
                        kind, d.get("amount"), kind,
                        best.get("currentBalance") or best.get("averageSixMonthBalance"),
                        f", read as {len(accounts[0])} records" if len(accounts[0]) > 1 else "",
                    )
        from_certification = is_certification_source(d.get("documentType"))
        if best is not None:
            d["matched"] = True
            _note_certification_line(best, d, cash_value=True)
            # The household's own statement outranks the certification's
            # line as the self-declared balance (see _reconcile_income).
            own_statement = is_certification_source(best.get("selfDeclaredSource")) and not from_certification
            if (not best.get("selfDeclaredAmount") or own_statement) and d.get("amount") is not None:
                best["selfDeclaredAmount"] = d["amount"]
                best["selfDeclaredSource"] = d.get("documentType")
            # The certification's income line is the certified figure, kept
            # on its own field; incomeAmount is what a verification or the
            # household's own form states.
            if not best.get("incomeAmount") and d.get("incomeAmount") is not None and not from_certification:
                best["incomeAmount"] = d["incomeAmount"]
            # The rate the household wrote is its own figure; a certification
            # form prints no rate of its own.
            if not best.get("interestRate") and d.get("interestRate") is not None and not from_certification:
                best["interestRate"] = d["interestRate"]
            if not best.get("sourceName") and d.get("sourceName"):
                best["sourceName"] = d["sourceName"]
            continue
        records.append({
            "documentType": d.get("documentType"),
            "assetOwner": d.get("assetOwner"),
            "sourceName": d.get("sourceName"),
            "selfDeclaredAmount": d.get("amount"),
            "selfDeclaredSource": d.get("documentType"),
            "accountType": d.get("accountType"),
            "accountNumber": d.get("accountNumber"),
            "incomeAmount": None if from_certification else d.get("incomeAmount"),
            "interestRate": None if from_certification else d.get("interestRate"),
            "sourcePages": [d["page"]] if d.get("page") else [],
            "evidence": {"selfDeclaredAmount": d["quote"]} if d.get("quote") else {},
            "verificationStatus": "declared_only",
        })
        _note_certification_line(records[-1], d, cash_value=True)
        d["matched"] = True


def _is_benefit_letter_group(g: DocumentGroup) -> bool:
    label = (g.document_type or "").lower()
    if "benefit letter" in label or label.startswith("ssa"):
        return True
    text = (g.combined_text or "").lower()
    return "benefit verification letter" in text and "social security administration" in text


def _is_stub_group(g: DocumentGroup) -> bool:
    label = (g.document_type or "").lower()
    return "paystub" in label or "pay stub" in label or "pay-slip" in label


def _wage_type(income_type) -> bool:
    t = (income_type or "").lower()
    return not t or "wage" in t or "employment" in t or "salary" in t


def extract_income(
    groups: list[DocumentGroup],
    settings: Settings,
    certification_type: str | None = None,
    household_names: list[str] | None = None,
    declared_total=None,
    page_reader=None,
) -> IncomeExtraction:
    """Extract income: one call per source document, provenance enforced,
    the household's declarations read separately and reconciled in code.

    See the section header above for why. Per document, in order: extract;
    stamp the group's pages and drop any amount the pages do not carry; if a
    record names a source without an amount, ask once more for the amount
    from this document alone; if the document prints dollar figures and
    produced no record at all, read it once more with neutral wording.
    """
    # A countersigned confirmation sheet is read twice: for the household's
    # declaration line and, when the resident agrees and signs, for the
    # third-party figures it restates.
    source_groups = [g for g in groups if g.category != "ignore"
                     and (not _is_income_declaration(g) or is_countersigned_confirmation(g.document_type))]
    decl_groups = [g for g in groups if g.category != "ignore" and _is_income_declaration(g)]
    if not source_groups and not decl_groups:
        logger.info("No income documents found")
        return IncomeExtraction()
    system_prompt = INCOME_SYSTEM_PROMPT + _PROVENANCE_BLOCK + _GROUNDING_BLOCK

    def _read(g: DocumentGroup, intro: str) -> tuple[list[dict], list[dict]]:
        prompt = _single_document_prompt(g, intro, certification_type, household_names)
        result = validation.validate_income(call_llm_json(system_prompt, prompt, settings))
        si = result.get("sourceIncome") or {}
        vis = [r for r in (si.get("verificationIncome") or []) if isinstance(r, dict)]
        pss = [r for r in (si.get("payStub") or []) if isinstance(r, dict)]
        _enforce_provenance(vis, _INCOME_AMOUNT_FIELDS, g, "Income")
        _note_redactions(vis, ("rateOfPay", "ytdAmount", "overtimeRate"), g)
        _prune_payment_history(vis, g, "Income")
        _enforce_provenance(pss, _PAYSTUB_AMOUNT_FIELDS, g, "Income")
        # A verification form names the person in a field the OCR may
        # garble (an employer form's employee-name line came through as
        # "2- 2- 2- 2-"). The classifier has already attributed the
        # document to a household member; a record read from it with no
        # name is that member's, not nobody's — unnamed, the record was
        # dropped and the packet's only wage went out as "no income".
        if g.person_name:
            for rec in (*vis, *pss):
                if not (rec.get("memberName") or "").strip():
                    rec["memberName"] = g.person_name
                    logger.info("Income: '%s' pages %s record without a member name attributed to %s, "
                                "whom the document is about", g.document_type, g.pages, g.person_name)
        # A program line reading $0.00 (the retirement letter that also says
        # the SSI payment is $0.00) is not income and never owes a record.
        kept = []
        for vi in vis:
            amounts = [vi.get(f) for f in _INCOME_AMOUNT_FIELDS if vi.get(f) not in (None, "", "null")]
            if amounts and all(_is_zero_money(a) for a in amounts):
                logger.info("Income: '%s' pages %s states $0.00 for %s — not a record",
                            g.document_type, g.pages, vi.get("incomeType") or vi.get("sourceName"))
                continue
            kept.append(vi)
        return kept, pss

    def _one(g: DocumentGroup) -> tuple[DocumentGroup, list[dict], list[dict]]:
        vis, pss = _read(g, "Extract income data from this document:")
        if _is_stub_group(g):
            # A stub's "Child Support" line is a deduction from the wage,
            # not income received; a stub verifies wages and nothing else.
            kept_vis = [vi for vi in vis if _wage_type(vi.get("incomeType"))]
            if len(kept_vis) < len(vis):
                logger.info("Income: '%s' pages %s: dropped %d non-wage record(s) read off a pay stub",
                            g.document_type, g.pages, len(vis) - len(kept_vis))
            vis = kept_vis
        amountless_vi = [vi for vi in vis if (vi.get("sourceName") or vi.get("memberName")) and not _vi_has_amount(vi)]
        amountless_ps = [ps for ps in pss if (ps.get("sourceName") or ps.get("memberName")) and not ps.get("grossPay")]
        if amountless_vi or amountless_ps:
            logger.info("Income: '%s' pages %s has %d record(s) without an amount — asking this document once more",
                        g.document_type, g.pages, len(amountless_vi) + len(amountless_ps))
            recovered = _retry_income_amounts(_build_texts([g]), amountless_vi, amountless_ps, certification_type, settings)
            if recovered:
                _enforce_provenance(amountless_vi, _INCOME_AMOUNT_FIELDS, g, "Income (amount retry)")
                _enforce_provenance(amountless_ps, _PAYSTUB_AMOUNT_FIELDS, g, "Income (amount retry)")
        # A fixed-benefit record with no amount after the retry is a program
        # the letter mentions without paying ("payments were stopped", a
        # second program on the same letter): not income, and it would pair
        # with the paying record as a duplicate source.
        before = len(vis)
        vis = [
            vi for vi in vis
            if _vi_has_amount(vi)
            or (vi.get("incomeType") or "").strip().lower() not in _FIXED_INCOME_TYPES + ("zero income",)
        ]
        if len(vis) < before:
            logger.info("Income: '%s' pages %s: dropped %d fixed-benefit record(s) with no amount",
                        g.document_type, g.pages, before - len(vis))
        if not vis and not pss and _document_amounts(g):
            logger.info("Income: '%s' pages %s prints dollar figures but produced no record — reading it once more",
                        g.document_type, g.pages)
            vis, pss = _read(
                g,
                "This document was read once and produced no income record. Read it again and "
                "extract only the income it actually states. If it states no current income for "
                "anyone, or every figure on it is $0.00, return empty lists:",
            )
        return g, vis, pss

    vi_entries: list[dict] = []
    ps_entries: list[dict] = []
    by_group: dict[int, tuple[list[dict], list[dict]]] = {}
    for g, vis, pss in _run_per_group(source_groups, _one, settings, "Income"):
        if not any(_vi_has_amount(vi) for vi in vis):
            vis = vis + _ssa_letter_records(g, household_names)
        by_group[id(g)] = (vis, pss)

    # A stub the read took no gross from, or a benefit letter it took no
    # amount from, is a page the text did not carry: the caller's page
    # reader transcribes it from the image and the document is read again
    # — here, before reconciliation, so the records it yields meet the
    # certification's lines like any other.
    if page_reader:
        want: list[int] = []
        for g in source_groups:
            vis, pss = by_group.get(id(g), ([], []))
            if any(not ps.get("grossPay") for ps in pss) or (
                _is_benefit_letter_group(g) and not any(_vi_has_amount(vi) for vi in vis)
            ):
                want.extend(pn for pn in g.pages if pn not in want)
        if want:
            reread = set(page_reader(want) or [])
            for g in source_groups:
                if any(pn in reread for pn in g.pages):
                    logger.info("Income: '%s' pages %s re-read from image — extracting the document again",
                                g.document_type, g.pages)
                    _, vis, pss = _one(g)
                    if not any(_vi_has_amount(vi) for vi in vis):
                        vis = vis + _ssa_letter_records(g, household_names)
                    by_group[id(g)] = (vis, pss)

    for g in source_groups:
        vis, pss = by_group.get(id(g), ([], []))
        vi_entries.extend(vis)
        ps_entries.extend(pss)
    _unify_paystub_sources(ps_entries)
    _repair_paystub_ytd(ps_entries)
    vi_entries = _merge_same_source_records(vi_entries)

    declared = _extract_declared_income(decl_groups, settings, certification_type, household_names)
    _reconcile_income(vi_entries, declared, certification_type, ps_entries, declared_total)
    vi_entries = _merge_same_benefit_records(vi_entries)

    result = scrub_extracted_dict({
        "sourceIncome": {"payStub": ps_entries, "verificationIncome": vi_entries},
        "declared": declared,
    }) or {}
    si = result.get("sourceIncome") if isinstance(result.get("sourceIncome"), dict) else {}
    for bucket in ("verificationIncome", "payStub"):
        recs = si.get(bucket) if isinstance(si, dict) else None
        if isinstance(recs, list):
            kept, dropped = drop_records_without_identity(recs, identity_fields=("memberName", "sourceName"))
            if dropped:
                logger.warning("Income: dropped %d %s record(s) with no member/source name", dropped, bucket)
            si[bucket] = kept
    if isinstance(si, dict):
        result["sourceIncome"] = si
    vi_final = si.get("verificationIncome", []) if isinstance(si, dict) else []
    logger.info(
        "Extracted %d pay stubs, %d verification income records from %d source document(s); "
        "%d declared line(s), %d declared-only, %d verified-not-declared",
        len(si.get("payStub", []) if isinstance(si, dict) else []), len(vi_final), len(source_groups),
        len(declared),
        sum(1 for v in vi_final if v.get("verificationStatus") == "declared_only"),
        sum(1 for v in vi_final if v.get("verificationStatus") == "verified_not_declared"),
    )
    return IncomeExtraction.model_validate(result)


# The second read of an asset document that prints dollar figures but
# produced nothing. It names what an account looks like instead of asking
# the model to "extract only what the document actually shows": that
# wording, on a borderline document such as an ATM receipt carrying the
# account balance, made the model return an empty list every time, so the
# re-read could never recover the account the first read had missed.
_ASSET_REREAD_INTRO = (
    "This document was read once and produced no asset record, yet it prints dollar "
    "figures. Read it again. A balance printed on a bank or credit-union statement, an "
    "ATM or teller receipt, a card or account summary, a verification form, or an "
    "investment or insurance statement is an account: return it with the balance as "
    "printed, the institution, and the account number if one is shown. Return an empty "
    "list only when none of the figures is an account balance or asset value (for "
    "example a letter that states only income, or a form left blank):"
)


def extract_assets(
    groups: list[DocumentGroup],
    settings: Settings,
    certification_type: str | None = None,
    household_names: list[str] | None = None,
) -> AssetExtraction:
    """Extract assets: one call per statement or verification document,
    provenance enforced; self-certifications and certification-form asset
    rows are read as declarations and merged into the records they describe.
    """
    source_groups = [g for g in groups if g.category != "ignore" and not _is_asset_declaration(g)]
    decl_groups = [g for g in groups if g.category != "ignore" and _is_asset_declaration(g)]
    if not source_groups and not decl_groups:
        logger.info("No asset documents found")
        return AssetExtraction()
    system_prompt = ASSET_SYSTEM_PROMPT + _PROVENANCE_BLOCK + _GROUNDING_BLOCK

    def _read(g: DocumentGroup, intro: str) -> list[dict]:
        prompt = _single_document_prompt(g, intro, certification_type, household_names)
        result = validation.validate_assets(call_llm_json(system_prompt, prompt, settings))
        recs = [r for r in (result.get("assetInformation") or []) if isinstance(r, dict)]
        _enforce_provenance(recs, _ASSET_AMOUNT_FIELDS, g, "Assets")
        _note_redactions(recs, ("currentBalance", "averageSixMonthBalance", "incomeAmount"), g)
        # A statement names its holder in a header the OCR may lose. The
        # classifier has attributed the document to a household member; a
        # record read from it with no owner is that member's. Unowned, the
        # consumer could match it to nobody and skipped it.
        if g.person_name:
            for rec in recs:
                if not (rec.get("assetOwner") or "").strip():
                    rec["assetOwner"] = g.person_name
                    logger.info("Assets: '%s' pages %s record without an owner attributed to %s, "
                                "whom the document is about", g.document_type, g.pages, g.person_name)
        return recs

    def _one(g: DocumentGroup) -> list[dict]:
        recs = _read(g, "Extract asset data from this document:")
        if not recs and _document_amounts(g):
            logger.info("Assets: '%s' pages %s prints dollar figures but produced no record — reading it once more",
                        g.document_type, g.pages)
            recs = _read(g, _ASSET_REREAD_INTRO)
            # The re-read exists to recover a balance the first read
            # missed. A record it returns without any figure is the blank
            # request form read as an account, not a recovery: dropped.
            blank = [r for r in recs if not _asset_has_figures(r)]
            if blank:
                logger.info("Assets: '%s' pages %s re-read produced %d record(s) with no figure — not kept",
                            g.document_type, g.pages, len(blank))
                recs = [r for r in recs if _asset_has_figures(r)]
        return recs

    records: list[dict] = []
    for recs in _run_per_group(source_groups, _one, settings, "Assets"):
        records.extend(recs)
    records = _dedupe_asset_records(records)
    records = _merge_empty_verifications(records)
    logger.info("Extracted %d asset records from %d source document(s)", len(records), len(source_groups))

    declared = _extract_declared_assets(decl_groups, settings, certification_type, household_names)
    _reconcile_assets(records, declared, household_names)

    zero_lines = sum(
        1 for d in declared
        if d.get("kind") == "asset" and (_amt_or_none(d.get("amount")) in (None, 0.0)) and not _digits_last4(d.get("accountNumber"))
    )
    if zero_lines:
        logger.info("Assets: %d declared line(s) state $0 or no amount with no account number — none of that kind, not records", zero_lines)
    result = scrub_extracted_dict({"assetInformation": records, "declared": declared}) or {}
    if isinstance(result.get("assetInformation"), list):
        kept, dropped = drop_records_without_identity(
            result["assetInformation"], identity_fields=("sourceName", "accountType", "assetOwner"),
        )
        if dropped:
            logger.warning("Assets: dropped %d asset record(s) with no identity", dropped)
        result["assetInformation"] = kept
    logger.info(
        "Assets: %d record(s) after reconciling %d declared line(s); %d declared-only",
        len(result.get("assetInformation", [])), len(declared),
        sum(1 for r in result.get("assetInformation", []) if r.get("verificationStatus") == "declared_only"),
    )
    return AssetExtraction.model_validate(result)
