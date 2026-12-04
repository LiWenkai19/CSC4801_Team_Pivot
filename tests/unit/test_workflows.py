"""候选/雇主业务单测；会话替身不模拟数据库并发保证。"""

from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.candidate import router, service as candidate
from app.candidate.schema import ProfileUpdate
from app.employer import service as employer
from app.employer.model import (
    Application,
    ApplicationStatus,
    Booking,
    InterviewSlot,
    Job,
    JobSkill,
)
from app.employer.schema import (
    ApplicationStatusUpdate,
    CompanyUpdate,
    JobCreate,
    JobUpdate,
)
from app.users.model import CandidateProfile, EmployerProfile
from app.users.schema import CandidateProfileCreate, EmployerProfileCreate


ISSUE33_SKILL_SCHEMAS = [
    (CandidateProfileCreate, {"display_name": "Candidate"}, "skills"),
    (ProfileUpdate, {"version": 1}, "skills"),
    (JobCreate, {"title": "Job", "description": "Description"}, "required_skills"),
    (JobUpdate, {"version": 1}, "required_skills"),
]


@pytest.mark.parametrize("schema,payload,field", ISSUE33_SKILL_SCHEMAS)
@pytest.mark.parametrize("value", [
    "a" * 257,
    "界" * 257,
    "🙂" * 257,
    "İ" * 129,
    "valid" * 2000,
], ids=["ascii-over-boundary", "cjk-over-boundary", "emoji-over-boundary",
        "lowercase-expands-over-boundary", "reported-length"])
def test_issue33_oversized_skills_are_rejected_at_every_write_schema(schema, payload, field, value):
    data = {**payload, field: ["python", value]}
    with pytest.raises(ValidationError) as caught:
        schema.model_validate(data)
    assert caught.value.errors()[0]["loc"] == (field, 1)
    assert "256" in caught.value.errors()[0]["msg"]
    assert data[field] == ["python", value]


@pytest.mark.parametrize("schema,payload,field", ISSUE33_SKILL_SCHEMAS)
@pytest.mark.parametrize("value", [
    "a" * 255, "a" * 256, "界" * 256, "🙂" * 256,
    "İ" * 128, " \t" + "A" * 256 + "\n ", " " * 1000, "",
], ids=["below-boundary", "at-boundary", "cjk-boundary", "emoji-boundary",
        "lowercase-expansion-boundary", "padded-boundary", "blank", "empty"])
def test_issue33_supported_skills_preserve_normalization_inputs(schema, payload, field, value):
    # Existing services retain responsibility for normalization and empty removal.
    supplied = [" PYTHON ", value, "python"]
    assert getattr(schema.model_validate({**payload, field: supplied}), field) == supplied


def test_issue33_skill_limit_does_not_limit_resume_or_descriptions():
    text = "界🙂" * 5000
    assert CandidateProfileCreate(display_name="Candidate", resume_text=text).resume_text == text
    assert ProfileUpdate(version=1, resume_text=text).resume_text == text
    assert EmployerProfileCreate(company_name="Company", company_description=text).company_description == text
    assert CompanyUpdate(version=1, company_description=text).company_description == text
    assert JobCreate(title="Job", description=text).description == text
    assert JobUpdate(version=1, description=text).description == text


@pytest.mark.parametrize("field,value,location", [
    ("display_name", "\x00Leading", ("display_name",)),
    ("display_name", "Trailing\x00", ("display_name",)),
    ("resume_text", "\x00", ("resume_text",)),
    ("resume_text", " text\x00 ", ("resume_text",)),
    ("skills", ["\x00python", "sql"], ("skills", 0)),
    ("skills", ["python", "sql\x00"], ("skills", 1)),
])
def test_nul_at_text_and_list_boundaries_is_rejected_without_mutating_input(field, value, location):
    payload = {"display_name": "Valid owner", field: value}
    with pytest.raises(ValidationError) as caught:
        CandidateProfileCreate.model_validate(payload)
    assert caught.value.errors()[0]["loc"] == location
    assert "NUL" in caught.value.errors()[0]["msg"]
    assert payload[field] == value


def test_other_controls_and_literal_nul_escape_remain_valid_text():
    text = "Résumé 中文 🙂\nsecond\tline \\u0000 \x01"
    profile = CandidateProfileCreate(display_name="  Owner  ", resume_text=text)
    assert profile.display_name == "Owner"
    assert profile.resume_text == text


