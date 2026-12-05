"""Behavioral tests for the send-only adapter around upstream Messages code."""

from __future__ import annotations

import datetime
import importlib
import subprocess
import time
from unittest.mock import Mock, call, patch

import pytest

from send_only_mac_messages import sender as sender_module
from send_only_mac_messages.sender import (
    IMESSAGE_ONLY,
    IMESSAGE_WITH_SMS_FALLBACK,
    MAX_MESSAGE_CHARS,
    SMS_ONLY,
    escape_applescript,
    normalize_phone_number,
    run_applescript,
    send_message,
)
from send_only_mac_messages.upstream_messages import (
    AttemptState,
    CorrelationConfidence,
    MessageTransport,
    ObservationReason,
    SendAttemptOutcome,
    _send_message_group_chat,
    _send_message_sms,
)

GROUP_CHAT_ID = "any;+;chat123456789012345678"
HEX_GROUP_CHAT_ID = "any;+;0123456789abcdef0123456789abcdef"


@pytest.mark.parametrize(
    ("raw", "normalized"),
    [
        ("4155551234", "+14155551234"),
        ("(415) 555-1234", "+14155551234"),
        ("14155551234", "+14155551234"),
        ("+44 20 7946 0958", "+442079460958"),
    ],
)
def test_normalizes_raw_phone_numbers(raw: str, normalized: str) -> None:
    assert normalize_phone_number(raw) == normalized


@pytest.mark.parametrize(
    "recipient",
    [
        "Carlson Cheng",
        "carlson@example.com",
        "contact:1",
        "12345",
        "+1234567890123456",
        "chat123456789012345678",
        "any;-;+14155551234",
        "any;+;",
        "any;+;chat 1",
        "any;+;4155551234",
        "any;+;45e63ccd188b4e7b845fc32c6927f69",
        "group:Buyers",
    ],
)
def test_rejects_every_recipient_form_except_phone_numbers_and_chat_ids(
    recipient: str,
) -> None:
    sender = Mock()
    group_sender = Mock()
    assert (
        send_message(
            recipient, "hello", upstream_sender=sender, group_sender=group_sender
        )
        == "rejected:invalid_recipient"
    )
    sender.assert_not_called()
    group_sender.assert_not_called()


@pytest.mark.parametrize(
    "chat_id", [GROUP_CHAT_ID, "iMessage;+;chat12345", HEX_GROUP_CHAT_ID]
)
def test_chat_id_recipient_routes_to_the_group_sender(chat_id: str) -> None:
    sender = Mock()
    group_sender = Mock(
        return_value=SendAttemptOutcome(
            state=AttemptState.SENT_UNCONFIRMED,
            actual_transport=MessageTransport.IMESSAGE,
            correlation_confidence=CorrelationConfidence.EXACT,
            reason=ObservationReason.GROUP_DELIVERY_NOT_REPORTED,
        )
    )

    result = send_message(
        f"  {chat_id} ",
        "hello",
        IMESSAGE_ONLY,
        upstream_sender=sender,
        group_sender=group_sender,
    )

    assert result == "sent:iMessage:group-delivery-not-reported"
    group_sender.assert_called_once_with(chat_id, "hello")
    sender.assert_not_called()


def test_chat_id_recipient_rejects_sms_fallback_mode_before_messages() -> None:
    sender = Mock()
    group_sender = Mock()

    result = send_message(
        GROUP_CHAT_ID,
        "hello",
        IMESSAGE_WITH_SMS_FALLBACK,
        upstream_sender=sender,
        group_sender=group_sender,
    )

    assert result == "rejected:group_requires_imessage_only"
    sender.assert_not_called()
    group_sender.assert_not_called()


def test_chat_id_recipient_rejects_sms_only_mode_before_any_sender() -> None:
    sender = Mock()
    sms_sender = Mock()
    group_sender = Mock()

    result = send_message(
        HEX_GROUP_CHAT_ID,
        "hello",
        SMS_ONLY,
        upstream_sender=sender,
        sms_sender=sms_sender,
        group_sender=group_sender,
    )

    assert result == "rejected:group_requires_imessage_only"
    sender.assert_not_called()
    sms_sender.assert_not_called()
    group_sender.assert_not_called()


