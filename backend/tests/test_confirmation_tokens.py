"""Tests for backend.service.utils.confirmation_tokens.

The module's public API is `issue(resource, resource_id, action)` and
`consume(token, resource, resource_id, action)`, there is no
create_confirmation_token / consume_confirmation_token wrapper.
"""

import time

import pytest


@pytest.fixture(autouse=True)
def _clear_token_store():
    import backend.service.utils.confirmation_tokens as mod

    with mod._lock:
        mod._tokens.clear()
    yield
    with mod._lock:
        mod._tokens.clear()


class TestConfirmationTokens:
    def test_valid_token_consumed_successfully_returns_true(self):
        from backend.service.utils.confirmation_tokens import issue, consume

        token = issue("library", 1, "delete")
        assert consume(token, "library", 1, "delete") is True

    def test_token_used_twice_second_consume_returns_false(self):
        from backend.service.utils.confirmation_tokens import issue, consume

        token = issue("library", 1, "delete")
        assert consume(token, "library", 1, "delete") is True
        assert consume(token, "library", 1, "delete") is False

    def test_expired_token_returns_false(self, monkeypatch):
        from backend.service.utils.confirmation_tokens import issue, consume
        import backend.service.utils.confirmation_tokens as mod

        token = issue("library", 1, "delete")
        # Advance monotonic clock past the 60s TTL.
        real_monotonic = time.monotonic()
        monkeypatch.setattr(mod.time, "monotonic", lambda: real_monotonic + mod.TOKEN_TTL + 1)

        assert consume(token, "library", 1, "delete") is False

    def test_nonexistent_token_returns_false(self):
        from backend.service.utils.confirmation_tokens import consume

        assert consume("does-not-exist", "library", 1, "delete") is False


class TestDeleteBinding:
    def test_the_same_binding_is_accepted(self):
        from backend.service.utils.confirmation_tokens import consume, delete_binding, issue

        token = issue("media_item", 1, bind=delete_binding(1, True, [1, 2]))
        assert consume(token, "media_item", 1, bind=delete_binding(1, True, [2, 1])) is True

    @pytest.mark.parametrize(
        "other",
        [
            (2, True, [1, 2]),
            (1, False, [1, 2]),
            (1, None, [1, 2]),
            (1, True, [1, 2, 3]),
            (1, True, [1]),
        ],
    )
    def test_a_changed_user_choice_or_item_set_is_rejected(self, other):
        from backend.service.utils.confirmation_tokens import consume, delete_binding, issue

        token = issue("media_item", 1, bind=delete_binding(1, True, [1, 2]))
        assert consume(token, "media_item", 1, bind=delete_binding(*other)) is False

    def test_a_rejected_binding_still_spends_the_token(self):
        from backend.service.utils.confirmation_tokens import consume, delete_binding, issue

        bind = delete_binding(1, True, [1])
        token = issue("media_item", 1, bind=bind)
        assert consume(token, "media_item", 1, bind=delete_binding(2, True, [1])) is False
        assert consume(token, "media_item", 1, bind=bind) is False

    def test_an_unbound_token_cannot_satisfy_a_binding(self):
        from backend.service.utils.confirmation_tokens import consume, delete_binding, issue

        token = issue("media_item", 1)
        assert consume(token, "media_item", 1, bind=delete_binding(1, True, [1])) is False