@pytest.mark.parametrize("schema,payload,field", [
    (CandidateProfileCreate, {"display_name": "Name"}, "display_name"),
    (CandidateProfileCreate, {"display_name": "Name"}, "resume_text"),
    (CandidateProfileCreate, {"display_name": "Name"}, "skills"),
    (EmployerProfileCreate, {"company_name": "Company"}, "company_name"),
    (EmployerProfileCreate, {"company_name": "Company"}, "company_description"),
    (ProfileUpdate, {"version": 1}, "display_name"),
    (ProfileUpdate, {"version": 1}, "resume_text"),
    (ProfileUpdate, {"version": 1}, "skills"),
    (CompanyUpdate, {"version": 1}, "company_name"),
    (CompanyUpdate, {"version": 1}, "company_description"),
    (JobCreate, {"title": "Job", "description": "Description"}, "title"),
    (JobCreate, {"title": "Job", "description": "Description"}, "description"),
    (JobCreate, {"title": "Job", "description": "Description"}, "required_skills"),
    (JobUpdate, {"version": 1}, "title"),
    (JobUpdate, {"version": 1}, "description"),
    (JobUpdate, {"version": 1}, "required_skills"),
])
@pytest.mark.parametrize("bad", [False, True], ids=["unicode-and-literal-escape", "actual-nul"])
def test_persisted_text_distinguishes_nul_from_unicode_and_literal_escape(schema, payload, field, bad):
    value = "prefix\x00suffix" if bad else "Résumé 中文 🙂\n\\u0000"
    supplied = ["python", value] if field in {"skills", "required_skills"} else value
    data = {**payload, field: supplied}
    if bad:
        with pytest.raises(ValidationError) as caught:
            schema.model_validate(data)
        assert caught.value.errors()[0]["loc"][0] == field
    else:
        assert getattr(schema.model_validate(data), field) == supplied


ISSUE25_TEXT_FIELDS = [
    (CandidateProfileCreate, {"display_name": "Name"}, "display_name"),
    (CandidateProfileCreate, {"display_name": "Name"}, "resume_text"),
    (CandidateProfileCreate, {"display_name": "Name"}, "skills"),
    (EmployerProfileCreate, {"company_name": "Company"}, "company_name"),
    (EmployerProfileCreate, {"company_name": "Company"}, "company_description"),
    (ProfileUpdate, {"version": 1}, "display_name"),
    (ProfileUpdate, {"version": 1}, "resume_text"),
    (ProfileUpdate, {"version": 1}, "skills"),
    (CompanyUpdate, {"version": 1}, "company_name"),
    (CompanyUpdate, {"version": 1}, "company_description"),
    (JobCreate, {"title": "Job", "description": "Description"}, "title"),
    (JobCreate, {"title": "Job", "description": "Description"}, "description"),
    (JobCreate, {"title": "Job", "description": "Description"}, "required_skills"),
    (JobUpdate, {"version": 1}, "title"),
    (JobUpdate, {"version": 1}, "description"),
    (JobUpdate, {"version": 1}, "required_skills"),
]


@pytest.mark.parametrize("schema,payload,field", ISSUE25_TEXT_FIELDS)
@pytest.mark.parametrize("bad", ["\ud800", "\udbff", "\udc00", "\udfff"],
                         ids=["high-start", "high-end", "low-start", "low-end"])
def test_issue25_text_rejects_surrogate_boundaries(schema, payload, field, bad):
    value = "prefix" + bad + "suffix"
    supplied = ["python", value] if field in {"skills", "required_skills"} else value
    data = {**payload, field: supplied}
    with pytest.raises(ValidationError) as caught:
        schema.model_validate(data)
    assert caught.value.errors()[0]["loc"][0] == field
    assert data[field] == supplied


@pytest.mark.parametrize("schema,payload,field", ISSUE25_TEXT_FIELDS)
@pytest.mark.parametrize("value", [
    "Résumé 中文 🙂\nLine\tend",
    r"literal \ud800 and \udfff",
    "scalar boundaries \ud7ff \ue000 \U0010ffff",
    "control \x01\r\nend",
])
def test_issue25_valid_unicode_and_literal_escapes_keep_their_values(schema, payload, field, value):
    supplied = ["python", value] if field in {"skills", "required_skills"} else value
    assert getattr(schema.model_validate({**payload, field: supplied}), field) == supplied


