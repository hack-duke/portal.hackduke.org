from fastapi import APIRouter, Depends, HTTPException, Security, Form
from starlette.concurrency import run_in_threadpool
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import func, or_, select, update
from typing import Dict, Any, Optional
from datetime import datetime, timedelta, timezone
from uuid import UUID
from urllib.parse import quote, unquote
import uuid as uuid_lib

from auth import VerifyToken
from db import get_db
from models.user import User
from models.user_role import UserRole, RoleEnum
from models.application import Application, ApplicationStatus
from models.response import Response
from models.form import Form as Form1
from pydantic import BaseModel
from services.google_sheets import export_applicants_to_sheets
from models.question import Question


async def _user_has_role(db: AsyncSession, user_id: UUID, role: RoleEnum) -> bool:
    """Check if a user has a specific role."""
    return (await db.scalars(select(UserRole).where(
        UserRole.user_id == user_id,
        UserRole.role == role
    ).limit(1))).first() is not None


async def _require_admin(db: AsyncSession, user_id: UUID) -> None:
    """Raise HTTPException if user is not an admin."""
    if not await _user_has_role(db, user_id, RoleEnum.ADMIN):
        raise HTTPException(status_code=403, detail="User is not an admin")


router = APIRouter()
auth = VerifyToken()

# Constants
LOCK_TIMEOUT_HOURS = 1
LOCK_TIMEOUT_SECONDS = LOCK_TIMEOUT_HOURS * 3600
CURRENT_FORM_KEY = "2027-cfg-application"
RESUME_QUESTION_KEY = "resume"
RESUME_S3_BASE_URL = "https://hackathon-resume-bucket.s3.us-east-2.amazonaws.com/"


class AdminCheckResponse(BaseModel):
    is_admin: bool
    roles: list[str] = []
    session_id: Optional[str] = None


class ApplicationResponse(BaseModel):
    id: str
    user_id: str
    form_key: str
    status: str
    submission_json: Optional[Dict[str, Any]]
    created_at: str
    resume_url: Optional[str] = None

    class Config:
        from_attributes = True


class AdminStatsResponse(BaseModel):
    total_pending: int
    total_accepted: int
    total_rejected: int
    total_confirmed: int
    user_accepted: int
    user_rejected: int


class DecisionRequest(BaseModel):
    decision: str  # "accept", "reject", or "pending"


class ExportResponse(BaseModel):
    accepted_tab: str
    rejected_tab: str
    confirmed_tab: str
    accepted_count: int
    rejected_count: int
    confirmed_count: int


class ApplicationListItem(BaseModel):
    id: str
    status: str
    first_name: Optional[str] = None
    last_name: Optional[str] = None
    pref_name: Optional[str] = None
    email: Optional[str] = None
    university: Optional[str] = None
    major: Optional[str] = None
    graduation_year: Optional[str] = None
    country: Optional[str] = None
    created_at: str
    decided_by: Optional[str] = None

    class Config:
        from_attributes = True


class ApplicationListResponse(BaseModel):
    applications: list[ApplicationListItem]
    total: int


class SingleApplicationResponse(BaseModel):
    id: str
    user_id: str
    form_key: str
    status: str
    submission_json: Optional[Dict[str, Any]]
    created_at: str
    resume_url: Optional[str] = None
    is_locked_by_other: bool = False
    locked_by_email: Optional[str] = None

    class Config:
        from_attributes = True


async def _release_expired_locks(db: AsyncSession) -> None:
    """Release all locks that have timed out, including skipped apps."""
    cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(
        seconds=LOCK_TIMEOUT_SECONDS
    )
    # Recheck expiry when writing in case another transaction refreshed the lock.
    result = await db.execute(
        update(Application)
        .where(Application.locked_at < cutoff)
        .values(locked_by=None, locked_at=None)
    )
    if result.rowcount:
        await db.commit()


async def _invalidate_other_sessions(
    db: AsyncSession, user_id: UUID, new_session_id: str
) -> None:
    """Invalidate all other sessions for this user."""
    user = (await db.scalars(select(User).where(User.id == user_id).limit(1))).first()
    if user:
        user.current_session_id = new_session_id
        await db.commit()


async def _validate_session(
    db: AsyncSession, user_id: UUID, session_id: str
) -> bool:
    """Validate that the session is still active."""
    user = (await db.scalars(select(User).where(User.id == user_id).limit(1))).first()
    if not user or user.current_session_id != session_id:
        return False
    return True


