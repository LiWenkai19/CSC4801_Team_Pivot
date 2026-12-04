"""候选人业务规则；权限、查询与事务集中于此，HTTP 转换留在 router。"""

import uuid
from datetime import timedelta

from sqlalchemy import delete, or_
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlmodel import Session, select
from app.db.session import consistent_read

from app.candidate.schema import (
    ApplicationPublic,
    BookingPublic,
    ProfileUpdate,
    RecommendedJob,
    SlotPublic,
)
from app.employer.matching import match_score
from app.employer.model import (
    Application,
    ApplicationStatus,
    Booking,
    InterviewSlot,
    Job,
    JobSkill,
)
from app.users.model import (
    CandidateProfile,
    CandidateSkill,
    EmployerProfile,
    Role,
    User,
    utc_now,
)
from app.users.schema import CandidateProfilePublic
from app.users.service import CandidateRoleRequiredError, normalize_skills


class NotFoundError(ValueError):
    """请求的资源不存在。"""


class ForbiddenError(ValueError):
    """当前身份不能访问该资源。"""


class ConflictError(ValueError):
    """操作与当前业务状态冲突。"""


def _require_candidate(user: User) -> None:
    """service 被直接调用时同样检查角色。"""
    if user.role != Role.Candidate:
        raise CandidateRoleRequiredError("Candidate role required")


