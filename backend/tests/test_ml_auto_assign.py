"""Tests for ML complaint classification and automated department/officer assignment."""
import pytest
from fastapi.testclient import TestClient

from app.core.security import hash_password
from app.main import app
from app.ml import get_ml_classifier
from app.ml.classifier import evaluate_cross_validation
from app.ml.dataset import TRAINING_SAMPLES
from app.models.models import (
    ComplaintAssignment,
    ComplaintCategory,
    Department,
    Notification,
    User,
    UserRole,
)
from tests.test_main import (  # noqa: F401
    admin_token,
    citizen_token,
    client,
    db,
    setup_db,
)


@pytest.fixture
def seeded_env(db):
    """Create departments, categories, and department officers for automated routing tests."""
    depts = {}
    for name, juris in [
        ("Roads & Infrastructure", "East Zone"),
        ("Solid Waste Management", "City-wide"),
        ("Water Supply", "North Zone"),
        ("Storm Water Drains", "City-wide"),
        ("Electrical Maintenance", "All zones"),
        ("Parks & Recreation", "City-wide"),
        ("Transport Department", "State-wide"),
    ]:
        d = Department(name=name, jurisdiction=juris, is_active=True)
        db.add(d)
        db.flush()
        depts[name] = d

    cats = {}
    for cname, icon, dname in [
        ("Roads & Potholes", "road", "Roads & Infrastructure"),
        ("Garbage & Sanitation", "trash", "Solid Waste Management"),
        ("Water Supply", "water", "Water Supply"),
        ("Streetlights", "light", "Electrical Maintenance"),
        ("Parks & Public Property", "park", "Parks & Recreation"),
        ("Drainage & Sewage", "water", "Storm Water Drains"),
        ("Other Civic Issues", "building", None),
    ]:
        c = ComplaintCategory(
            name=cname,
            icon=icon,
            department_id=depts[dname].id if dname else None,
            is_active=True,
        )
        db.add(c)
        db.flush()
        cats[cname] = c

    officers = {}
    for full_name, email, role, dname in [
        ("Roads Officer", "roads.off@test.com", UserRole.officer, "Roads & Infrastructure"),
        ("Waste Officer", "waste.off@test.com", UserRole.officer, "Solid Waste Management"),
        ("Water Officer A", "water1.off@test.com", UserRole.officer, "Water Supply"),
        ("Water Officer B", "water2.off@test.com", UserRole.officer, "Water Supply"),
        ("Drainage Officer", "drain.off@test.com", UserRole.officer, "Storm Water Drains"),
        ("Electrical Officer", "elec.off@test.com", UserRole.officer, "Electrical Maintenance"),
        ("Parks Officer", "parks.off@test.com", UserRole.officer, "Parks & Recreation"),
        ("Transport Officer A", "trans1.off@test.com", UserRole.transport_officer, "Transport Department"),
        ("Transport Officer B", "trans2.off@test.com", UserRole.transport_officer, "Transport Department"),
    ]:
        u = User(
            full_name=full_name,
            email=email,
            hashed_password=hash_password("Pass12345"),
            role=role,
            department_id=depts[dname].id,
            is_active=True,
        )
        db.add(u)
        db.flush()
        officers[email] = u

    db.commit()
    return {"depts": depts, "cats": cats, "officers": officers}


class TestMLModelQuality:
    def test_cross_validation_accuracy_above_90_percent(self):
        cv = evaluate_cross_validation(TRAINING_SAMPLES, k_folds=5)
        assert cv["accuracy"] >= 0.90
        assert cv["macro_f1"] >= 0.90

    @pytest.mark.parametrize(
        "title,desc,expected_cat",
        [
            ("Deep pothole on main road", "Broken asphalt causing bike accidents near metro", "Roads & Potholes"),
            ("Uncollected garbage pile", "Dustbin overflowing for 4 days with rotting waste", "Garbage & Sanitation"),
            ("No drinking water in tap", "Dirty muddy water coming from supply pipeline", "Water Supply"),
            ("Streetlight not working", "Entire lane pitch dark and pole wires sparking", "Streetlights"),
            ("Park swing broken", "Children playground bench and slide damaged", "Parks & Public Property"),
            ("Sewage drain blocked", "Nali jammed and foul wastewater overflowing onto lane", "Drainage & Sewage"),
            ("Wrong e-challan issued", "Traffic camera captured wrong vehicle number plate", "Traffic & Challan"),
        ],
    )
    def test_predictions_across_all_categories(self, title, desc, expected_cat):
        model = get_ml_classifier()
        res = model.predict(title=title, description=desc)
        assert res.predicted_category == expected_cat
        assert res.confidence >= 0.40


