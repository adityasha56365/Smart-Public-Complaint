"""Machine Learning classification, model diagnostics, and retraining endpoints."""
from typing import List, Tuple

from fastapi import APIRouter, Depends
from sqlalchemy import func
from sqlalchemy.orm import Session, joinedload

from app.core.deps import get_current_user, require_admin, require_officer
from app.db.session import get_db
from app.ml import get_ml_classifier, retrain_ml_classifier
from app.ml.dataset import CATEGORY_TO_DEPARTMENT
from app.models.models import Complaint, ComplaintCategory, Department, User
from app.schemas.schemas import MLPredictRequest, MLPredictResponse

router = APIRouter(prefix="/ml", tags=["ml-routing"])


@router.post("/predict", response_model=MLPredictResponse)
def predict_complaint_routing(
    body: MLPredictRequest,
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
):
    """Predict category, target department, and priority for a complaint draft."""
    model = get_ml_classifier()
    pred = model.predict(
        title=body.title,
        description=body.description,
        location_address=body.location_address or "",
    )

    cat = (
        db.query(ComplaintCategory)
        .filter(
            func.lower(ComplaintCategory.name) == pred.predicted_category.lower(),
            ComplaintCategory.is_active == True,
        )
        .first()
    )
    dept = (
        db.query(Department)
        .filter(
            func.lower(Department.name) == pred.predicted_department.lower(),
            Department.is_active == True,
        )
        .first()
    )
    if not dept and cat and cat.department_id:
        dept = db.query(Department).filter(Department.id == cat.department_id).first()

    return MLPredictResponse(
        predicted_category=pred.predicted_category,
        confidence=pred.confidence,
        category_id=cat.id if cat else None,
        predicted_department=dept.name if dept else pred.predicted_department,
        department_id=dept.id if dept else None,
        predicted_priority=pred.predicted_priority,
        priority_confidence=pred.priority_confidence,
        is_challan_related=pred.is_challan_related,
        top_predictions=pred.top_predictions,
    )


@router.get("/status")
def get_ml_model_status(_: User = Depends(require_officer)):
    """Return ML model architecture, vocabulary size, and cross-validation metrics."""
    model = get_ml_classifier()
    return model.get_status()


@router.post("/retrain")
def retrain_model(
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    """Retrain the ML classifier incorporating categorized complaints from the database."""
    known_categories = set(CATEGORY_TO_DEPARTMENT.keys())
    rows = (
        db.query(Complaint)
        .options(joinedload(Complaint.category))
        .filter(Complaint.category_id.isnot(None))
        .order_by(Complaint.created_at.desc())
        .limit(500)
        .all()
    )

    extra_samples: List[Tuple[str, str]] = []
    for c in rows:
        if c.category and c.category.name in known_categories:
            text = f"{c.title} {c.description}".strip()
            if len(text) >= 10:
                extra_samples.append((text, c.category.name))

    model = retrain_ml_classifier(extra_category_samples=extra_samples or None)
    status_info = model.get_status()
    status_info["db_samples_incorporated"] = len(extra_samples)
    return status_info