def _profile(
    session: Session, candidate_id: uuid.UUID, lock: bool = False
) -> CandidateProfile:
    """资料存在才可访问；身份范围由调用方预先验证。"""
    if lock:
        profile = session.exec(
            select(CandidateProfile)
            .where(CandidateProfile.user_id == candidate_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).first()
    else:
        profile = session.get(CandidateProfile, candidate_id)
    if profile is None:
        raise NotFoundError("Candidate profile not found")
    return profile


def _profile_public(
    session: Session, profile: CandidateProfile
) -> CandidateProfilePublic:
    """显式选择公开给授权读取者的字段。"""
    skills = session.exec(
        select(CandidateSkill.name).where(
            CandidateSkill.candidate_id == profile.user_id
        )
    ).all()
    return CandidateProfilePublic(
        user_id=profile.user_id,
        display_name=profile.display_name,
        resume_text=profile.resume_text,
        skills=sorted(skills),
        version=profile.version,
    )


def get_my_profile(session: Session, user: User) -> CandidateProfilePublic:
    """读取本人的名称、简历及技能。"""
    _require_candidate(user)
    return _profile_public(session, _profile(session, user.id))


def read_profile(
    session: Session, user: User, candidate_id: uuid.UUID
) -> CandidateProfilePublic:
    """候选人资料仅本人可读；简历私有，任何雇主都不得直接访问。

    按课程 FP-CAN-1，简历始终仅本人可读；与雇主有投递关系也不授予权限。
    """
    if user.role == Role.Candidate:
        if user.id != candidate_id:
            raise ForbiddenError("Not the owner of this profile")
    elif user.role == Role.Employer:
        raise ForbiddenError("Employers cannot access candidate resumes directly")
    else:
        raise ForbiddenError("Profile access denied")
    return _profile_public(session, _profile(session, candidate_id))


def update_my_profile(
    session: Session, user: User, changes: ProfileUpdate
) -> CandidateProfilePublic:
    """持有父记录锁检查版本，再在一次事务中更新资料与技能。"""
    _require_candidate(user)
    try:
        profile = _profile(session, user.id, lock=True)
        if profile.version != changes.version:
            raise ConflictError("Resource version conflict")
        fields = changes.model_dump(exclude_unset=True, exclude={"version"})
        changed = bool(fields)
        if "skills" in fields:
            session.execute(
                delete(CandidateSkill).where(CandidateSkill.candidate_id == user.id)
            )
            for name in normalize_skills(fields.pop("skills")):
                session.add(CandidateSkill(candidate_id=user.id, name=name))
        for name, value in fields.items():
            setattr(profile, name, value)
        if changed:
            profile.version += 1
            session.add(profile)
            session.flush()
        response = _profile_public(session, profile)
        session.commit()
    except (ConflictError, NotFoundError, SQLAlchemyError):
        session.rollback()
        raise
    return response


def _active_job(session: Session, job_id: uuid.UUID, lock: bool = False) -> Job:
    """投递时锁住职位，与雇主删除操作串行化。"""
    statement = select(Job).where(Job.id == job_id)
    job = session.exec(statement.with_for_update() if lock else statement).first()
    if job is None or job.is_deleted:
        raise NotFoundError("Job not found")
    return job


def _recommended_jobs(
    session: Session, user: User, job_id: uuid.UUID | None = None
) -> list[RecommendedJob]:
    """三次批量查询组装推荐；指定 job_id 时只读取一个有效职位。"""
    applied = (
        select(Application.id)
        .where(Application.candidate_id == user.id, Application.job_id == Job.id)
        .exists()
    )
    statement = (
        select(Job, EmployerProfile.company_name, EmployerProfile.company_description, applied)
        .outerjoin(EmployerProfile, Job.employer_id == EmployerProfile.user_id)
        .where(Job.is_deleted.is_(False))
    )
    if job_id is not None:
        statement = statement.where(Job.id == job_id)
    jobs = session.exec(statement).all()
    if job_id is not None and not jobs:
        raise NotFoundError("Job not found")

    profile_skills = session.exec(
        select(CandidateProfile.user_id, CandidateSkill.name)
        .outerjoin(
            CandidateSkill, CandidateProfile.user_id == CandidateSkill.candidate_id
        )
        .where(CandidateProfile.user_id == user.id)
    ).all()
    if not profile_skills:
        raise NotFoundError("Candidate profile not found")
    if not jobs:
        return []
    candidate_skills = [name for _, name in profile_skills if name is not None]
    ids = [job.id for job, _, _, _ in jobs]
    skills: dict[uuid.UUID, list[str]] = {job_id: [] for job_id in ids}
    for job_id, name in session.exec(
        select(JobSkill.job_id, JobSkill.name).where(JobSkill.job_id.in_(ids))
    ):
        skills[job_id].append(name)
    return [
        RecommendedJob(
            id=job.id,
            employer_id=job.employer_id,
            title=job.title,
            description=job.description,
            company_name=company_name or "",
            company_description=company_description or "",
            required_skills=sorted(skills[job.id]),
            created_at=job.created_at,
            updated_at=job.updated_at,
            version=job.version,
            match_score=match_score(candidate_skills, skills[job.id]),
            applied=has_applied,
        )
        for job, company_name, company_description, has_applied in jobs
    ]


@consistent_read
def list_jobs(session: Session, user: User) -> list[RecommendedJob]:
    """全部有效职位按分数降序、标题忽略大小写、稳定 ID 排列。"""
    _require_candidate(user)
    return sorted(
        _recommended_jobs(session, user),
        key=lambda row: (-row.match_score, row.title.lower(), str(row.id)),
    )


@consistent_read
def get_job(session: Session, user: User, job_id: uuid.UUID) -> RecommendedJob:
    """返回有效职位及当前候选人的投递标记。"""
    _require_candidate(user)
    return _recommended_jobs(session, user, job_id)[0]


def _owned_application(
    session: Session, user: User, application_id: uuid.UUID, lock: bool = False
) -> Application:
    """先检查角色，再检查申请存在性与所有权。"""
    _require_candidate(user)
    statement = select(Application).where(Application.id == application_id)
    row = session.exec(
        statement.with_for_update().execution_options(populate_existing=True)
        if lock else statement
    ).first()
    if row is None:
        raise NotFoundError("Application not found")
    if row.candidate_id != user.id:
        raise ForbiddenError("Not the owner of this application")
    return row


def _applications_public(
    session: Session, applications: list[Application]
) -> list[ApplicationPublic]:
    """批量组合职位、公司和预约；保留历史申请。"""
    if not applications:
        return []
    jobs = {
        job_id: (title, company_name or "")
        for job_id, title, company_name in session.exec(
            select(Job.id, Job.title, EmployerProfile.company_name)
            .outerjoin(EmployerProfile, Job.employer_id == EmployerProfile.user_id)
            .where(Job.id.in_({row.job_id for row in applications}))
        ).all()
    }
    bookings = {
        application_id: BookingPublic(
            booking_id=booking_id,
            slot_id=slot_id,
            starts_at=starts_at,
            ends_at=ends_at,
        )
        for application_id, booking_id, slot_id, starts_at, ends_at in session.exec(
            select(
                Booking.application_id,
                Booking.id,
                Booking.slot_id,
                InterviewSlot.starts_at,
                InterviewSlot.ends_at,
            )
            .join(
                InterviewSlot,
                Booking.slot_id == InterviewSlot.id,
            )
            .where(Booking.application_id.in_([row.id for row in applications]))
        ).all()
    }
    return [
        ApplicationPublic(
            application_id=row.id,
            version=row.version,
            job_id=row.job_id,
            job_title=jobs[row.job_id][0],
            company_name=jobs[row.job_id][1],
            status=row.status,
            created_at=row.created_at,
            booking=bookings.get(row.id),
        )
        for row in applications
    ]


@consistent_read
def list_applications(session: Session, user: User) -> list[ApplicationPublic]:
    """只查询本人申请，新申请在前。"""
    _require_candidate(user)
    rows = session.exec(
        select(Application)
        .where(Application.candidate_id == user.id)
        .order_by(Application.created_at.desc(), Application.id)
    ).all()
    return _applications_public(session, rows)


@consistent_read
def get_application(
    session: Session, user: User, application_id: uuid.UUID
) -> ApplicationPublic:
    """读取本人申请详情及已有预约。"""
    return _applications_public(
        session, [_owned_application(session, user, application_id)]
    )[0]


def apply(session: Session, user: User, job_id: uuid.UUID) -> ApplicationPublic:
    """数据库唯一约束保证每人每职位只能投递一次。"""
    _require_candidate(user)
    _profile(session, user.id)
    try:
        _active_job(session, job_id, lock=True)
        existing = session.exec(
            select(Application.id).where(
                Application.candidate_id == user.id, Application.job_id == job_id
            )
        ).first()
        if existing is not None:
            raise ConflictError("Already applied")
        application = Application(candidate_id=user.id, job_id=job_id)
        session.add(application)
        session.commit()
    except IntegrityError as error:
        session.rollback()
        if (
            session.exec(
                select(Application.id).where(
                    Application.candidate_id == user.id, Application.job_id == job_id
                )
            ).first()
            is not None
        ):
            raise ConflictError("Already applied") from error
        raise
    except (ValueError, SQLAlchemyError):
        session.rollback()
        raise
    session.refresh(application)
    return _applications_public(session, [application])[0]


def _eligible_application(
    session: Session, user: User, application_id: uuid.UUID, lock: bool = False
) -> Application:
    """预约要求本人面试中申请且没有已有预约。"""
    row = _owned_application(session, user, application_id, lock)
    if row.status != ApplicationStatus.Interviewing:
        raise ConflictError("Application must be Interviewing")
    if (
        session.exec(select(Booking.id).where(Booking.application_id == row.id)).first()
        is not None
    ):
        raise ConflictError("Application already booked")
    return row


def available_slots(
    session: Session, user: User, application_id: uuid.UUID
) -> list[SlotPublic]:
    """按申请对应雇主选择未来空闲的 30 分钟时段。"""
    application = _eligible_application(session, user, application_id)
    job = session.get(Job, application.job_id)
    if job is None:
        raise NotFoundError("Job not found")
    slots = session.exec(
        select(InterviewSlot)
        .where(
            InterviewSlot.employer_id == job.employer_id,
            # 通用时段尚未归属职位；已归属的时段只能被同一职位预约。
            or_(InterviewSlot.job_id.is_(None), InterviewSlot.job_id == job.id),
            InterviewSlot.starts_at > utc_now(),
            InterviewSlot.ends_at - InterviewSlot.starts_at == timedelta(minutes=30),
            InterviewSlot.id.not_in(select(Booking.slot_id)),
        )
        .order_by(InterviewSlot.starts_at, InterviewSlot.id)
    ).all()
    return [
        SlotPublic(id=slot.id, starts_at=slot.starts_at, ends_at=slot.ends_at)
        for slot in slots
    ]


def book(
    session: Session, user: User, application_id: uuid.UUID, slot_id: uuid.UUID
) -> BookingPublic:
    """申请锁与时段锁跨进程生效，唯一约束防止绕开锁后的重复写入。"""
    try:
        application = _eligible_application(session, user, application_id, lock=True)
        slot = session.exec(
            select(InterviewSlot).where(InterviewSlot.id == slot_id).with_for_update()
        ).first()
        if slot is None:
            raise NotFoundError("Slot not found")
        job = session.get(Job, application.job_id)
        if job is None:
            raise NotFoundError("Job not found")
        if slot.employer_id != job.employer_id:
            raise ForbiddenError("Slot belongs to another employer")
        if slot.starts_at <= utc_now():
            raise ConflictError("Slot is in the past")
        if slot.ends_at - slot.starts_at != timedelta(minutes=30):
            raise ConflictError("Slot must last 30 minutes")
        if (
            session.exec(select(Booking.id).where(Booking.slot_id == slot_id)).first()
            is not None
        ):
            raise ConflictError("Slot already booked")
        # 预约成功即把时段归属到该职位；已绑定其他职位的时段不能复用。
        if slot.job_id is not None and slot.job_id != job.id:
            raise ConflictError("Slot is reserved for another job")
        slot.job_id = job.id
        session.add(slot)
        booking = Booking(application_id=application.id, slot_id=slot.id)
        session.add(booking)
        session.commit()
    except IntegrityError as error:
        session.rollback()
        if (
            session.exec(select(Booking.id).where(Booking.slot_id == slot_id)).first()
            is not None
        ):
            raise ConflictError("Slot already booked") from error
        if (
            session.exec(
                select(Booking.id).where(Booking.application_id == application_id)
            ).first()
            is not None
        ):
            raise ConflictError("Application already booked") from error
        raise
    except (ValueError, SQLAlchemyError):
        session.rollback()
        raise
    session.refresh(booking)
    return BookingPublic(
        booking_id=booking.id,
        slot_id=slot.id,
        starts_at=slot.starts_at,
        ends_at=slot.ends_at,
    )
