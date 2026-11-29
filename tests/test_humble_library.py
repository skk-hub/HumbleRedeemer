import json

from redeemer import humble_library
from redeemer.humble_library import HumbleLibrary, _Flight, _library_key


def flight_html(text):
    return "<script>self.__next_f.push(" + json.dumps([1, text]) + ")</script>"


ACCOUNT_PAGE = flight_html(
    '1:I["chunk",[],"AuthProvider"]\n'
    '2:["$","$L1",null,{"user":{"id":"test-account"}}]\n'
)


def test_flight_resolves_auth_provider_and_utf8_text():
    chunk = "Café"
    model = _Flight(flight_html(
        ':N1\n'
        f'3:T{len(chunk.encode("utf-8")):x},{chunk}'
        '1:I["chunk",[],"AuthProvider"]\n'
        '2:["$","$L1",null,{"user":"$4"}]\n'
        '4:{"id":"$3"}\n'
    ), html=True)
    assert model.principal() == chunk


def library_row(identifier):
    return {
        "id": identifier, "productEntitlementId": "bundle", "userId": "test-owner",
        "type": "steam", "title": "Example game",
        "entitlements": {"keys": [
            {"id": identifier, "type": "steam", "redeemable": True},
        ]},
    }


def test_sync_uses_second_sort_to_recover_overlapping_pages(monkeypatch):
    monkeypatch.setattr(humble_library, "PAGE_SIZE", 2)
    library = HumbleLibrary(None)
    monkeypatch.setattr(library, "_open", lambda: ("test-account", "search-action"))
    monkeypatch.setattr(library, "_request", lambda _path: ACCOUNT_PAGE)
    pages = {
        ("aToZ", 1): ["a", "b"], ("aToZ", 2): ["b", "c"],
        ("mostRecent", 1): ["d", "c"], ("mostRecent", 2): ["a", "b"],
    }
    frame = _Flight("")
    monkeypatch.setattr(library, "_page", lambda action, page, sort: (
        frame, {"page": page, "totalDocs": 4, "totalPages": 2},
        [library_row(key) for key in pages[sort, page]],
    ))

    keys, missing = library.fetch_keys()

    assert {key["machine_name"] for key in keys} == {
        "library:a", "library:b", "library:c", "library:d",
    }
    assert missing == 0


def test_gifted_and_out_of_stock_keys_are_ineligible_for_reveal():
    frame = _Flight("")
    row = library_row("a")
    key = row["entitlements"]["keys"][0]
    assert _library_key(frame, key, "bundle", row)["keyindex"] == 0
    assert _library_key(frame, {**key, "outOfStock": True}, "bundle", row)["keyindex"] is None
    gifted = _library_key(frame, {
        **key, "giftStatus": "gifted", "redemptionData": {"keyFormatted": "sample"},
    }, "bundle", row)
    assert gifted["keyindex"] is None
    assert gifted["redeemed_key_val"] == ""


def test_standard_steam_integration_can_reveal_a_code():
    frame = _Flight("")
    row = library_row("a")
    key = {**row["entitlements"]["keys"][0], "keyIntegrationId": "steam"}
    assert _library_key(frame, key, "bundle", row)["keyindex"] == 0
    assert _library_key(frame, {**key, "directRedeem": True}, "bundle", row)["keyindex"] is None