@pytest.mark.parametrize(
    ("sms_outcome", "expected"),
    [
        (
            SendAttemptOutcome(
                AttemptState.DELIVERED,
                MessageTransport.RCS,
                CorrelationConfidence.EXACT,
            ),
            "delivered:SMS",
        ),
        (
            SendAttemptOutcome(
                AttemptState.FAILED,
                MessageTransport.SMS,
                CorrelationConfidence.NONE,
            ),
            "error:send_failed:SMS",
        ),
    ],
)
def test_sms_only_makes_one_sms_attempt_and_never_tries_imessage(
    sms_outcome: SendAttemptOutcome,
    expected: str,
) -> None:
    imessage_sender = Mock()
    sms_sender = Mock(return_value=sms_outcome)

    result = send_message(
        "4155551234",
        "hello",
        SMS_ONLY,
        upstream_sender=imessage_sender,
        sms_sender=sms_sender,
    )

    assert result == expected
    sms_sender.assert_called_once_with("+14155551234", "hello")
    imessage_sender.assert_not_called()


def test_group_chat_applescript_targets_the_chat_id_without_a_participant() -> None:
    with (
        patch(
            "send_only_mac_messages.upstream_messages.run_applescript",
            side_effect=["iMessage", "success"],
        ) as script,
        patch(
            "send_only_mac_messages.upstream_messages._verify_send_in_db",
            return_value=SendAttemptOutcome(
                state=AttemptState.SENT_UNCONFIRMED,
                actual_transport=MessageTransport.IMESSAGE,
                correlation_confidence=CorrelationConfidence.EXACT,
                reason=ObservationReason.GROUP_DELIVERY_NOT_REPORTED,
            ),
        ) as observer,
    ):
        outcome = _send_message_group_chat(GROUP_CHAT_ID, 'hi "all"')

    preflight_script, sent_script = (call.args[0] for call in script.call_args_list)
    assert f'chat id "{GROUP_CHAT_ID}"' in preflight_script
    assert "send " not in preflight_script
    assert f'to chat id "{GROUP_CHAT_ID}"' in sent_script
    assert "participant" not in sent_script
    assert 'hi \\"all\\"' in sent_script
    assert "service type = SMS" not in sent_script
    assert observer.call_args.kwargs["chat_guid"] == GROUP_CHAT_ID
    assert outcome.reason is ObservationReason.GROUP_DELIVERY_NOT_REPORTED


def test_group_preflight_rejects_non_imessage_chats_without_sending() -> None:
    with (
        patch("send_only_mac_messages.upstream_messages._open_group_chat") as opener,
        patch(
            "send_only_mac_messages.upstream_messages.run_applescript",
            return_value="rejected:chat_not_imessage",
        ) as script,
        patch(
            "send_only_mac_messages.upstream_messages._verify_send_in_db"
        ) as observer,
    ):
        result = send_message(GROUP_CHAT_ID, "hello", IMESSAGE_ONLY)

    assert result == "rejected:group_not_imessage"
    assert script.call_count == 1
    assert "send " not in script.call_args.args[0]
    opener.assert_not_called()
    observer.assert_not_called()


# Real refusals on Kevin's hosted Mac, ids redacted to the same shape (the repo is
# public; the real ids are in the Kevin Automation send records):
# - 2026-12-04 2:19 PM PST, Mia's church group, hex id: rejected:unknown_chat_id
#   twice; `open imessage://open?addresses=<members>` left 276 loaded chats at 276.
#   `open -g imessage://open?groupid=<hex>` loaded it within 2 s on 2026-12-04.
# - 2026-11-05, Chris and Britt's group, hex id: rejected:unknown_chat_id.
# - 2026-11-11, the Ng family group, chat<digits> id: rejected:unknown_chat_id twice;
#   still unscriptable after the groupid load on 2026-12-04.
MIA_1204_GROUP = "any;+;aaaa0000000000000000000000001204"
CHRIS_BRITT_1105_GROUP = "any;+;bbbb0000000000000000000000001105"
NG_1111_GROUP = "any;+;chat100000000000001111"


def _sent_group_outcome() -> SendAttemptOutcome:
    return SendAttemptOutcome(
        state=AttemptState.SENT_UNCONFIRMED,
        actual_transport=MessageTransport.IMESSAGE,
        correlation_confidence=CorrelationConfidence.EXACT,
        reason=ObservationReason.GROUP_DELIVERY_NOT_REPORTED,
    )


