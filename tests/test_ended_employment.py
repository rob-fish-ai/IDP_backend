"""A job that ended before the certification is reported, not counted.

A Work Number record marked inactive or "historical only" still prints the
pay rate and hours of the job (Diamond Resorts, terminated 12/31/2021, $14
hourly, 98 hours a period). Sent as an income record it is annualised into
the household's income on Cartograph's side. The engine reports it as a
finding instead, and sends nothing for it.
"""

from datetime import date
from types import SimpleNamespace

from app.core.config import Settings
from app.schemas.extraction import (
    CertificationInfo, HouseholdDemographics, HouseholdMember, IncomeExtraction, PayStubEntry,
    SourceIncome, VerificationIncomeEntry,
)
from app.services.cartograph.adapter import _employment_status, build_household_members, build_income_records
from app.services.income_calculator import calculate_all_methods, ended_employment_note


def _work_number(status="Terminated", ended="2021-12-31", source="Diamond Resorts Holdings, LLC", **kw):
    return VerificationIncomeEntry(
        memberName="Ethan Kindred", sourceName=source, incomeType="Non-Federal Wage",
        type_of_VOI="Work Number", rateOfPay="14.00", rateUnit="hourly", hoursPerPayPeriod="98",
        frequencyOfPay="bi-weekly", hireDate="2021-05-11", employmentStatus=status, terminationDate=ended,
        verificationStatus="verified", sourcePages=[38], **kw,
    )


def _stub(pay_date):
    return PayStubEntry(memberName="Ethan Kindred", sourceName="Diamond Resorts Holdings, LLC",
                        payDate=pay_date, grossPay="1489.04", payInterval="bi-weekly")


def test_a_termination_date_before_the_effective_date_makes_the_job_prior_employment():
    effective = date(2026, 1, 1)
    note = ended_employment_note(_work_number(), [], effective)
    assert note and "ended 2021-12-31" in note and "2026-01-01" in note and "not current income" in note
    # "Inactive" is the Work Number's word for it; the date alone is the evidence.
    assert ended_employment_note(_work_number(status="Inactive Transferred"), [], effective)
    assert ended_employment_note(_work_number(status=None), [], effective)


def test_a_job_still_running_at_the_effective_date_or_contradicted_stays_current():
    effective = date(2026, 1, 1)
    assert ended_employment_note(_work_number(ended="2026-03-15"), [], effective) is None
    assert ended_employment_note(_work_number(ended=None), [], effective) is None
    assert ended_employment_note(_work_number(ended="not a date"), [], effective) is None
    # A pay stub after the termination date, or an "Active" status beside it, contradicts the date.
    assert ended_employment_note(_work_number(), [_stub("2022-02-04")], effective) is None
    assert ended_employment_note(_work_number(status="Active"), [], effective) is None
    assert ended_employment_note(_work_number(), [], None) is None
    assert ended_employment_note(None, [], effective) is None


def test_the_calculator_marks_the_ended_job_historical_so_the_audit_reports_it():
    rows = calculate_all_methods(_work_number(), [_stub("2021-12-17"), _stub("2021-12-03")], "HUD", date(2026, 1, 1))
    primary = [r for r in rows if r.annualIncome and not (r.details or "").startswith("[audit]")]
    assert primary and primary[0].details.startswith("[historical] employment ended 2021-12-31")
    rows = calculate_all_methods(_work_number(ended="2026-06-30"), [], "HUD", date(2026, 1, 1))
    assert all(not (r.details or "").startswith("[historical]") for r in rows)


def test_the_ended_job_is_not_sent_as_an_income_record_and_a_current_one_is():
    hh = HouseholdDemographics(houseHold=[HouseholdMember(FirstName="Ethan", LastName="Kindred", DOB="1999-12-26", head="H", relationship="Head")])
    ex = SimpleNamespace(
        household_demographics=hh, certification_info=CertificationInfo(effectiveDate="2026-01-01"),
        income=IncomeExtraction(sourceIncome=SourceIncome(
            payStub=[_stub("2021-12-17")],
            verificationIncome=[_work_number(status="Inactive Transferred"),
                                _work_number(status="Active", ended=None, source="Hilton Grand Vacations")])),
        income_calculations=[],
    )
    warnings: list[str] = []
    members = build_household_members(ex, warnings)
    records = build_income_records(ex, members, Settings(cartograph_income_types=["wages_and_salaries"]), warnings)
    assert [r["source_name"] for r in records] == ["Hilton Grand Vacations"]
    assert records[0]["employment_status"] == "Active"
    assert any("Diamond Resorts" in w and "ended 2021-12-31" in w and "not sent as an income record" in w for w in warnings)


def test_employment_status_is_sent_in_cartographs_three_words():
    assert _employment_status("Inactive Transferred", [], "x") == "Terminated"
    assert _employment_status("Terminated", [], "x") == "Terminated"
    assert _employment_status("Active", [], "x") == "Active"
    assert _employment_status("Presently employed", [], "x") == "Active"
    assert _employment_status("On Leave", [], "x") == "On Leave"
    warnings: list[str] = []
    assert _employment_status("Flagged — disclosed on questionnaire but no VOI found", warnings, "x") is None
    assert warnings and "prose" in warnings[0]
    assert _employment_status(None, [], "x") is None