@router.post("/auth/check", response_model=AdminCheckResponse)
async def check_admin_status(
    auth_payload: Dict[str, Any] = Security(auth.verify),
    db: AsyncSession = Depends(get_db),
):
    """
    Check if the authenticated user has any privileged role.
    If they do, create or update their session.
    Returns is_admin (true if admin role) and list of all roles.
    """
    auth0_id = auth_payload.get("sub")
    if not auth0_id:
        raise HTTPException(status_code=401, detail="Auth0 ID not found in token")

    # Get or create user
    user = (await db.scalars(select(User).where(User.auth0_id == auth0_id).limit(1))).first()
    if not user:
        user = User(auth0_id=auth0_id)
        db.add(user)
        await db.flush()

    # Get all roles for this user
    user_roles = (await db.scalars(select(UserRole).where(UserRole.user_id == user.id))).all()
    role_names = [ur.role.value for ur in user_roles]
    is_admin = RoleEnum.ADMIN.value in role_names
    has_any_role = len(role_names) > 0

    if not has_any_role:
        await db.commit()
        return AdminCheckResponse(is_admin=False, roles=[])

    # Release any locks held by this user (e.g., from a previous abruptly closed session)
    locked_apps = (await db.scalars(select(Application).where(Application.locked_by == user.id))).all()
    if locked_apps:
        for app in locked_apps:
            app.locked_by = None
            app.locked_at = None
        await db.commit()

    # Create new session ID and invalidate other sessions
    new_session_id = str(uuid_lib.uuid4())
    await _invalidate_other_sessions(db, user.id, new_session_id)

    return AdminCheckResponse(
        is_admin=is_admin, roles=role_names, session_id=new_session_id
    )