@pytest.mark.parametrize("chat_id", [MIA_1204_GROUP, CHRIS_BRITT_1105_GROUP])
def test_unloaded_group_is_loaded_by_groupid_then_sent_once(chat_id: str) -> None:
    with (
        patch("send_only_mac_messages.upstream_messages.subprocess.run") as opener,
        patch("send_only_mac_messages.upstream_messages.time.sleep"),
        patch(
            "send_only_mac_messages.upstream_messages.run_applescript",
            side_effect=[
                "rejected:unknown_chat_id",
                "rejected:unknown_chat_id",
                "iMessage",
                "success",
            ],
        ) as script,
        patch(
            "send_only_mac_messages.upstream_messages._verify_send_in_db",
            return_value=_sent_group_outcome(),
        ),
    ):
        result = send_message(chat_id, "hello", IMESSAGE_ONLY)

    assert result == "sent:iMessage:group-delivery-not-reported"
    group_id = chat_id.split(";")[2]
    assert opener.call_args_list == [
        call(
            ["open", "-g", f"imessage://open?groupid={group_id}"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
        )
    ]
    sends = [c.args[0] for c in script.call_args_list if "send " in c.args[0]]
    assert len(sends) == 1


def test_group_that_never_loads_is_refused_without_sending() -> None:
    clock = iter(range(0, 1000))
    with (
        patch("send_only_mac_messages.upstream_messages.subprocess.run") as opener,
        patch("send_only_mac_messages.upstream_messages.time.sleep"),
        patch(
            "send_only_mac_messages.upstream_messages.time.monotonic",
            side_effect=lambda: float(next(clock)),
        ),
        patch(
            "send_only_mac_messages.upstream_messages.run_applescript",
            return_value="rejected:unknown_chat_id",
        ) as script,
        patch(
            "send_only_mac_messages.upstream_messages._verify_send_in_db"
        ) as observer,
    ):
        result = send_message(NG_1111_GROUP, "hello", IMESSAGE_ONLY)

    assert result == "rejected:unknown_chat_id"
    assert opener.call_count == 1
    assert all("send " not in c.args[0] for c in script.call_args_list)
    observer.assert_not_called()


def test_group_preflight_timeout_is_reported_without_sending() -> None:
    with (
        patch(
            "send_only_mac_messages.upstream_messages.run_applescript",
            return_value="Error: AppleScript timed out after 30 seconds",
        ) as script,
        patch(
            "send_only_mac_messages.upstream_messages._verify_send_in_db"
        ) as observer,
    ):
        result = send_message(GROUP_CHAT_ID, "hello", IMESSAGE_ONLY)

    assert result == "error:timeout"
    assert script.call_count == 1
    observer.assert_not_called()


def test_rejects_empty_and_oversized_messages_without_invoking_upstream() -> None:
    sender = Mock()

    assert (
        send_message("+14155551234", "   ", upstream_sender=sender)
        == "rejected:empty_message"
    )
    assert (
        send_message(
            "+14155551234",
            "x" * (MAX_MESSAGE_CHARS + 1),
            upstream_sender=sender,
        )
        == "rejected:message_too_long"
    )
    sender.assert_not_called()


def test_rejects_invalid_delivery_mode_without_invoking_upstream() -> None:
    sender = Mock()

    result = send_message(  # type: ignore[arg-type]
        "+14155551234",
        "hello",
        "automatic",
        upstream_sender=sender,
    )

    assert result == "rejected:invalid_delivery_mode"
    sender.assert_not_called()


def test_imessage_only_exact_observed_failure_does_not_submit_sms() -> None:
    imessage_sender = Mock(
        return_value=SendAttemptOutcome(
            state=AttemptState.FAILED,
            actual_transport=MessageTransport.IMESSAGE,
            correlation_confidence=CorrelationConfidence.EXACT,
            fallback_permitted=True,
        )
    )
    sms_sender = Mock()

    result = send_message(
        "+14155551234",
        "hello",
        upstream_sender=imessage_sender,
        sms_sender=sms_sender,
    )

    imessage_sender.assert_called_once_with("+14155551234", "hello")
    sms_sender.assert_not_called()
    assert result == "error:send_failed:iMessage"


def test_fallback_mode_exact_observed_failure_submits_sms_once() -> None:
    imessage_sender = Mock(
        return_value=SendAttemptOutcome(
            state=AttemptState.FAILED,
            actual_transport=MessageTransport.IMESSAGE,
            correlation_confidence=CorrelationConfidence.EXACT,
        )
    )
    sms_sender = Mock(
        return_value=SendAttemptOutcome(
            state=AttemptState.DELIVERED,
            actual_transport=MessageTransport.RCS,
            correlation_confidence=CorrelationConfidence.EXACT,
        )
    )

    result = send_message(
        "+14155551234",
        "hello",
        IMESSAGE_WITH_SMS_FALLBACK,
        upstream_sender=imessage_sender,
        sms_sender=sms_sender,
    )

    imessage_sender.assert_called_once_with("+14155551234", "hello")
    sms_sender.assert_called_once_with("+14155551234", "hello")
    assert result == "delivered:SMS"


def test_immediate_imessage_error_starts_a_fresh_sms_attempt() -> None:
    sms_delivered = SendAttemptOutcome(
        state=AttemptState.DELIVERED,
        actual_transport=MessageTransport.SMS,
        correlation_confidence=CorrelationConfidence.EXACT,
    )
    with (
        patch(
            "send_only_mac_messages.upstream_messages.run_applescript",
            side_effect=["error:iMessage unavailable", "success"],
        ) as runner,
        patch(
            "send_only_mac_messages.upstream_messages._verify_send_in_db",
            return_value=sms_delivered,
        ) as observer,
        patch(
            "send_only_mac_messages.upstream_messages.time.time",
            side_effect=[100.0, 200.0],
        ),
    ):
        result = send_message(
            "+14155551234",
            "hello",
            IMESSAGE_WITH_SMS_FALLBACK,
        )

    assert result == "delivered:SMS"
    assert runner.call_count == 2
    imessage_script = runner.call_args_list[0].args[0]
    sms_script = runner.call_args_list[1].args[0]
    assert "service type = iMessage" in imessage_script
    assert "service type = SMS" not in imessage_script
    assert "service type = SMS" in sms_script
    observer.assert_called_once_with(
        "+14155551234",
        200.0,
        "hello",
        service=MessageTransport.SMS,
    )


def test_imessage_only_observed_failure_does_not_start_an_sms_window() -> None:
    imessage_failed = SendAttemptOutcome(
        state=AttemptState.FAILED,
        actual_transport=MessageTransport.IMESSAGE,
        correlation_confidence=CorrelationConfidence.EXACT,
        fallback_permitted=True,
    )
    with (
        patch(
            "send_only_mac_messages.upstream_messages.run_applescript",
            return_value="success",
        ) as runner,
        patch(
            "send_only_mac_messages.upstream_messages._verify_send_in_db",
            return_value=imessage_failed,
        ) as observer,
        patch("send_only_mac_messages.upstream_messages.time.time", return_value=100.0),
    ):
        result = send_message("+14155551234", "hello")

    assert result == "error:send_failed:iMessage"
    runner.assert_called_once()
    observer.assert_called_once_with(
        "+14155551234",
        100.0,
        "hello",
        service=MessageTransport.IMESSAGE,
    )


def test_imessage_only_immediate_failure_does_not_submit_sms() -> None:
    imessage_sender = Mock(
        return_value=SendAttemptOutcome(
            state=AttemptState.FAILED,
            actual_transport=MessageTransport.IMESSAGE,
            correlation_confidence=CorrelationConfidence.NONE,
            fallback_permitted=True,
        )
    )
    sms_sender = Mock()

    result = send_message(
        "+14155551234",
        "hello",
        IMESSAGE_ONLY,
        upstream_sender=imessage_sender,
        sms_sender=sms_sender,
    )

    assert result == "error:send_failed:iMessage"
    imessage_sender.assert_called_once_with("+14155551234", "hello")
    sms_sender.assert_not_called()


@pytest.mark.parametrize(
    ("service", "reason", "expected"),
    [
        (
            MessageTransport.IMESSAGE,
            ObservationReason.DATABASE_UNAVAILABLE,
            "error:send_status_unknown:iMessage:database-unavailable",
        ),
        (
            MessageTransport.IMESSAGE,
            ObservationReason.MESSAGE_NOT_CORRELATED,
            "error:send_status_unknown:iMessage:message-not-correlated",
        ),
        (
            MessageTransport.IMESSAGE,
            ObservationReason.SEND_STATE_TIMEOUT,
            "error:send_status_unknown:iMessage:send-state-timeout",
        ),
        (
            MessageTransport.SMS,
            ObservationReason.DATABASE_UNAVAILABLE,
            "error:send_status_unknown:SMS:database-unavailable",
        ),
        (
            MessageTransport.SMS,
            ObservationReason.MESSAGE_NOT_CORRELATED,
            "error:send_status_unknown:SMS:message-not-correlated",
        ),
        (
            MessageTransport.SMS,
            ObservationReason.SEND_STATE_TIMEOUT,
            "error:send_status_unknown:SMS:send-state-timeout",
        ),
    ],
)
def test_all_unknown_reasons_are_fixed_for_both_public_services(
    service: MessageTransport,
    reason: ObservationReason,
    expected: str,
) -> None:
    unknown = SendAttemptOutcome(
        state=AttemptState.UNKNOWN,
        actual_transport=service,
        correlation_confidence=CorrelationConfidence.NONE,
        reason=reason,
    )
    if service is MessageTransport.IMESSAGE:
        imessage_outcome = unknown
    else:
        imessage_outcome = SendAttemptOutcome(
            state=AttemptState.FAILED,
            actual_transport=MessageTransport.IMESSAGE,
            correlation_confidence=CorrelationConfidence.NONE,
            fallback_permitted=True,
        )
    sms_sender = Mock(return_value=unknown)

    result = send_message(
        "+14155551234",
        "hello",
        IMESSAGE_WITH_SMS_FALLBACK,
        upstream_sender=Mock(return_value=imessage_outcome),
        sms_sender=sms_sender,
    )

    assert result == expected
    if service is MessageTransport.IMESSAGE:
        sms_sender.assert_not_called()
    else:
        sms_sender.assert_called_once()


@pytest.mark.parametrize(
    ("sms_outcome", "expected"),
    [
        (
            SendAttemptOutcome(
                AttemptState.DELIVERED,
                MessageTransport.RCS,
                CorrelationConfidence.EXACT,
            ),
            "delivered:SMS",
        ),
        (
            SendAttemptOutcome(
                AttemptState.SENT_UNCONFIRMED,
                MessageTransport.SMS,
                CorrelationConfidence.EXACT,
                ObservationReason.DELIVERY_TIMEOUT,
            ),
            "sent-unconfirmed:SMS:delivery-timeout",
        ),
        (
            SendAttemptOutcome(
                AttemptState.UNKNOWN,
                MessageTransport.SMS,
                CorrelationConfidence.NONE,
                ObservationReason.MESSAGE_NOT_CORRELATED,
            ),
            "error:send_status_unknown:SMS:message-not-correlated",
        ),
        (
            SendAttemptOutcome(
                AttemptState.FAILED,
                MessageTransport.SMS,
                CorrelationConfidence.EXACT,
            ),
            "error:send_failed:SMS",
        ),
    ],
)
def test_sms_fallback_returns_its_final_outcome_without_a_loop(
    sms_outcome: SendAttemptOutcome,
    expected: str,
) -> None:
    imessage_failed = SendAttemptOutcome(
        state=AttemptState.FAILED,
        actual_transport=MessageTransport.IMESSAGE,
        correlation_confidence=CorrelationConfidence.NONE,
        fallback_permitted=True,
    )
    sms_sender = Mock(return_value=sms_outcome)

    result = send_message(
        "+14155551234",
        "hello",
        IMESSAGE_WITH_SMS_FALLBACK,
        upstream_sender=Mock(return_value=imessage_failed),
        sms_sender=sms_sender,
    )

    assert result == expected
    sms_sender.assert_called_once_with("+14155551234", "hello")


def test_applescript_timeout_never_triggers_sms_fallback() -> None:
    sms_sender = Mock()
    with (
        patch(
            "send_only_mac_messages.upstream_messages.run_applescript",
            return_value="Error: AppleScript timed out after 30 seconds",
        ),
        patch("send_only_mac_messages.upstream_messages.time.time", return_value=0.0),
    ):
        result = send_message(
            "+14155551234",
            "hello",
            IMESSAGE_WITH_SMS_FALLBACK,
            sms_sender=sms_sender,
        )

    assert result == "error:timeout"
    sms_sender.assert_not_called()


def test_missing_sender_result_never_triggers_sms_fallback() -> None:
    sms_sender = Mock()

    result = send_message(
        "+14155551234",
        "hello",
        IMESSAGE_WITH_SMS_FALLBACK,
        upstream_sender=Mock(return_value=None),
        sms_sender=sms_sender,
    )

    assert result == "error:unexpected_result"
    sms_sender.assert_not_called()


def test_tool_interruption_propagates_without_sms_fallback() -> None:
    sms_sender = Mock()

    with pytest.raises(KeyboardInterrupt):
        send_message(
            "+14155551234",
            "hello",
            IMESSAGE_WITH_SMS_FALLBACK,
            upstream_sender=Mock(side_effect=KeyboardInterrupt),
            sms_sender=sms_sender,
        )

    sms_sender.assert_not_called()


def test_imessage_attempt_does_not_embed_a_second_transport() -> None:
    sent_outcome = SendAttemptOutcome(
        state=AttemptState.SENT_UNCONFIRMED,
        actual_transport=MessageTransport.IMESSAGE,
        correlation_confidence=CorrelationConfidence.EXACT,
        reason=ObservationReason.DELIVERY_TIMEOUT,
    )
    with (
        patch(
            "send_only_mac_messages.upstream_messages.run_applescript",
            return_value="success",
        ) as runner,
        patch(
            "send_only_mac_messages.upstream_messages._verify_send_in_db",
            return_value=sent_outcome,
        ),
        patch("send_only_mac_messages.upstream_messages.time.time", return_value=0.0),
    ):
        result = send_message("+14155551234", "hello")

    assert result == "sent-unconfirmed:iMessage:delivery-timeout"
    script = runner.call_args.args[0]
    assert "service type = iMessage" in script
    assert "service type = SMS" not in script


def test_send_waits_for_delivery_after_message_is_marked_sent() -> None:
    delivered_outcome = SendAttemptOutcome(
        state=AttemptState.DELIVERED,
        actual_transport=MessageTransport.IMESSAGE,
        correlation_confidence=CorrelationConfidence.EXACT,
    )
    with (
        patch(
            "send_only_mac_messages.upstream_messages.run_applescript",
            return_value="success",
        ),
        patch(
            "send_only_mac_messages.upstream_messages._verify_send_in_db",
            return_value=delivered_outcome,
        ),
        patch("send_only_mac_messages.upstream_messages.time.time", return_value=0.0),
    ):
        result = send_message("+14155551234", "hello")

    assert result == "delivered:iMessage"


def test_send_reports_database_unavailable_when_observation_query_fails() -> None:
    unknown_outcome = SendAttemptOutcome(
        state=AttemptState.UNKNOWN,
        actual_transport=MessageTransport.IMESSAGE,
        correlation_confidence=CorrelationConfidence.NONE,
        reason=ObservationReason.DATABASE_UNAVAILABLE,
    )
    with (
        patch(
            "send_only_mac_messages.upstream_messages.run_applescript",
            return_value="success",
        ),
        patch(
            "send_only_mac_messages.upstream_messages._verify_send_in_db",
            return_value=unknown_outcome,
        ),
        patch("send_only_mac_messages.upstream_messages.time.time", return_value=0.0),
    ):
        result = send_message("+14155551234", "hello")

    assert result == "error:send_status_unknown:iMessage:database-unavailable"


def test_send_reports_message_not_correlated_when_no_row_appears() -> None:
    unknown_outcome = SendAttemptOutcome(
        state=AttemptState.UNKNOWN,
        actual_transport=MessageTransport.IMESSAGE,
        correlation_confidence=CorrelationConfidence.NONE,
        reason=ObservationReason.MESSAGE_NOT_CORRELATED,
    )
    with (
        patch(
            "send_only_mac_messages.upstream_messages.run_applescript",
            return_value="success",
        ),
        patch(
            "send_only_mac_messages.upstream_messages._verify_send_in_db",
            return_value=unknown_outcome,
        ),
        patch("send_only_mac_messages.upstream_messages.time.time", return_value=0.0),
    ):
        result = send_message("+14155551234", "hello")

    assert result == "error:send_status_unknown:iMessage:message-not-correlated"


def test_send_reports_delivery_timeout_when_sent_never_becomes_delivered() -> None:
    sent_outcome = SendAttemptOutcome(
        state=AttemptState.SENT_UNCONFIRMED,
        actual_transport=MessageTransport.IMESSAGE,
        correlation_confidence=CorrelationConfidence.EXACT,
        reason=ObservationReason.DELIVERY_TIMEOUT,
    )
    with (
        patch(
            "send_only_mac_messages.upstream_messages.run_applescript",
            return_value="success",
        ),
        patch(
            "send_only_mac_messages.upstream_messages._verify_send_in_db",
            return_value=sent_outcome,
        ),
        patch("send_only_mac_messages.upstream_messages.time.time", return_value=0.0),
    ):
        result = send_message("+14155551234", "hello")

    assert result == "sent-unconfirmed:iMessage:delivery-timeout"


def test_send_state_timeout_is_unknown_and_does_not_claim_sent() -> None:
    pending_outcome = SendAttemptOutcome(
        state=AttemptState.UNKNOWN,
        actual_transport=MessageTransport.IMESSAGE,
        correlation_confidence=CorrelationConfidence.EXACT,
        reason=ObservationReason.SEND_STATE_TIMEOUT,
    )
    with (
        patch(
            "send_only_mac_messages.upstream_messages.run_applescript",
            return_value="success",
        ),
        patch(
            "send_only_mac_messages.upstream_messages._verify_send_in_db",
            return_value=pending_outcome,
        ),
        patch("send_only_mac_messages.upstream_messages.time.time", return_value=0.0),
    ):
        result = send_message("+14155551234", "hello")

    assert result == "error:send_status_unknown:iMessage:send-state-timeout"


def test_cherry_picked_direct_sms_helper_uses_sms_service() -> None:
    sent_outcome = SendAttemptOutcome(
        state=AttemptState.SENT_UNCONFIRMED,
        actual_transport=MessageTransport.SMS,
        correlation_confidence=CorrelationConfidence.EXACT,
        reason=ObservationReason.DELIVERY_TIMEOUT,
    )
    with (
        patch(
            "send_only_mac_messages.upstream_messages.run_applescript",
            return_value="success",
        ) as runner,
        patch(
            "send_only_mac_messages.upstream_messages._verify_send_in_db",
            return_value=sent_outcome,
        ),
        patch("send_only_mac_messages.upstream_messages.time.time", return_value=0.0),
    ):
        result = _send_message_sms("+14155551234", "hello")

    assert result == sent_outcome
    script = runner.call_args.args[0]
    assert "service type = SMS" in script
    assert "service type = iMessage" not in script


def test_structured_outcomes_are_mapped_to_fixed_redacted_tokens() -> None:
    cases = [
        (
            SendAttemptOutcome(
                AttemptState.DELIVERED,
                MessageTransport.IMESSAGE_LITE,
                CorrelationConfidence.EXACT,
            ),
            "delivered:iMessage",
        ),
        (
            SendAttemptOutcome(
                AttemptState.SENT_UNCONFIRMED,
                MessageTransport.RCS,
                CorrelationConfidence.EXACT,
                ObservationReason.DELIVERY_TIMEOUT,
            ),
            "sent-unconfirmed:SMS:delivery-timeout",
        ),
        (
            SendAttemptOutcome(
                AttemptState.UNKNOWN,
                MessageTransport.IMESSAGE,
                CorrelationConfidence.NONE,
                ObservationReason.DATABASE_UNAVAILABLE,
            ),
            "error:send_status_unknown:iMessage:database-unavailable",
        ),
        (
            SendAttemptOutcome(
                AttemptState.FAILED,
                MessageTransport.SMS,
                CorrelationConfidence.EXACT,
            ),
            "error:send_failed:SMS",
        ),
        (
            SendAttemptOutcome(
                AttemptState.SENT_UNCONFIRMED,
                MessageTransport.IMESSAGE,
                CorrelationConfidence.EXACT,
                ObservationReason.GROUP_DELIVERY_NOT_REPORTED,
            ),
            "sent:iMessage:group-delivery-not-reported",
        ),
    ]

    for structured_outcome, expected in cases:
        sender = Mock(return_value=structured_outcome)
        assert (
            send_message("+14155551234", "private body", upstream_sender=sender)
            == expected
        )
        sender.assert_called_once_with("+14155551234", "private body")


def test_legacy_unreasoned_observation_result_is_rejected() -> None:
    sender = Mock(
        return_value=(
            "Message to recipient was handed to Messages.app via iMessage, "
            "but delivery could not be verified in the Messages database."
        )
    )

    assert (
        send_message("+14155551234", "private body", upstream_sender=sender)
        == "error:unexpected_result"
    )


def test_exact_message_is_escaped_by_cherry_picked_helper() -> None:
    message = 'first "line"\\path\nsecond\tline'
    escaped = escape_applescript(message)

    assert escaped == 'first \\"line\\"\\\\path\\nsecond\\tline'


def test_osascript_receives_payload_only_over_stdin() -> None:
    completed = subprocess.CompletedProcess(
        args=["osascript", "-"],
        returncode=0,
        stdout="success:iMessage\n",
        stderr="",
    )
    script = 'send "private body" to participant "+14155551234"'

    with patch("subprocess.run", return_value=completed) as mocked_run:
        assert run_applescript(script) == "success:iMessage"

    assert mocked_run.call_args.args[0] == ["osascript", "-"]
    assert "+14155551234" not in mocked_run.call_args.args[0]
    assert "private body" not in mocked_run.call_args.args[0]
    assert mocked_run.call_args.kwargs["input"] == script
    assert "env" not in mocked_run.call_args.kwargs


def test_platform_errors_are_redacted() -> None:
    completed = subprocess.CompletedProcess(
        args=["osascript", "-"],
        returncode=1,
        stdout="",
        stderr="private recipient and body appeared here",
    )

    with patch("subprocess.run", return_value=completed):
        assert (
            run_applescript("private script") == "Error: AppleScript automation failed"
        )


def test_timeout_is_reported_without_retrying() -> None:
    with patch(
        "subprocess.run",
        side_effect=subprocess.TimeoutExpired(cmd=["osascript", "-"], timeout=30),
    ) as mocked_run:
        assert run_applescript("private script") == (
            "Error: AppleScript timed out after 30 seconds"
        )

    mocked_run.assert_called_once()


# Kevin's line sends at any hour (Carlson, 2026-12-04: "it should send from the
# number immediately. remove the 8am 8pm time window too"). The wall clock is
# frozen at night in Pacific time and the sender module is reloaded under it, so
# any clock the module reads sees the frozen moment. The send still goes out.
@pytest.mark.parametrize(
    "moment",
    [
        "2026-12-04T20:00:00-08:00",
        "2026-12-05T03:00:00-08:00",
        "2026-07-04T20:00:00-07:00",
        "2026-07-05T03:00:00-07:00",
    ],
)
def test_sends_at_night_pacific(moment: str, monkeypatch: pytest.MonkeyPatch) -> None:
    frozen = datetime.datetime.fromisoformat(moment)

    class FrozenDatetime(datetime.datetime):
        @classmethod
        def now(cls, tz: datetime.tzinfo | None = None) -> FrozenDatetime:
            return cls.fromtimestamp(frozen.timestamp(), tz)

    outcome = SendAttemptOutcome(
        AttemptState.DELIVERED, MessageTransport.IMESSAGE, CorrelationConfidence.EXACT
    )
    sender = Mock(return_value=outcome)
    try:
        with monkeypatch.context() as night:
            night.setattr(datetime, "datetime", FrozenDatetime)
            night.setattr(time, "time", frozen.timestamp)
            at_night = importlib.reload(sender_module)
            result = at_night.send_message(
                "4155551234", "hello", IMESSAGE_ONLY, upstream_sender=sender
            )
    finally:
        importlib.reload(sender_module)

    assert result == "delivered:iMessage"
    sender.assert_called_once_with("+14155551234", "hello")
