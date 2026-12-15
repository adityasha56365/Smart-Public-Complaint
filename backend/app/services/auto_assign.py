"""Automated ML classification and load-balanced officer assignment service."""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.utils import build_audit_detail
from app.ml import get_ml_classifier
from app.ml.dataset import CATEGORY_TO_DEPARTMENT
from app.models.models import (
    AuditLog,
    ChallanComplaint,
    ChallanStatus,
    ChallanStatusHistory,
    Complaint,
    ComplaintAssignment,
    ComplaintCategory,
    ComplaintStatus,
    ComplaintStatusHistory,
    Department,
    Notification,
    User,
    UserRole,
)

logger = logging.getLogger(__name__)

# Confidence threshold above which ML automatically sets/overrides uncategorized / "Other" issues
ML_CATEGORY_CONFIDENCE_THRESHOLD = 0.25


def _find_department_by_name(db: Session, dept_name: str) -> Optional[Department]:
    return (
        db.query(Department)
        .filter(func.lower(Department.name) == dept_name.strip().lower(), Department.is_active == True)
        .first()
    )


def _select_least_loaded_officer(
    db: Session,
    department_id: int,
    primary_roles: List[UserRole],
    fallback_roles: List[UserRole],
    is_challan: bool = False,
) -> Optional[User]:
    """Select active officer in department with fewest open active assignments."""
    candidates = (
        db.query(User)
        .filter(
            User.department_id == department_id,
            User.is_active == True,
            User.role.in_(primary_roles),
        )
        .order_by(User.id.asc())
        .all()
    )
    if not candidates and fallback_roles:
        candidates = (
            db.query(User)
            .filter(
                User.department_id == department_id,
                User.is_active == True,
                User.role.in_(fallback_roles),
            )
            .order_by(User.id.asc())
            .all()
        )
    if not candidates:
        return None

    candidate_ids = [u.id for u in candidates]
    if is_challan:
        open_rows = (
            db.query(ChallanComplaint.assigned_officer_id, func.count(ChallanComplaint.id))
            .filter(
                ChallanComplaint.assigned_officer_id.in_(candidate_ids),
                ChallanComplaint.status.in_([
                    ChallanStatus.submitted,
                    ChallanStatus.under_review,
                    ChallanStatus.awaiting_citizen_info,
                ]),
            )
            .group_by(ChallanComplaint.assigned_officer_id)
            .all()
        )
    else:
        open_rows = (
            db.query(ComplaintAssignment.officer_id, func.count(ComplaintAssignment.id))
            .join(Complaint, Complaint.id == ComplaintAssignment.complaint_id)
            .filter(
                ComplaintAssignment.is_active == True,
                ComplaintAssignment.officer_id.in_(candidate_ids),
                Complaint.status.notin_([
                    ComplaintStatus.resolved,
                    ComplaintStatus.closed,
                    ComplaintStatus.rejected,
                ]),
            )
            .group_by(ComplaintAssignment.officer_id)
            .all()
        )

    open_counts = dict(open_rows)
    return min(candidates, key=lambda u: (open_counts.get(u.id, 0), u.id))