def test_fp_can_1_profile_read_and_partial_replace(db, actors, result):
    profile = CandidateProfile(
        user_id=actors[0].id, display_name="Original", resume_text="Old resume"
    )
    db.get.return_value = profile
    db.exec.return_value = result(rows=["python"])
    initial = candidate.get_my_profile(db, actors[0])
    assert initial.resume_text == "Old resume" and initial.skills == ["python"]
    db.exec.side_effect = [result(first=profile), result(rows=["python"])]
    changed = candidate.update_my_profile(
        db, actors[0], ProfileUpdate(version=1, resume_text="New\nRésumé 中文")
    )
    assert (
        changed.resume_text == "New\nRésumé 中文" and changed.display_name == "Original"
    )
    assert changed.skills == ["python"]
    assert initial.version == 1 and changed.version == 2
    db.commit.assert_called_once()


def test_fp_can_1_skill_replace_normalizes_input(db, actors, result):
    profile = CandidateProfile(user_id=actors[0].id, display_name="Original")
    db.get.return_value = profile
    db.exec.side_effect = [result(first=profile), result(rows=["python", "sql"])]
    candidate.update_my_profile(
        db, actors[0], ProfileUpdate(version=1, skills=[" SQL ", "python", "PYTHON", ""])
    )
    added = [call.args[0] for call in db.add.call_args_list]
    assert sorted(row.name for row in added if hasattr(row, "name")) == [
        "python",
        "sql",
    ]
    assert db.execute.call_args.args[0].table.name == "candidate_skill"


@pytest.mark.parametrize(
    "payload",
    [
        {"display_name": " "},
        {"skills": None},
        {"resume_text": None},
        {"user_id": str(uuid4())},
    ],
)
def test_fp_can_1_invalid_profile_update(payload):
    with pytest.raises(ValidationError):
        ProfileUpdate(version=1, **payload)


def test_fp_sec_1_other_candidate_cannot_read_resume(db, actors):
    with pytest.raises(candidate.ForbiddenError):
        candidate.read_profile(db, actors[0], uuid4())
    db.get.assert_not_called()
    db.exec.assert_not_called()


def test_fp_can_1_course_resume_privacy_includes_related_employer(db, actors, result):
    """课程 FP-CAN-1：简历私有，有投递关系的雇主直接读取也必须 403。"""
    owner_id = uuid4()
    db.exec.side_effect = [result(first=uuid4()), result(rows=["python"])]
    db.get.return_value = CandidateProfile(
        user_id=owner_id, display_name="Owner", resume_text="Private"
    )
    with pytest.raises(candidate.ForbiddenError):
        candidate.read_profile(db, actors[1], owner_id)


@pytest.mark.parametrize("exists", [False, True])
def test_fp_can_3_pending_duplicate_and_application_owner(
    db, actors, result, monkeypatch, exists
):
    profile = CandidateProfile(user_id=actors[0].id, display_name="Owner")
    job = Job(employer_id=actors[1].id, title="Job", description="Description")
    db.get.return_value = profile
    db.exec.side_effect = [result(first=job), result(first=uuid4() if exists else None)]
    monkeypatch.setattr(candidate, "_applications_public", lambda session, rows: rows)
    if exists:
        with pytest.raises(candidate.ConflictError, match="Already applied"):
            candidate.apply(db, actors[0], job.id)
        db.add.assert_not_called()
        db.commit.assert_not_called()
        db.rollback.assert_called_once()
    else:
        saved = candidate.apply(db, actors[0], job.id)
        assert saved.candidate_id == actors[0].id and saved.job_id == job.id
        assert saved.status == ApplicationStatus.Pending
        db.add.assert_called_once_with(saved)
        db.commit.assert_called_once()
        db.refresh.assert_called_once_with(saved)
        from unittest.mock import call

        db.assert_has_calls([call.add(saved), call.commit(), call.refresh(saved)])


def test_fp_sec_1_other_candidate_cannot_read_application(db, actors, result):
    foreign = Application(candidate_id=uuid4(), job_id=uuid4())
    db.exec.return_value = result(first=foreign)
    with pytest.raises(candidate.ForbiddenError):
        candidate.get_application(db, actors[0], foreign.id)
    db.commit.assert_not_called()


