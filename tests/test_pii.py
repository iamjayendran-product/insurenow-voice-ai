import copy

from insurenow.pii import mask_pii_fields, mask_value


def test_last4_fields():
    assert mask_value("phone", "9876543210") == "******3210"
    assert mask_value("driver_licence", "MH1220110012345") == "***********2345"
    assert mask_value("policy_number", "IN-AUTO-1001") == "********1001"
    assert mask_value("vehicle_registration", "MH12AB1234") == "******1234"


def test_short_strings_all_stars():
    assert mask_value("phone", "1234") == "****"
    assert mask_value("phone", "12345") == "*2345"


def test_names_first_letter():
    assert mask_value("caller_name", "Rajesh Kumar") == "R***"
    assert mask_value("driver_name", "A") == "A***"


def test_fir_last3_and_unmasked():
    assert mask_value("fir_number", "FIR/2026/123") == "*********123"
    assert mask_value("narrative", "hit a pole") == "hit a pole"
    assert mask_value("loss_place", "Pune") == "Pune"
    assert mask_value("vehicle_location", "Baner") == "Baner"


def test_passthrough():
    assert mask_value("phone", None) is None
    assert mask_value("phone", 5) == 5
    assert mask_value("unknown", "x") == "x"
    assert mask_value("caller_name", "") == ""


def test_nested_and_non_mutating():
    data = {
        "reference": "CLM-1",
        "phone": "9876543210",
        "claim_snapshot": {"caller_phone": "9876543210", "items": [{"driver_name": "Bob Lee"}]},
        "rows": [{"policy_number": "IN-AUTO-1001"}, "plain"],
        "driver_licence": None,
    }
    before = copy.deepcopy(data)
    out = mask_pii_fields(data)
    assert data == before
    assert out["phone"] == "******3210"
    assert out["claim_snapshot"]["caller_phone"] == "******3210"
    assert out["claim_snapshot"]["items"][0]["driver_name"] == "B***"
    assert out["rows"][0]["policy_number"] == "********1001"
    assert out["rows"][1] == "plain"
    assert out["driver_licence"] is None
    assert out["reference"] == "CLM-1"