def auto_classify_and_assign_complaint(
    db: Session,
    complaint: Complaint,
    actor_user: User,
) -> Dict[str, Any]:
    """Classify a general complaint using the ML model and auto-assign department + officer."""
    ml_model = get_ml_classifier()
    pred = ml_model.predict(
        title=complaint.title,
        description=complaint.description,
        location_address=complaint.location_address or "",
    )

    current_cat: Optional[ComplaintCategory] = None
    if complaint.category_id:
        current_cat = (
            db.query(ComplaintCategory)
            .filter(ComplaintCategory.id == complaint.category_id)
            .first()
        )

    should_auto_set_category = (
        current_cat is None
        or "other" in current_cat.name.lower()
        or current_cat.name.lower() == "general"
    )

    resolved_cat = current_cat
    if should_auto_set_category and pred.confidence >= ML_CATEGORY_CONFIDENCE_THRESHOLD:
        matched_cat = (
            db.query(ComplaintCategory)
            .filter(
                func.lower(ComplaintCategory.name) == pred.predicted_category.lower(),
                ComplaintCategory.is_active == True,
            )
            .first()
        )
        if matched_cat:
            complaint.category_id = matched_cat.id
            resolved_cat = matched_cat

    # Resolve responsible Department
    target_dept: Optional[Department] = None
    if should_auto_set_category and pred.is_challan_related:
        target_dept = _find_department_by_name(db, "Transport Department")

    if target_dept is None and resolved_cat and resolved_cat.department_id:
        target_dept = (
            db.query(Department)
            .filter(Department.id == resolved_cat.department_id, Department.is_active == True)
            .first()
        )

    if target_dept is None and resolved_cat:
        mapped_dept_name = CATEGORY_TO_DEPARTMENT.get(resolved_cat.name)
        if mapped_dept_name:
            target_dept = _find_department_by_name(db, mapped_dept_name)

    if target_dept is None and pred.confidence >= ML_CATEGORY_CONFIDENCE_THRESHOLD:
        target_dept = _find_department_by_name(db, pred.predicted_department)

    assigned_officer: Optional[User] = None
    if target_dept:
        is_transport = target_dept.name.strip().lower() == "transport department"
        if is_transport:
            assigned_officer = _select_least_loaded_officer(
                db,
                target_dept.id,
                primary_roles=[UserRole.transport_officer],
                fallback_roles=[UserRole.transport_supervisor, UserRole.transport_admin],
                is_challan=False,
            )
        else:
            assigned_officer = _select_least_loaded_officer(
                db,
                target_dept.id,
                primary_roles=[UserRole.officer],
                fallback_roles=[UserRole.supervisor],
                is_challan=False,
            )

        # Deactivate any prior active assignments defensively
        for existing_assign in complaint.assignments or []:
            if existing_assign.is_active:
                existing_assign.is_active = False

        conf_pct = round(pred.confidence * 100, 1)
        assign_notes = (
            f"Auto-assigned by ML model ({pred.predicted_category}, {conf_pct}% confidence) "
            f"-> {target_dept.name}"
        )
        if assigned_officer:
            assign_notes += f" -> {assigned_officer.full_name}"

        new_assign = ComplaintAssignment(
            complaint_id=complaint.id,
            department_id=target_dept.id,
            officer_id=assigned_officer.id if assigned_officer else None,
            assigned_by_id=actor_user.id,
            is_active=True,
            notes=assign_notes,
        )
        db.add(new_assign)

        prev_status = complaint.status
        if assigned_officer:
            complaint.status = ComplaintStatus.assigned
            reason = f"Assigned to {assigned_officer.full_name} ({target_dept.name})"
        else:
            complaint.status = ComplaintStatus.under_review
            reason = f"Assigned to {target_dept.name} for review"

        db.add(
            ComplaintStatusHistory(
                complaint_id=complaint.id,
                previous_status=prev_status.value if hasattr(prev_status, "value") else str(prev_status),
                new_status=complaint.status.value,
                changed_by_id=actor_user.id,
                reason=reason,
            )
        )

        # Notify assigned officer
        if assigned_officer and assigned_officer.id != complaint.citizen_id:
            db.add(
                Notification(
                    user_id=assigned_officer.id,
                    complaint_id=complaint.id,
                    title="New Complaint Assigned",
                    message=(
                        f"Complaint {complaint.reference_number} ('{complaint.title}') has been "
                        f"assigned to you under {target_dept.name}."
                    ),
                )
            )

        # Notify citizen about routing
        if assigned_officer:
            cit_msg = (
                f"Your complaint {complaint.reference_number} has been assigned to "
                f"{assigned_officer.full_name} ({target_dept.name})."
            )
        else:
            cit_msg = (
                f"Your complaint {complaint.reference_number} has been routed to "
                f"{target_dept.name} for review."
            )
        db.add(
            Notification(
                user_id=complaint.citizen_id,
                complaint_id=complaint.id,
                title="Complaint Assigned",
                message=cit_msg,
            )
        )

        db.add(
            AuditLog(
                actor_id=actor_user.id,
                action="ml_auto_assign",
                resource_type="complaint",
                resource_id=str(complaint.id),
                details=build_audit_detail(
                    reference=complaint.reference_number,
                    predicted_category=pred.predicted_category,
                    confidence=pred.confidence,
                    department=target_dept.name,
                    officer_id=assigned_officer.id if assigned_officer else None,
                    officer=assigned_officer.full_name if assigned_officer else None,
                ),
            )
        )

    return {
        "predicted_category": pred.predicted_category,
        "confidence": pred.confidence,
        "predicted_priority": pred.predicted_priority,
        "department_id": target_dept.id if target_dept else None,
        "department_name": target_dept.name if target_dept else None,
        "officer_id": assigned_officer.id if assigned_officer else None,
        "officer_name": assigned_officer.full_name if assigned_officer else None,
    }


