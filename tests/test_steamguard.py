import base64

from redeemer import steamguard


def test_confirmation_key_uses_decoded_identity_secret(monkeypatch):
    raw = bytes(range(20))
    monkeypatch.setattr(steamguard.time, "time", lambda: 123)

    def generate(secret, tag, timestamp):
        assert (secret, tag, timestamp) == (raw, "conf", 123)
        return b"signature"

    monkeypatch.setattr(steamguard._guard, "generate_confirmation_key", generate)
    params = steamguard._params({
        "identity_secret": base64.b64encode(raw).decode(),
        "steamid": "123", "device_id": "device",
    }, "conf")
    assert params["k"] == base64.b64encode(b"signature").decode()


def test_batch_confirmation_skips_preexisting_market_and_new_trades(monkeypatch):
    confirmed = []
    monkeypatch.setattr(steamguard, "fetch_confirmations", lambda _: [
        {"id": "old", "nonce": "old-key", "type": 3},
        {"id": "trade", "nonce": "trade-key", "type": 2},
        {"id": "new", "nonce": "new-key", "type": 3},
    ])
    monkeypatch.setattr(steamguard, "accept_confirmation", lambda _, ident, nonce: confirmed.append((ident, nonce)))
    monkeypatch.setattr(steamguard.time, "sleep", lambda _: None)

    assert steamguard.accept_new_market_confirmations(None, {"old"}, 1) == 1
    assert confirmed == [("new", "new-key")]
