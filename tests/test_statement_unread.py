"""A bank statement whose figures the read lost.

On J-ALP2-12937 the six Chase statements were classified correctly, but
OCR returned their headings ("Beginning Balance", "Deposits and Additions",
"Ending Balance") with nothing beside them and a routing id in the AMOUNT
column. The page-wide ink check saw every label present and did not fire,
the one statement the extractor built had no balance, and the adapter
withheld the account with a warning only the log saw. Cartograph received
the $24 declared checking and no statements, and the file looked as if the
statements were never obtained.

Two things change. A page that prints several statement headings and
almost no money figures is queued for a vision read, and the vision text is
kept beside the OCR text when it is not the longer one. And an account
whose statements are present but yielded no balance goes out as a finding
instead of disappearing.
"""

from types import SimpleNamespace

from app.core.config import Settings
from app.schemas.extraction import AssetEntry, AssetExtraction, BankStatementEntry, VerificationOfAsset
from app.services.cartograph.adapter import build_asset_records, build_findings
from app.services.pdf_service import _amount_columns_lost

CHASE_LOST = """CHASE  Total Checking
JORGE MEDINA          Account Number: 000000902994417
November 10, 2026 through December 08, 2026

CHECKING SUMMARY
Beginning Balance
Deposits and Additions
ATM & Debit Card Withdrawals
Electronic Withdrawals
Ending Balance

DEPOSITS AND ADDITIONS
DATE   DESCRIPTION                                   AMOUNT
11/12  SSA Treas 310 XXSOC SEC  PPID 9031736026
12/03  SSA Treas 310 XXSOC SEC  PPID 9031736026
Total Deposits and Additions
"""

CHASE_READ = """CHASE  Total Checking
JORGE MEDINA          Account Number: 000000902994417
November 10, 2026 through December 08, 2026

CHECKING SUMMARY                       INSTANCES    AMOUNT
Beginning Balance                                  $1,204.18
Deposits and Additions                      2       2,290.00
ATM & Debit Card Withdrawals               14      -1,118.46
Electronic Withdrawals                      3        -842.00
Ending Balance                                     $1,533.72

DEPOSITS AND ADDITIONS
DATE   DESCRIPTION                                   AMOUNT
11/12  SSA Treas 310 XXSOC SEC  PPID 9031736026   $1,145.00
12/03  SSA Treas 310 XXSOC SEC  PPID 9031736026    1,145.00
Total Deposits and Additions                       $2,290.00
"""

BOILERPLATE = """IN CASE OF ERRORS OR QUESTIONS ABOUT YOUR ELECTRONIC FUNDS TRANSFERS
Call us at 1-866-564-2262. Your ending balance may differ from your
available balance if deposits are pending. We will tell you the results
of our investigation within 10 business days. Member FDIC.
"""

PAYSTUB = """ACME STAFFING  Earnings Statement  Pay date 11/14/2026
Regular  40.00  18.50  740.00   YTD 31,450.00
Gross Pay 740.00   Net Pay 612.18
Federal Tax 61.20  Social Security 45.88  Medicare 10.73
"""


WORKSHEET = """RECONCILIATION OF YOUR ACCOUNT
DEPOSITS NOT CREDITED   CHECKS OUTSTANDING
Date  Amount    Check No.  Amount    TOTAL $
ENTER ENDING BALANCE SHOWN ON THIS STATEMENT
ADD TOTAL DEPOSITS NOT CREDITED  +   SUBTOTAL =
SUBTRACT TOTAL CHECKS OUTSTANDING  -   TOTAL =  YOUR BALANCE
ADD INTEREST (IF ANY)  +   SUBTRACT SERVICE CHARGE (IF ANY)  -
"""

HOW_TO_BALANCE = """How to Balance your Account   Page 2 of 6
Begin by adjusting your account register as follows:
- Subtract any service charges shown on this statement.
- Subtract any automatic payments, transfers or other electronic withdrawals not previously recorded.
- Add any interest earned if you have an interest-bearing account.
Enter the ending balance shown on this statement. Add deposits and additions not shown.
"""


def test_a_statement_page_with_headings_and_no_figures_is_a_lost_amount_column():
    headings, figures = _amount_columns_lost(CHASE_LOST)
    assert headings >= 3 and figures == 0


def test_a_complete_statement_page_boilerplate_and_a_pay_stub_are_not():
    assert _amount_columns_lost(CHASE_READ) is None
    assert _amount_columns_lost(BOILERPLATE) is None       # one heading in prose
    assert _amount_columns_lost(PAYSTUB) is None           # amounts, no statement headings
    # The blank worksheet on the back of a statement carries the headings and no figures by design.
    assert _amount_columns_lost(WORKSHEET) is None and _amount_columns_lost(HOW_TO_BALANCE) is None
    assert _amount_columns_lost("") is None and _amount_columns_lost(None) is None


def test_the_detector_reads_the_text_the_extractor_will_see():
    """Grounding markup around the headings does not hide them."""
    marked = CHASE_LOST.replace("Beginning Balance", "<|ref|>text<|/ref|><|det|>[[10, 20, 300, 40]]<|/det|>Beginning Balance")
    assert _amount_columns_lost(marked) is not None