def test_fp_can_3_owned_application_read_and_list_are_scoped(
    db, actors, result, monkeypatch
):
    row = Application(candidate_id=actors[0].id, job_id=uuid4())
    db.exec.return_value = result(first=row, rows=[row])
    monkeypatch.setattr(candidate, "_applications_public", lambda session, rows: rows)
    assert candidate.get_application(db, actors[0], row.id) is row
    assert candidate.list_applications(db, actors[0]) == [row]
    query = db.exec.call_args.args[0].compile()
    assert actors[0].id in query.params.values()
    db.commit.assert_not_called()


@pytest.mark.parametrize("operation", ["list", "get"])
@pytest.mark.parametrize("status", list(ApplicationStatus))
def test_issue68_candidate_application_views_preserve_all_statuses(
    db, actors, result, operation, status
):
    application = Application(candidate_id=actors[0].id, job_id=uuid4(), status=status,
                              version=3)
    db.exec.side_effect = [
        result(first=application, rows=[application]),
        result(rows=[(application.job_id, "Applied job", "Employer")]),
        result(rows=[]),
    ]
    if operation == "list":
        views = candidate.list_applications(db, actors[0])
        assert len(views) == 1
        view = views[0]
    else:
        view = candidate.get_application(db, actors[0], application.id)
    assert view.status == status
    assert view.application_id == application.id and view.version == 3
    assert view.job_id == application.job_id and view.job_title == "Applied job"
    assert view.company_name == "Employer" and view.created_at == application.created_at
    assert view.booking is None
    db.add.assert_not_called()
    db.commit.assert_not_called()


@pytest.mark.parametrize("status,skills,expected_skills,score,booked", [
    (ApplicationStatus.Pending, [], [], 0, False),
    (ApplicationStatus.Accepted, ["rust", "rust"], ["rust"], 0, True),
    (ApplicationStatus.Rejected, ["sql"], ["sql"], 50, False),
    (ApplicationStatus.Interviewing, ["sql", "python", "sql"], ["python", "sql"], 100, True),
])
def test_fp_can_3_booking_is_visible_in_both_role_serializers(
    db, actors, result, status, skills, expected_skills, score, booked
):
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace

    job = Job(employer_id=actors[1].id, title="Job", description="Details")
    application = Application(
        candidate_id=actors[0].id, job_id=job.id, status=status, version=5
    )
    start = datetime(2030, 5, 2, tzinfo=timezone.utc)
    slot = InterviewSlot(
        employer_id=actors[1].id, starts_at=start, ends_at=start + timedelta(minutes=30)
    )
    booking = Booking(application_id=application.id, slot_id=slot.id)
    db.exec.side_effect = [
        result(first=application),
        result(rows=[(application.job_id, "Job", "Company")]),
        result(
            rows=[(application.id, booking.id, slot.id, slot.starts_at, slot.ends_at)]
            if booked else []
        ),
    ]
    view = candidate.get_application(db, actors[0], application.id)
    assert view.job_title == "Job" and view.company_name == "Company"
    assert view.status == status and view.version == 5
    db.exec.side_effect = None
    db.get.return_value = job
    db.exec.return_value = result(rows=[SimpleNamespace(
        application_id=application.id, version=application.version,
        candidate_id=application.candidate_id, display_name="Candidate",
        email=actors[0].email, status=status, skill=skill, required_skill=required,
        booking_id=booking.id if booked else None, slot_id=slot.id if booked else None,
        starts_at=start if booked else None, ends_at=slot.ends_at if booked else None,
    ) for skill in skills or [None] for required in ["python", "sql"]])
    rows = employer.list_job_applicants(db, actors[1], job.id)
    assert len(rows) == 1
    employer_view = rows[0]
    assert employer_view.application_id == application.id and employer_view.version == 5
    assert employer_view.candidate_id == actors[0].id
    assert employer_view.display_name == "Candidate" and employer_view.email == actors[0].email
    assert employer_view.status == status and employer_view.skills == expected_skills
    assert employer_view.match_score == score
    if booked:
        for record in [view.booking, employer_view.booking]:
            assert record is not None
            assert record.booking_id == booking.id and record.slot_id == slot.id
            assert record.starts_at == start and record.ends_at == slot.ends_at
    else:
        assert view.booking is None and employer_view.booking is None
    db.add.assert_not_called()
    db.commit.assert_not_called()