@router.get("/next-application", response_model=ApplicationResponse)
async def get_next_application(
    session_id: str,
    auth_payload: Dict[str, Any] = Security(auth.verify),
    db: AsyncSession = Depends(get_db),
):
    """
    Get the next PENDING application for judging.
    Locks it to the current admin user.
    """
    auth0_id = auth_payload.get("sub")
    if not auth0_id:
        raise HTTPException(status_code=401, detail="Auth0 ID not found in token")

    # Get user and verify admin status
    user = (await db.scalars(select(User).where(User.auth0_id == auth0_id).limit(1))).first()
    if not user:
        raise HTTPException(status_code=401, detail="User not found")

    await _require_admin(db, user.id)

    # Validate session
    if not await _validate_session(db, user.id, session_id):
        raise HTTPException(status_code=403, detail="Session invalidated")

    # Release expired locks
    await _release_expired_locks(db)

    # Get next PENDING application (not locked, or locked by this user)
    # Only from the current form
    # Order by locked_at NULLS FIRST so skipped apps go to back of queue
    candidates = (
        select(Application)
        .where(Application.form_key == CURRENT_FORM_KEY)
        .where(Application.status == ApplicationStatus.PENDING)
        .where(
            or_(
                Application.locked_by.is_(None),
                Application.locked_by == user.id,
            )
        )
        .order_by(Application.locked_at.asc().nullsfirst())
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    next_app = (await db.scalars(candidates)).first()

    if not next_app:
        raise HTTPException(status_code=404, detail="No pending applications")

    # Lock the application to this user
    next_app.locked_by = user.id
    next_app.locked_at = datetime.now(timezone.utc).replace(tzinfo=None)
    await db.commit()

    # Fetch resume URL if available
    resume_url = None
    resume_response = (
        (await db.scalars(
            select(Response)
            .join(Question, Question.id == Response.question_id)
            .where(Response.application_id == next_app.id)
            .where(
                Question.form_key == CURRENT_FORM_KEY,
                Question.question_key == RESUME_QUESTION_KEY,
            )
            .limit(1)
        )).first()
    )
    if resume_response and resume_response.file_s3_key:
        # normalized_key = unquote(resume_response.file_s3_key)
        encoded_key = quote(resume_response.file_s3_key, safe="/")
        resume_url = RESUME_S3_BASE_URL + encoded_key

    return ApplicationResponse(
        id=str(next_app.id),
        user_id=str(next_app.user_id),
        form_key=next_app.form_key,
        status=next_app.status.value,
        submission_json=next_app.submission_json,
        created_at=next_app.created_at.isoformat(),
        resume_url=resume_url,
    )


@router.post("/application/{app_id}/decision", response_model=ApplicationResponse)
async def submit_decision(
    app_id: str,
    decision_request: DecisionRequest,
    session_id: str,
    auth_payload: Dict[str, Any] = Security(auth.verify),
    db: AsyncSession = Depends(get_db),
):
    """
    Submit a decision (accept/reject/pending) on an application.
    """
    auth0_id = auth_payload.get("sub")
    if not auth0_id:
        raise HTTPException(status_code=401, detail="Auth0 ID not found in token")

    # Get user and verify admin status
    user = (await db.scalars(select(User).where(User.auth0_id == auth0_id).limit(1))).first()
    if not user:
        raise HTTPException(status_code=401, detail="User not found")

    await _require_admin(db, user.id)

    # Validate session
    if not await _validate_session(db, user.id, session_id):
        raise HTTPException(status_code=403, detail="Session invalidated")

    # Get application
    try:
        app_uuid = UUID(app_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid application ID")

    app = (await db.scalars(select(Application).where(Application.id == app_uuid).limit(1))).first()
    if not app:
        raise HTTPException(status_code=404, detail="Application not found")

    # Verify this admin has the lock
    if app.locked_by != user.id:
        raise HTTPException(
            status_code=403, detail="You do not have the lock on this application"
        )

    # Process decision
    decision = decision_request.decision.lower()
    if decision == "accept":
        app.status = ApplicationStatus.ACCEPTED
        app.decided_by = user.id
        app.decided_at = datetime.now(timezone.utc).replace(tzinfo=None)
    elif decision == "reject":
        app.status = ApplicationStatus.REJECTED
        app.decided_by = user.id
        app.decided_at = datetime.now(timezone.utc).replace(tzinfo=None)
    elif decision == "pending":
        # Mark as pending, clear decided_by and decided_at
        app.status = ApplicationStatus.PENDING
        app.decided_by = None
        app.decided_at = None
        # Keep locked_at updated so this app goes to back of queue
        app.locked_by = None
        app.locked_at = datetime.now(timezone.utc).replace(tzinfo=None)
        await db.commit()
        return ApplicationResponse(
            id=str(app.id),
            user_id=str(app.user_id),
            form_key=app.form_key,
            status=app.status.value,
            submission_json=app.submission_json,
            created_at=app.created_at.isoformat(),
        )
    else:
        raise HTTPException(status_code=400, detail="Invalid decision")

    # Unlock the application (for accept/reject)
    app.locked_by = None
    app.locked_at = None
    await db.commit()

    return ApplicationResponse(
        id=str(app.id),
        user_id=str(app.user_id),
        form_key=app.form_key,
        status=app.status.value,
        submission_json=app.submission_json,
        created_at=app.created_at.isoformat(),
    )


@router.get("/stats", response_model=AdminStatsResponse)
async def get_stats(
    session_id: str,
    auth_payload: Dict[str, Any] = Security(auth.verify),
    db: AsyncSession = Depends(get_db),
):
    """
    Get judging statistics.
    Global stats and per-admin stats.
    """
    auth0_id = auth_payload.get("sub")
    if not auth0_id:
        raise HTTPException(status_code=401, detail="Auth0 ID not found in token")

    # Get user and verify admin status
    user = (await db.scalars(select(User).where(User.auth0_id == auth0_id).limit(1))).first()
    if not user:
        raise HTTPException(status_code=401, detail="User not found")

    await _require_admin(db, user.id)

    # Validate session
    if not await _validate_session(db, user.id, session_id):
        raise HTTPException(status_code=403, detail="Session invalidated")

    # Get global stats (only for current form)
    total_pending = (
        await db.scalar(select(func.count()).select_from((select(Application)
        .where(Application.form_key == CURRENT_FORM_KEY)
        .where(Application.status == ApplicationStatus.PENDING)).order_by(None).subquery()))
    )
    total_accepted = (
        await db.scalar(select(func.count()).select_from((select(Application)
        .where(Application.form_key == CURRENT_FORM_KEY)
        .where(Application.status == ApplicationStatus.ACCEPTED)).order_by(None).subquery()))
    )
    total_rejected = (
        await db.scalar(select(func.count()).select_from((select(Application)
        .where(Application.form_key == CURRENT_FORM_KEY)
        .where(Application.status == ApplicationStatus.REJECTED)).order_by(None).subquery()))
    )
    total_confirmed = (
        await db.scalar(select(func.count()).select_from((select(Application)
        .where(Application.form_key == CURRENT_FORM_KEY)
        .where(Application.status == ApplicationStatus.CONFIRMED)).order_by(None).subquery()))
    )

    # Get per-user stats (only for current form)
    user_accepted = (
        await db.scalar(select(func.count()).select_from((select(Application)
        .where(Application.form_key == CURRENT_FORM_KEY)
        .where(
            Application.status == ApplicationStatus.ACCEPTED,
            Application.decided_by == user.id,
        )).order_by(None).subquery()))
    )
    user_rejected = (
        await db.scalar(select(func.count()).select_from((select(Application)
        .where(Application.form_key == CURRENT_FORM_KEY)
        .where(
            Application.status == ApplicationStatus.REJECTED,
            Application.decided_by == user.id,
        )).order_by(None).subquery()))
    )

    return AdminStatsResponse(
        total_pending=total_pending,
        total_accepted=total_accepted,
        total_rejected=total_rejected,
        total_confirmed=total_confirmed,
        user_accepted=user_accepted,
        user_rejected=user_rejected,
    )


@router.get("/applications", response_model=ApplicationListResponse)
async def list_applications(
    session_id: str,
    status: Optional[str] = None,
    search: Optional[str] = None,
    auth_payload: Dict[str, Any] = Security(auth.verify),
    db: AsyncSession = Depends(get_db),
):
    """
    List all applications with optional filtering and search.
    """
    auth0_id = auth_payload.get("sub")
    if not auth0_id:
        raise HTTPException(status_code=401, detail="Auth0 ID not found in token")

    # Get user and verify admin status
    user = (await db.scalars(select(User).where(User.auth0_id == auth0_id).limit(1))).first()
    if not user:
        raise HTTPException(status_code=401, detail="User not found")

    await _require_admin(db, user.id)

    # Validate session
    if not await _validate_session(db, user.id, session_id):
        raise HTTPException(status_code=403, detail="Session invalidated")

    # Build query
    query = select(Application).where(Application.form_key == CURRENT_FORM_KEY)

    # Filter by status
    if status:
        status_upper = status.upper()
        if status_upper == "PENDING":
            query = query.where(Application.status == ApplicationStatus.PENDING)
        elif status_upper == "ACCEPTED":
            query = query.where(Application.status == ApplicationStatus.ACCEPTED)
        elif status_upper == "REJECTED":
            query = query.where(Application.status == ApplicationStatus.REJECTED)
        elif status_upper == "CONFIRMED":
            query = query.where(Application.status == ApplicationStatus.CONFIRMED)

    # Get all applications
    applications = (await db.scalars(query.order_by(Application.created_at.desc()))).all()

    # Build response with search filtering (done in Python for JSON field search)
    result = []
    for app in applications:
        submission = app.submission_json or {}
        first_name = submission.get("first_name", "")
        last_name = submission.get("last_name", "")
        pref_name = submission.get("pref_name", "")
        email = submission.get("email", "")
        university = submission.get("university", "")
        major = submission.get("major", "")
        if isinstance(major, list):  # multi-select since the 2027 form
            major = ", ".join(str(m) for m in major)
        graduation_year = str(submission.get("graduation_year", ""))
        country = submission.get("country", "")

        # Search filter
        if search:
            search_lower = search.lower()
            searchable = f"{first_name} {last_name} {pref_name} {email} {university} {major} {country}".lower()
            if search_lower not in searchable:
                continue

        result.append(
            ApplicationListItem(
                id=str(app.id),
                status=app.status.value,
                first_name=first_name,
                last_name=last_name,
                pref_name=pref_name,
                email=email,
                university=university,
                major=major,
                graduation_year=graduation_year,
                country=country,
                created_at=app.created_at.isoformat(),
                decided_by=str(app.decided_by) if app.decided_by else None,
            )
        )

    return ApplicationListResponse(
        applications=result,
        total=len(result),
    )


@router.get("/application/{app_id}", response_model=SingleApplicationResponse)
async def get_application(
    app_id: str,
    session_id: str,
    auth_payload: Dict[str, Any] = Security(auth.verify),
    db: AsyncSession = Depends(get_db),
):
    """
    Get a specific application by ID.
    Attempts to acquire lock if available, otherwise returns read-only view.
    """
    auth0_id = auth_payload.get("sub")
    if not auth0_id:
        raise HTTPException(status_code=401, detail="Auth0 ID not found in token")

    # Get user and verify admin status
    user = (await db.scalars(select(User).where(User.auth0_id == auth0_id).limit(1))).first()
    if not user:
        raise HTTPException(status_code=401, detail="User not found")

    await _require_admin(db, user.id)

    # Validate session
    if not await _validate_session(db, user.id, session_id):
        raise HTTPException(status_code=403, detail="Session invalidated")

    # Get application
    try:
        app_uuid = UUID(app_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid application ID")

    await _release_expired_locks(db)

    app = await db.scalar(
        select(Application)
        .where(Application.id == app_uuid)
        .with_for_update()
    )
    if not app:
        raise HTTPException(status_code=404, detail="Application not found")

    # Check lock status
    is_locked_by_other = False
    locked_by_email = None

    if app.locked_by and app.locked_by != user.id:
        # Someone else has the lock and it's not expired
        is_locked_by_other = True
        locked_by_email = "another admin"
    else:
        # Lock is available or already ours - acquire it
        app.locked_by = user.id
        app.locked_at = datetime.now(timezone.utc).replace(tzinfo=None)
    await db.commit()

    # Fetch resume URL if available
    resume_url = None
    resume_response = (
        (await db.scalars(
            select(Response)
            .join(Question, Question.id == Response.question_id)
            .where(Response.application_id == app.id)
            .where(
                Question.form_key == CURRENT_FORM_KEY,
                Question.question_key == RESUME_QUESTION_KEY,
            )
            .limit(1)
        )).first()
    )
    if resume_response and resume_response.file_s3_key:
        encoded_key = quote(resume_response.file_s3_key, safe="/")
        resume_url = RESUME_S3_BASE_URL + encoded_key

    return SingleApplicationResponse(
        id=str(app.id),
        user_id=str(app.user_id),
        form_key=app.form_key,
        status=app.status.value,
        submission_json=app.submission_json,
        created_at=app.created_at.isoformat(),
        resume_url=resume_url,
        is_locked_by_other=is_locked_by_other,
        locked_by_email=locked_by_email,
    )


@router.post("/application/{app_id}/release-lock")
async def release_application_lock(
    app_id: str,
    session_id: str,
    auth_payload: Dict[str, Any] = Security(auth.verify),
    db: AsyncSession = Depends(get_db),
):
    """
    Release the lock on a specific application.
    Used when returning to the applicants table.
    """
    auth0_id = auth_payload.get("sub")
    if not auth0_id:
        raise HTTPException(status_code=401, detail="Auth0 ID not found in token")

    # Get user and verify admin status
    user = (await db.scalars(select(User).where(User.auth0_id == auth0_id).limit(1))).first()
    if not user:
        raise HTTPException(status_code=401, detail="User not found")

    await _require_admin(db, user.id)

    # Validate session
    if not await _validate_session(db, user.id, session_id):
        raise HTTPException(status_code=403, detail="Session invalidated")

    # Get application
    try:
        app_uuid = UUID(app_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid application ID")

    app = (await db.scalars(select(Application).where(Application.id == app_uuid).limit(1))).first()
    if not app:
        raise HTTPException(status_code=404, detail="Application not found")

    # Only release if we own the lock
    if app.locked_by == user.id:
        app.locked_by = None
        app.locked_at = None
        await db.commit()

    return {"status": "released"}


@router.get("/ping")
async def ping(
    session_id: str,
    auth_payload: Dict[str, Any] = Security(auth.verify),
    db: AsyncSession = Depends(get_db),
):
    """
    Ping endpoint to validate session is still active.
    Useful for detecting timeout on multi-tab scenarios.
    """
    auth0_id = auth_payload.get("sub")
    if not auth0_id:
        raise HTTPException(status_code=401, detail="Auth0 ID not found in token")

    # Get user
    user = (await db.scalars(select(User).where(User.auth0_id == auth0_id).limit(1))).first()
    if not user:
        raise HTTPException(status_code=401, detail="User not found")

    # Validate session
    if not await _validate_session(db, user.id, session_id):
        raise HTTPException(status_code=403, detail="Session invalidated")

    return {"status": "ok"}


@router.post("/release-locks-beacon")
async def release_locks_beacon(
    session_id: str = Form(None),
    db: AsyncSession = Depends(get_db),
):
    """
    Release all locks for a session when the browser tab/window is closed.
    Used with navigator.sendBeacon() which cannot send auth headers.
    Authenticates via session_id only.
    """
    if not session_id:
        return {"status": "no session"}

    # Find the user with this active session
    user = (
        (await db.scalars(select(User)
        .where(User.current_session_id == session_id).limit(1))).first()
    )

    if not user:
        # Session is invalid or already replaced by another tab
        return {"status": "invalid session"}

    # Release all locks held by this user
    locked_apps = (
        (await db.scalars(select(Application)
        .where(Application.locked_by == user.id))).all()
    )

    for app in locked_apps:
        app.locked_by = None
        app.locked_at = None

    if locked_apps:
        await db.commit()

    return {"status": "released", "count": len(locked_apps)}


@router.post("/logout")
async def logout(
    auth_payload: Dict[str, Any] = Security(auth.verify),
    db: AsyncSession = Depends(get_db),
):
    """
    Logout - clear all locks held by this user and clear their session.
    """
    auth0_id = auth_payload.get("sub")
    if not auth0_id:
        raise HTTPException(status_code=401, detail="Auth0 ID not found in token")

    # Get user
    user = (await db.scalars(select(User).where(User.auth0_id == auth0_id).limit(1))).first()
    if not user:
        raise HTTPException(status_code=401, detail="User not found")

    # Clear session
    user.current_session_id = None
    await db.commit()

    # Clear all locks held by this user
    locked_apps = (await db.scalars(select(Application).where(Application.locked_by == user.id))).all()
    for app in locked_apps:
        app.locked_by = None
        app.locked_at = None
    await db.commit()

    return {"status": "logged out"}


@router.post("/export-to-sheets", response_model=ExportResponse)
async def export_to_sheets(
    session_id: str,
    auth_payload: Dict[str, Any] = Security(auth.verify),
    db: AsyncSession = Depends(get_db),
):
    """
    Export accepted and rejected applicants to Google Sheets.
    Creates two new tabs with today's date.
    """
    auth0_id = auth_payload.get("sub")
    if not auth0_id:
        raise HTTPException(status_code=401, detail="Auth0 ID not found in token")

    # Get user and verify admin status
    user = (await db.scalars(select(User).where(User.auth0_id == auth0_id).limit(1))).first()
    if not user:
        raise HTTPException(status_code=401, detail="User not found")

    await _require_admin(db, user.id)

    # Validate session
    if not await _validate_session(db, user.id, session_id):
        raise HTTPException(status_code=403, detail="Session invalidated")

    # Get accepted applications ordered by decided_at
    accepted_apps = (
        (await db.scalars(select(Application)
        .where(Application.form_key == CURRENT_FORM_KEY)
        .where(Application.status == ApplicationStatus.ACCEPTED)
        .order_by(Application.decided_at.asc().nullslast()))).all()
    )

    # Get rejected applications ordered by decided_at
    rejected_apps = (
        (await db.scalars(select(Application)
        .where(Application.form_key == CURRENT_FORM_KEY)
        .where(Application.status == ApplicationStatus.REJECTED)
        .order_by(Application.decided_at.asc().nullslast()))).all()
    )

    # Get confirmed applications ordered by decided_at
    confirmed_apps = (
        (await db.scalars(select(Application)
        .where(Application.form_key == CURRENT_FORM_KEY)
        .where(Application.status == ApplicationStatus.CONFIRMED)
        .order_by(Application.decided_at.asc().nullslast()))).all()
    )

    # Build applicant data for export
    accepted_applicants = []
    for app in accepted_apps:
        submission = app.submission_json or {}
        accepted_applicants.append(
            {
                "user_id": str(app.user_id),
                "email": submission.get("email", ""),
            }
        )

    rejected_applicants = []
    for app in rejected_apps:
        submission = app.submission_json or {}
        rejected_applicants.append(
            {
                "user_id": str(app.user_id),
                "email": submission.get("email", ""),
            }
        )

    confirmed_applicants = []
    for app in confirmed_apps:
        submission = app.submission_json or {}
        confirmed_applicants.append(
            {
                "user_id": str(app.user_id),
                "email": submission.get("email", ""),
            }
        )

    # Export to Google Sheets
    try:
        result = await run_in_threadpool(
            export_applicants_to_sheets,
            accepted_applicants,
            rejected_applicants,
            confirmed_applicants,
        )
        return ExportResponse(**result)
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f"Failed to export to Google Sheets: {str(e)}"
        )


class ExceptionListResponse(BaseModel):
    form_key: str
    exception_emails: list[str]


class AddExceptionRequest(BaseModel):
    email: str


class RemoveExceptionRequest(BaseModel):
    email: str


@router.get("/exceptions", response_model=ExceptionListResponse)
async def get_exception_list(
    session_id: str,
    auth_payload: Dict[str, Any] = Security(auth.verify),
    db: AsyncSession = Depends(get_db),
):
    """Get the list of emails with form submission exceptions."""
    auth0_id = auth_payload.get("sub")
    if not auth0_id:
        raise HTTPException(status_code=401, detail="Auth0 ID not found in token")

    user = (await db.scalars(select(User).where(User.auth0_id == auth0_id).limit(1))).first()
    if not user:
        raise HTTPException(status_code=401, detail="User not found")

    await _require_admin(db, user.id)

    if not await _validate_session(db, user.id, session_id):
        raise HTTPException(status_code=403, detail="Session invalidated")

    form = (await db.scalars(select(Form1).where(Form1.form_key == CURRENT_FORM_KEY).limit(1))).first()
    if not form:
        raise HTTPException(status_code=404, detail="Form not found")

    return ExceptionListResponse(
        form_key=form.form_key, exception_emails=form.exception_emails or []
    )


@router.post("/exceptions/add", response_model=ExceptionListResponse)
async def add_exception_email(
    request: AddExceptionRequest,
    session_id: str,
    auth_payload: Dict[str, Any] = Security(auth.verify),
    db: AsyncSession = Depends(get_db),
):
    """Add an email to the exception list."""
    auth0_id = auth_payload.get("sub")
    if not auth0_id:
        raise HTTPException(status_code=401, detail="Auth0 ID not found in token")

    user = (await db.scalars(select(User).where(User.auth0_id == auth0_id).limit(1))).first()
    if not user:
        raise HTTPException(status_code=401, detail="User not found")

    await _require_admin(db, user.id)

    if not await _validate_session(db, user.id, session_id):
        raise HTTPException(status_code=403, detail="Session invalidated")

    form = (await db.scalars(select(Form1).where(Form1.form_key == CURRENT_FORM_KEY).limit(1))).first()
    if not form:
        raise HTTPException(status_code=404, detail="Form not found")

    email = request.email.strip().lower()
    if not email:
        raise HTTPException(status_code=400, detail="Email cannot be empty")

    current_emails = form.exception_emails or []
    if email not in [e.lower() for e in current_emails]:
        form.exception_emails = current_emails + [email]
        await db.commit()

    return ExceptionListResponse(
        form_key=form.form_key, exception_emails=form.exception_emails or []
    )


@router.post("/exceptions/remove", response_model=ExceptionListResponse)
async def remove_exception_email(
    request: RemoveExceptionRequest,
    session_id: str,
    auth_payload: Dict[str, Any] = Security(auth.verify),
    db: AsyncSession = Depends(get_db),
):
    """Remove an email from the exception list."""
    auth0_id = auth_payload.get("sub")
    if not auth0_id:
        raise HTTPException(status_code=401, detail="Auth0 ID not found in token")

    user = (await db.scalars(select(User).where(User.auth0_id == auth0_id).limit(1))).first()
    if not user:
        raise HTTPException(status_code=401, detail="User not found")

    await _require_admin(db, user.id)

    if not await _validate_session(db, user.id, session_id):
        raise HTTPException(status_code=403, detail="Session invalidated")

    form = (await db.scalars(select(Form1).where(Form1.form_key == CURRENT_FORM_KEY).limit(1))).first()
    if not form:
        raise HTTPException(status_code=404, detail="Form not found")

    email = request.email.strip().lower()
    current_emails = form.exception_emails or []
    form.exception_emails = [e for e in current_emails if e.lower() != email]
    await db.commit()

    return ExceptionListResponse(
        form_key=form.form_key, exception_emails=form.exception_emails or []
    )