def auto_assign_challan_complaint(
    db: Session,
    challan: ChallanComplaint,
    actor_user: User,
) -> Dict[str, Any]:
    """Automatically route a challan complaint to Transport Department and least-loaded officer."""
    transport_dept = _find_department_by_name(db, "Transport Department")
    if not transport_dept:
        return {
            "department_id": None,
            "department_name": None,
            "officer_id": None,
            "officer_name": None,
        }

    challan.assigned_department_id = transport_dept.id
    assigned_officer = _select_least_loaded_officer(
        db,
        transport_dept.id,
        primary_roles=[UserRole.transport_officer],
        fallback_roles=[UserRole.transport_supervisor, UserRole.transport_admin],
        is_challan=True,
    )

    if assigned_officer:
        prev_status = challan.status
        challan.assigned_officer_id = assigned_officer.id
        challan.status = ChallanStatus.under_review

        db.add(
            ChallanStatusHistory(
                complaint_id=challan.id,
                from_status=prev_status.value if hasattr(prev_status, "value") else str(prev_status),
                to_status=ChallanStatus.under_review.value,
                changed_by_id=actor_user.id,
                note=(
                    f"Auto-assigned to Transport Department -> Officer {assigned_officer.full_name} "
                    f"(reason: {challan.dispute_reason.value})"
                ),
            )
        )

        if assigned_officer.id != challan.citizen_id:
            db.add(
                Notification(
                    user_id=assigned_officer.id,
                    challan_complaint_id=challan.id,
                    title="New Challan Dispute Auto-Assigned",
                    message=(
                        f"Challan dispute {challan.reference_id} (Challan {challan.challan_number}) "
                        f"has been automatically assigned to you for review."
                    ),
                )
            )

        db.add(
            Notification(
                user_id=challan.citizen_id,
                challan_complaint_id=challan.id,
                title="Challan Dispute Assigned to Officer",
                message=(
                    f"Your dispute {challan.reference_id} has been automatically assigned to "
                    f"{assigned_officer.full_name} (Transport Department)."
                ),
            )
        )

        db.add(
            AuditLog(
                actor_id=actor_user.id,
                action="ml_auto_assign_challan",
                resource_type="challan_complaint",
                resource_id=str(challan.id),
                details=build_audit_detail(
                    reference=challan.reference_id,
                    challan_number=challan.challan_number,
                    department=transport_dept.name,
                    officer_id=assigned_officer.id,
                    officer=assigned_officer.full_name,
                ),
            )
        )

    return {
        "department_id": transport_dept.id,
        "department_name": transport_dept.name,
        "officer_id": assigned_officer.id if assigned_officer else None,
        "officer_name": assigned_officer.full_name if assigned_officer else None,
    }