def _members():
    return [{"ref": "m01", "first_name": "Jorge", "last_name": "Medina"}]


def _settings():
    return Settings(cartograph_asset_types=["checking", "savings", "other"])


def test_an_account_whose_statements_gave_no_balance_is_withheld_and_reported():
    unread = AssetEntry(
        assetOwner="Jorge Medina", accountType="Checking", sourceName="Chase",
        accountNumber="000000902994417", verificationStatus="verified", sourcePages=[11, 12, 13, 14],
        bankStatment=[BankStatementEntry(statementDate="2026-12-08", balance=None)],
    )
    declared = AssetEntry(
        assetOwner="Jorge Medina", accountType="Checking", sourceName="Chase",
        selfDeclaredAmount="24.00", selfDeclaredSource="No Asset Certification",
        verificationStatus="declared_only", sourcePages=[9],
    )
    ex = SimpleNamespace(assets=AssetExtraction(assetInformation=[unread, declared]))
    warnings: list[str] = []
    findings = []
    records = build_asset_records(ex, _members(), _settings(), warnings, findings)

    # The declared account still goes, as the household's own statement.
    assert len(records) == 1 and records[0]["manual_balance"] == "24.00" and records[0]["bank_statements"] == []
    assert any("carries no figure" in w and "not sent" in w for w in warnings)

    # The unread statements are a finding, placed on the account and its pages.
    assert len(findings) == 1
    f = findings[0]
    assert f.code == "ASSET_STATEMENT_UNREAD" and f.category == "asset" and f.result == "na"
    assert f.subject_type == "asset_record" and f.subject_ref["source_name"] == "Chase"
    assert f.pages == [11, 12, 13, 14]
    assert "1 bank statement dated 2026-12-08" in f.text and "Chase" in f.text and "no balance could be read" in f.text
    assert f.assignment == "internal" and f.resolution_type == "presence_only"

    # Through the findings builder it reaches the payload with the member resolved.
    out = build_findings(SimpleNamespace(finding_records=[], findings=[]), _members(), findings)
    assert len(out) == 1
    row = out[0]
    assert row["code"] == "ASSET_STATEMENT_UNREAD" and row["member_ref"] == "m01"
    assert row["subject_label"] == "Jorge Medina — Chase — Checking"
    assert row["finding_key"] and row["pages"] == [11, 12, 13, 14]


def test_several_statements_name_their_span_and_the_key_is_stable():
    stubs = [BankStatementEntry(statementDate=d, balance=None)
             for d in ("2026-07-08", "2026-08-08", "2026-09-08", "2026-10-08", "2026-11-08", "2026-12-08")]
    asset = AssetEntry(assetOwner="Jorge Medina", accountType="Checking", sourceName="Chase",
                       verificationStatus="verified", sourcePages=list(range(11, 27)), bankStatment=stubs)
    first, second = [], []
    build_asset_records(SimpleNamespace(assets=AssetExtraction(assetInformation=[asset])), _members(), _settings(), [], first)
    build_asset_records(SimpleNamespace(assets=AssetExtraction(assetInformation=[asset])), _members(), _settings(), [], second)
    assert "6 bank statements dated 2026-07-08 to 2026-12-08" in first[0].text
    assert "(pages 11-26)" in first[0].text
    assert first[0].finding_key == second[0].finding_key


def test_an_unanswered_verification_request_is_withheld_without_the_statement_finding():
    """No statement in the packet, nothing to read: the existing finding for
    the unanswered request covers it, and this one stays quiet."""
    request = AssetEntry(assetOwner="Jorge Medina", accountType="Savings", sourceName="Chase",
                         verificationStatus="verified", sourcePages=[30],
                         verificationOfAsset=VerificationOfAsset(dateReceived=None, currentBalance=None))
    warnings: list[str] = []
    findings = []
    records = build_asset_records(SimpleNamespace(assets=AssetExtraction(assetInformation=[request])),
                                  _members(), _settings(), warnings, findings)
    assert records == [] and findings == [] and any("not sent as an asset record" in w for w in warnings)


def test_a_statement_with_a_balance_is_sent_and_raises_nothing():
    asset = AssetEntry(assetOwner="Jorge Medina", accountType="Checking", sourceName="Chase",
                       currentBalance="1533.72", verificationStatus="verified", sourcePages=[11],
                       bankStatment=[BankStatementEntry(statementDate="2026-12-08", balance="1533.72")])
    findings = []
    records = build_asset_records(SimpleNamespace(assets=AssetExtraction(assetInformation=[asset])),
                                  _members(), _settings(), [], findings)
    assert len(records) == 1 and records[0]["bank_statements"][0]["balance"] == "1533.72" and findings == []


def test_the_asset_builder_still_works_without_a_findings_list():
    asset = AssetEntry(assetOwner="Jorge Medina", accountType="Checking", sourceName="Chase",
                       verificationStatus="verified", sourcePages=[11],
                       bankStatment=[BankStatementEntry(statementDate="2026-12-08", balance=None)])
    records = build_asset_records(SimpleNamespace(assets=AssetExtraction(assetInformation=[asset])),
                                  _members(), _settings(), [])
    assert records == []
