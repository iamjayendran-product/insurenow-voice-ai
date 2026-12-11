import pytest

from insurenow.flow import _canonical_policy_number


@pytest.mark.parametrize("heard", [
    "I n e a u t o. One zero zero five.",   # from a real call
    "It's I n e a u t o. One zero zero five.",
    "I N E auto 1005",
    "Inn auto one zero zero five",
    "I N auto one zero zero five.",
    "IN-AUTO-1005",
])
def test_heard_forms_resolve(heard):
    assert _canonical_policy_number(heard) == "IN-AUTO-1005"


@pytest.mark.parametrize("heard", ["I n auto one zero five", "XY auto one zero zero five", "MH12AB1234", "1005"])
def test_other_input_is_not_turned_into_an_insurenow_number(heard):
    assert _canonical_policy_number(heard) != "IN-AUTO-1005"
