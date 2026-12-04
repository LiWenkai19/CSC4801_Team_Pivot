"""FP-MATCH-1及FP-CAN-2：实际评分与两端排序的独立预期。"""

from uuid import UUID

import pytest

from app.candidate import service as candidate
from app.employer import service as employer
from app.employer.matching import match_score
from app.employer.model import Application, ApplicationStatus, Job
from app.users.model import CandidateProfile, Role, User


@pytest.mark.parametrize(
    "skills,required,expected",
    [
        (["Python", "SQL"], ["Python", "SQL"], 100),
        (["Python"], ["Python", "SQL"], 50),
        (["Rust"], ["Python", "SQL"], 0),
        (["anything"], [], 100),
        (["a", "b"], ["a", "b", "c"], 66),
    ],
)
def test_fp_match_1_examples_normalization_and_floor(skills, required, expected):
    assert match_score(skills, required) == expected
    assert (
        match_score([" " + s.upper() + " " for s in skills] + skills + [""], required)
        == expected
    )


def test_fp_can_2_recommendations_preserve_fields_and_rank_all_jobs(db, actors, result):
    jobs = [
        Job(
            id=UUID(int=i),
            employer_id=actors[1].id,
            title=title,
            description="Description",
        )
        for i, title in [(3, "Zulu"), (2, "alpha"), (1, "Alpha"), (4, "Zero")]
    ]
    db.exec.side_effect = [
        result(rows=[(job, "Company", f"Intro {job.id}", False) for job in jobs]),
        result(rows=[(actors[0].id, "python")]),
        result(rows=[(j.id, "rust" if j.id.int == 4 else "python") for j in jobs]),
    ]
    rows = candidate.list_jobs(db, actors[0])
    assert [row.id.int for row in rows] == [1, 2, 3, 4]
    assert [row.match_score for row in rows] == [100, 100, 100, 0]
    assert all(
        row.company_name == "Company" and row.description == "Description"
        for row in rows
    )
    assert rows[-1].required_skills == ["rust"]
    assert all(row.company_description == f"Intro {row.id}" for row in rows)
    from sqlalchemy.dialects import postgresql

    query = db.exec.call_args_list[0].args[0].compile(dialect=postgresql.dialect())
    assert "is_deleted IS false" in str(query)


@pytest.mark.parametrize(
    "names,expected",
    [
        (("Alice", "alice", "zoe"), [1, 2, 3]),
        (("alice", "Bob", "zoe"), [1, 2, 3]),
        (("bob", "ALICE", "Alice"), [2, 3, 1]),
        (("same", "SAME", "Same"), [1, 2, 3]),
    ],
)
def test_fp_match_1_employer_ties_use_name_then_stable_id(
    db, actors, result, names, expected
):
    from types import SimpleNamespace

    job = Job(employer_id=actors[1].id, title="Job", description="Description")
    profiles = {
        UUID(int=i): CandidateProfile(user_id=UUID(int=i), display_name=name)
        for i, name in reversed(list(enumerate(names, 1)))
    }
    accounts = {
        candidate_id: User(
            id=candidate_id,
            email=f"candidate-{candidate_id.int}@example.com",
            hashed_password="synthetic",
            role=Role.Candidate,
        )
        for candidate_id in profiles
    }
    applications = [Application(candidate_id=i, job_id=job.id) for i in profiles]
    records = {Job: {job.id: job}, CandidateProfile: profiles, User: accounts}
    db.get.side_effect = lambda model, ident: records[model].get(ident)
    db.exec.return_value = result(rows=[
        SimpleNamespace(
            application_id=application.id, version=application.version,
            candidate_id=application.candidate_id,
            display_name=profiles[application.candidate_id].display_name,
            email=accounts[application.candidate_id].email, status=application.status,
            skill="python", required_skill="python", booking_id=None, slot_id=None,
            starts_at=None, ends_at=None,
        ) for application in applications
    ])
    rows = employer.list_job_applicants(db, actors[1], job.id)
    assert [row.candidate_id.int for row in rows] == expected
    assert all(row.email == accounts[row.candidate_id].email for row in rows)
    assert all(
        row.match_score == 100 and row.status == ApplicationStatus.Pending
        for row in rows
    )


def test_issue63_employer_applicants_rank_distinct_scores_descending(db, actors, result):
    from types import SimpleNamespace

    job = Job(employer_id=actors[1].id, title="Job", description="Details")
    db.get.return_value = job
    records = []
    for ident, name, skills in [(1, "Alpha", ["python"]), (2, "Beta", ["rust"]),
                                 (3, "Zulu", ["python", "sql"])]:
        application = Application(candidate_id=UUID(int=ident), job_id=job.id)
        for skill in skills:
            for required in ["python", "sql"]:
                records.append(SimpleNamespace(
                    application_id=application.id, version=application.version,
                    candidate_id=application.candidate_id, display_name=name,
                    email=f"candidate-{ident}@example.com", status=application.status,
                    skill=skill, required_skill=required, booking_id=None, slot_id=None,
                    starts_at=None, ends_at=None,
                ))
    db.exec.return_value = result(rows=records)
    rows = employer.list_job_applicants(db, actors[1], job.id)
    assert [(row.candidate_id.int, row.match_score) for row in rows] == [
        (3, 100), (1, 50), (2, 0)
    ]


def test_fp_can_2_empty_jobs_and_missing_profile(db, actors, result):
    db.exec.side_effect = [result(), result(rows=[(actors[0].id, None)])]
    assert candidate.list_jobs(db, actors[0]) == []
    db.exec.side_effect = [result(), result()]
    with pytest.raises(candidate.NotFoundError, match="profile"):
        candidate.list_jobs(db, actors[0])