def test_fp_emp_1_company_profile(db, actors, result):
    profile = EmployerProfile(
        user_id=actors[1].id, company_name="Company", company_description="Before"
    )
    db.get.return_value = profile
    assert employer.get_my_company(db, actors[1]).company_name == "Company"
    db.exec.return_value = result(first=profile)
    saved = employer.update_my_company(
        db, actors[1], CompanyUpdate(version=1, company_description="After")
    )
    assert saved.company_name == "Company" and saved.company_description == "After"
    db.commit.assert_called_once()


def test_fp_emp_1_missing_company_and_wrong_role(db, actors):
    from app.users.service import EmployerRoleRequiredError

    with pytest.raises(employer.CompanyNotFoundError):
        employer.get_my_company(db, actors[1])
    with pytest.raises(EmployerRoleRequiredError):
        employer.update_my_company(db, actors[0], CompanyUpdate(version=1, company_name="Other"))
    db.commit.assert_not_called()


def test_fp_emp_2_job_create_read_and_replace(db, actors, result):
    profile = EmployerProfile(user_id=actors[1].id, company_name="Company")
    db.get.return_value = profile
    db.exec.return_value = result(rows=["python", "sql"])
    saved = employer.create_job(
        db,
        actors[1],
        JobCreate(
            title="Job",
            description="Details",
            required_skills=[" SQL ", "Python", "sql"],
        ),
    )
    jobs = [c.args[0] for c in db.add.call_args_list if isinstance(c.args[0], Job)]
    skills = [
        c.args[0].name for c in db.add.call_args_list if isinstance(c.args[0], JobSkill)
    ]
    assert len(jobs) == 1 and sorted(skills) == ["python", "sql"]
    assert saved.title == "Job" and saved.company_name == "Company"
    job = jobs[0]
    db.get.side_effect = lambda model, ident: job if model is Job else profile
    db.reset_mock()
    db.exec.side_effect = [result(first=job), result(rows=[])]
    changed = employer.update_job(
        db, actors[1], job.id, JobUpdate(version=1, title="Updated", required_skills=[])
    )
    assert changed.title == "Updated" and changed.description == "Details"
    assert not any(isinstance(c.args[0], JobSkill) for c in db.add.call_args_list)
    assert db.execute.call_args.args[0].table.name == "job_skill"
    assert saved.version == 1 and changed.version == 2
    db.exec.side_effect = None
    assert employer.get_my_job(db, actors[1], job.id).id == job.id


@pytest.mark.parametrize("operation", ["get", "update", "applicants"])
def test_issue64_deleted_owned_job_is_not_found(db, actors, result, operation):
    job = Job(employer_id=actors[1].id, title="Deleted", description="Details",
              is_deleted=True)
    profile = EmployerProfile(user_id=actors[1].id, company_name="Company")
    db.get.side_effect = lambda model, ident: job if model is Job else profile
    db.exec.return_value = result(first=job, rows=[])
    action = {
        "get": lambda: employer.get_my_job(db, actors[1], job.id),
        "update": lambda: employer.update_job(
            db, actors[1], job.id, JobUpdate(version=1, title="Resurrected")
        ),
        "applicants": lambda: employer.list_job_applicants(db, actors[1], job.id),
    }[operation]
    with pytest.raises(employer.JobNotFoundError, match="Job not found"):
        action()
    assert job.title == "Deleted" and job.version == 1 and job.is_deleted
    db.add.assert_not_called()
    db.commit.assert_not_called()


@pytest.mark.parametrize("supplied,expected", [
    ([" Go ", "SQL", "go", " "], ["go", "sql"]),
    (["Python", " python ", "Rust"], ["python", "rust"]),
    ([], []),
])
def test_issue65_job_edit_normalizes_persisted_skills(db, actors, result, supplied, expected):
    job = Job(employer_id=actors[1].id, title="Job", description="Details")
    db.get.return_value = EmployerProfile(user_id=actors[1].id, company_name="Company")
    db.exec.side_effect = [result(first=job), result(rows=expected)]
    saved = employer.update_job(
        db, actors[1], job.id, JobUpdate(version=1, required_skills=supplied)
    )
    inserted = [call.args[0] for call in db.add.call_args_list
                if isinstance(call.args[0], JobSkill)]
    assert sorted(skill.name for skill in inserted) == expected
    assert all(skill.job_id == job.id for skill in inserted)
    assert saved.required_skills == expected and saved.version == 2
    assert db.execute.call_args.args[0].table.name == "job_skill"
    db.commit.assert_called_once()