class TestAutomatedAssignment:
    def test_complaint_without_category_is_ml_classified_and_assigned(
        self, client: TestClient, citizen_token: str, seeded_env, db
    ):
        resp = client.post(
            "/api/v1/complaints",
            json={
                "title": "Streetlight fused near school",
                "description": "All LED street lamps on the lane are dark at night and pole wires are exposed.",
                "location_address": "Sector 12 Market",
            },
            headers={"Authorization": f"Bearer {citizen_token}"},
        )
        assert resp.status_code == 201
        data = resp.json()
        assert data["category_name"] == "Streetlights"
        assert data["assigned_department_name"] == "Electrical Maintenance"
        assert data["assigned_officer_name"] == "Electrical Officer"
        assert data["status"] == "assigned"
        assert data["ml_predicted_category"] == "Streetlights"
        assert data["ml_confidence"] >= 0.40

        # Verify officer received in-app notification
        elec_officer = seeded_env["officers"]["elec.off@test.com"]
        notif = db.query(Notification).filter(Notification.user_id == elec_officer.id).first()
        assert notif is not None
        assert data["reference_number"] in notif.message

    def test_other_category_is_automatically_reclassified_and_assigned(
        self, client: TestClient, citizen_token: str, seeded_env
    ):
        other_cat = seeded_env["cats"]["Other Civic Issues"]
        resp = client.post(
            "/api/v1/complaints",
            json={
                "title": "Kachra not collected",
                "description": "Garbage bin is overflowing and rotting trash smells terrible near apartments.",
                "category_id": other_cat.id,
            },
            headers={"Authorization": f"Bearer {citizen_token}"},
        )
        assert resp.status_code == 201
        data = resp.json()
        assert data["category_name"] == "Garbage & Sanitation"
        assert data["assigned_department_name"] == "Solid Waste Management"
        assert data["assigned_officer_name"] == "Waste Officer"
        assert data["status"] == "assigned"

    def test_load_balanced_officer_assignment(
        self, client: TestClient, citizen_token: str, seeded_env
    ):
        r1 = client.post(
            "/api/v1/complaints",
            json={
                "title": "No tap water supply",
                "description": "Municipal drinking water pipeline stopped for two days.",
            },
            headers={"Authorization": f"Bearer {citizen_token}"},
        )
        r2 = client.post(
            "/api/v1/complaints",
            json={
                "title": "Contaminated tap water",
                "description": "Dirty muddy water coming from main water supply tap.",
            },
            headers={"Authorization": f"Bearer {citizen_token}"},
        )
        assert r1.status_code == 201 and r2.status_code == 201
        off1 = r1.json()["assigned_officer_name"]
        off2 = r2.json()["assigned_officer_name"]
        assert {off1, off2} == {"Water Officer A", "Water Officer B"}

    def test_challan_dispute_auto_assigned_to_transport_department_and_officer(
        self, client: TestClient, citizen_token: str, seeded_env
    ):
        payload = {
            "challan_number": "DL9988776655",
            "vehicle_number": "DL01XY4321",
            "issue_date": "2026-04-01T10:00:00Z",
            "issuing_authority": "Delhi Traffic Police",
            "jurisdiction": "South Zone",
            "dispute_reason": "wrong_vehicle",
            "description": "Camera wrongly captured commercial car instead of my two wheeler.",
            "evidence": [
                {
                    "original_filename": "front.png",
                    "mime_type": "image/png",
                    "size_bytes": 1024,
                    "attachment_type": "image",
                    "evidence_type": "vehicle_front",
                    "file_data": "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=",
                }
            ],
        }
        resp = client.post(
            "/api/v1/challan-complaints",
            json=payload,
            headers={"Authorization": f"Bearer {citizen_token}"},
        )
        assert resp.status_code == 201
        data = resp.json()
        assert data["assigned_department_id"] == seeded_env["depts"]["Transport Department"].id
        assert data["assigned_officer_name"] in ("Transport Officer A", "Transport Officer B")
        assert data["status"] == "under_review"

    def test_ml_endpoints_predict_status_and_retrain(
        self, client: TestClient, citizen_token: str, admin_token: str, seeded_env
    ):
        pred_resp = client.post(
            "/api/v1/ml/predict",
            json={
                "title": "Blocked storm drain",
                "description": "Sewage water overflowing from open manhole on main road.",
            },
            headers={"Authorization": f"Bearer {citizen_token}"},
        )
        assert pred_resp.status_code == 200
        pred = pred_resp.json()
        assert pred["predicted_category"] == "Drainage & Sewage"
        assert pred["predicted_department"] == "Storm Water Drains"
        assert pred["department_id"] == seeded_env["depts"]["Storm Water Drains"].id

        status_resp = client.get(
            "/api/v1/ml/status",
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        assert status_resp.status_code == 200
        assert status_resp.json()["cv_accuracy"] >= 0.90

        # Citizen cannot retrain
        forb = client.post(
            "/api/v1/ml/retrain",
            headers={"Authorization": f"Bearer {citizen_token}"},
        )
        assert forb.status_code == 403

        # Admin can retrain
        retrain_resp = client.post(
            "/api/v1/ml/retrain",
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        assert retrain_resp.status_code == 200
        assert retrain_resp.json()["is_trained"] is True