@pytest.mark.parametrize("field", ["title", "description"])
def test_fp_emp_2_nonempty_fields_are_validated(field):
    payload = dict(title="Job", description="Details", required_skills=[])
    payload[field] = " "
    with pytest.raises(ValidationError):
        JobCreate(**payload)


@pytest.mark.parametrize(
    "has_application,has_slot",
    [(False, False), (True, False), (False, True), (True, True)],
)
def test_fp_emp_2_job_validation_and_deletion(
    db, actors, result, has_application, has_slot
):
    job = Job(employer_id=actors[1].id, title="Job", description="Details")
    db.exec.side_effect = [
        result(first=job),
        result(first=uuid4() if has_application else None),
        result(first=uuid4() if has_slot else None),
    ]
    if has_application or has_slot:
        with pytest.raises(employer.JobHasDependentsError):
            employer.delete_job(db, actors[1], job.id)
        assert not job.is_deleted
        db.commit.assert_not_called()
        db.rollback.assert_called_once()
    else:
        employer.delete_job(db, actors[1], job.id)
        assert job.is_deleted
        db.commit.assert_called_once()


@pytest.mark.parametrize("operation", ["get", "update", "delete", "applicants"])
def test_fp_sec_1_foreign_employer_cannot_manage_job(db, actors, result, operation):
    job = Job(employer_id=uuid4(), title="Foreign", description="Details")
    db.get.return_value = job
    db.exec.return_value = result(first=job)
    action = {
        "get": lambda: employer.get_my_job(db, actors[1], job.id),
        "update": lambda: employer.update_job(
            db, actors[1], job.id, JobUpdate(version=1, title="Changed")
        ),
        "delete": lambda: employer.delete_job(db, actors[1], job.id),
        "applicants": lambda: employer.list_job_applicants(db, actors[1], job.id),
    }[operation]
    with pytest.raises(employer.JobForbiddenError):
        action()
    assert job.title == "Foreign" and not job.is_deleted
    db.commit.assert_not_called()


@pytest.mark.parametrize("status", list(ApplicationStatus))
def test_fp_emp_3_applicant_status_and_booking_preservation(db, actors, result, status):
    row = Application(candidate_id=uuid4(), job_id=uuid4())
    job = Job(
        id=row.job_id, employer_id=actors[1].id, title="Job", description="Details"
    )
    db.exec.return_value = result(first=row)
    db.get.return_value = job
    saved = employer.change_application_status(
        db, actors[1], row.id, ApplicationStatusUpdate(version=1, status=status)
    )
    assert saved.status == status and saved.candidate_id == row.candidate_id
    db.delete.assert_not_called()
    db.add.assert_called_once_with(row)
    assert saved.version == 2 and row.version == 2
    db.execute.assert_not_called()
    assert db.exec.call_count == 1
    db.commit.assert_called_once()


def test_fp_emp_3_other_employer_and_candidate_cannot_change_status(db, actors, result):
    from app.users.service import EmployerRoleRequiredError

    row = Application(candidate_id=uuid4(), job_id=uuid4())
    db.exec.return_value = result(first=row)
    db.get.return_value = Job(
        id=row.job_id, employer_id=uuid4(), title="Foreign", description="Details"
    )
    for user, error in [
        (actors[1], employer.JobForbiddenError),
        (actors[0], EmployerRoleRequiredError),
    ]:
        with pytest.raises(error):
            employer.change_application_status(
                db, user, row.id, ApplicationStatusUpdate(version=1, status="Accepted")
            )
    assert row.status == ApplicationStatus.Pending
    db.commit.assert_not_called()


def test_fp_emp_3_invalid_status_is_rejected():
    with pytest.raises(ValidationError):
        ApplicationStatusUpdate(version=1, status="Unknown")


def test_fp_auth_3_missing_object_becomes_404(db, actors):
    with pytest.raises(HTTPException) as caught:
        router.execute(candidate.get_my_profile, db, actors[0])
    assert caught.value.status_code == 404


def test_fp_emp_2_company_required_and_missing_job(db, actors):
    with pytest.raises(employer.CompanyRequiredError):
        employer.create_job(
            db,
            actors[1],
            JobCreate(title="Job", description="Details", required_skills=[]),
        )
    with pytest.raises(employer.JobNotFoundError):
        employer.get_my_job(db, actors[1], uuid4())
    db.add.assert_not_called()
    db.commit.assert_not_called()
