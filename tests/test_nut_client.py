"""Tests for NUT client socket communication and error handling.

This module contains tests for DATA-01 requirement:
- Socket communication and continuous polling
- Timeout handling and recovery
- Connection error handling
- LIST VAR single-connection optimization
"""

import socket
from unittest.mock import MagicMock, patch

import pytest

from src.nut_client import NUTClient

LIST_VAR_RESPONSE = (
    "BEGIN LIST VAR cyberpower\n"
    'VAR cyberpower battery.voltage "13.40"\n'
    'VAR cyberpower ups.load "16"\n'
    'VAR cyberpower ups.status "OL"\n'
    'VAR cyberpower input.voltage "222.0"\n'
    'VAR cyberpower battery.charge "100"\n'
    'VAR cyberpower battery.runtime "1500"\n'
    "END LIST VAR cyberpower\n"
)


@pytest.fixture
def mock_nut_socket():
    """Provide a mocked NUT socket for all tests."""
    with patch("src.nut_client.socket.socket") as mock_socket_class:
        mock_sock = MagicMock()
        mock_socket_class.return_value = mock_sock
        yield mock_sock


class TestNUTClientCommunication:
    """Test suite for NUT socket communication (DATA-01)."""

    def test_default_connection_uses_ipv4_loopback(self, mock_nut_socket):
        client = NUTClient()
        mock_nut_socket.recv.return_value = LIST_VAR_RESPONSE.encode()
        client.get_ups_vars()
        mock_nut_socket.connect.assert_called_once_with(("127.0.0.1", 3493))
        assert client.host == "localhost"

    @pytest.mark.parametrize(
        ("host", "destination"),
        [("localhost", "127.0.0.1"), ("ups.example", "ups.example"), ("192.0.2.1", "192.0.2.1")],
    )
    def test_connect_preserves_configured_host_identity(self, mock_nut_socket, host, destination):
        client = NUTClient(host=host, port=3494)
        mock_nut_socket.recv.return_value = LIST_VAR_RESPONSE.encode()
        client.get_ups_vars()
        mock_nut_socket.connect.assert_called_once_with((destination, 3494))
        assert client.host == host

    def test_continuous_polling(self, mock_nut_socket):
        """100 consecutive polls without dropped samples."""
        mock_nut_socket.recv.return_value = LIST_VAR_RESPONSE.encode()

        client = NUTClient()
        responses = [client.get_ups_vars() for _ in range(100)]

        assert len(responses) == 100
        assert all("battery.voltage" in r for r in responses)

    def test_socket_timeout(self, mock_nut_socket):
        """Socket timeout prevents hanging on NUT upsd crash."""
        mock_nut_socket.recv.side_effect = socket.timeout("Connection timed out")

        client = NUTClient(timeout=2.0)
        with pytest.raises(socket.timeout):
            client.get_ups_vars()

    def test_connection_refused(self, mock_nut_socket):
        """Socket errors are raised, not silently ignored."""
        mock_nut_socket.connect.side_effect = socket.error("Connection refused")

        client = NUTClient()
        with pytest.raises(socket.error):
            client.get_ups_vars()
        mock_nut_socket.close.assert_called_once()

    def test_setup_failure_closes_socket(self, mock_nut_socket):
        mock_nut_socket.settimeout.side_effect = OSError("setup failed")
        with pytest.raises(OSError, match="setup failed"):
            NUTClient().get_ups_vars()
        mock_nut_socket.close.assert_called_once()

    def test_late_response_fails_and_next_call_uses_new_socket(self):
        first, second = MagicMock(), MagicMock()
        first.recv.return_value = second.recv.return_value = LIST_VAR_RESPONSE.encode()
        with (
            patch("src.nut_client.socket.socket", side_effect=[first, second]),
            patch("src.nut_client.time.monotonic", side_effect=[0, 0, 0, 0, 3, 4, 4, 4, 4, 4]),
        ):
            client = NUTClient(timeout=2)
            with pytest.raises(socket.timeout):
                client.get_ups_vars()
            assert client.get_ups_vars()["ups.status"] == "OL"
        first.close.assert_called_once()
        second.close.assert_called_once()


class TestListVar:
    """Tests for LIST VAR single-connection optimization."""

    def test_list_var_single_connection(self, mock_nut_socket):
        """Only 1 socket.connect() per read-only LIST VAR poll."""
        mock_nut_socket.recv.return_value = LIST_VAR_RESPONSE.encode()

        client = NUTClient()
        client.get_ups_vars()

        mock_nut_socket.connect.assert_called_once()

    def test_list_var_parsing(self, mock_nut_socket):
        """Full LIST VAR response parsed into correct dict with all 6 vars."""
        mock_nut_socket.recv.return_value = LIST_VAR_RESPONSE.encode()

        client = NUTClient()
        result = client.get_ups_vars()

        assert result["battery.voltage"] == 13.40
        assert result["ups.load"] == 16.0
        assert result["ups.status"] == "OL"
        assert result["input.voltage"] == 222.0
        assert result["battery.charge"] == 100.0
        assert result["battery.runtime"] == 1500.0
        assert len(result) == 6

    def test_list_var_string_values(self, mock_nut_socket):
        """ups.status 'OL' parsed as string, not float."""
        mock_nut_socket.recv.return_value = LIST_VAR_RESPONSE.encode()

        client = NUTClient()
        result = client.get_ups_vars()

        assert isinstance(result["ups.status"], str)

    def test_list_var_timeout(self, mock_nut_socket):
        """socket.timeout raised correctly from LIST VAR."""
        mock_nut_socket.recv.side_effect = socket.timeout("timed out")

        client = NUTClient()
        with pytest.raises(socket.timeout):
            client.get_ups_vars()

    def test_recv_until_multi_chunk(self, mock_nut_socket):
        """Response split across multiple recv calls assembled correctly."""
        full = LIST_VAR_RESPONSE.encode()
        mid = len(full) // 2
        mock_nut_socket.recv.side_effect = [full[:mid], full[mid:]]

        client = NUTClient()
        result = client.get_ups_vars()

        assert len(result) == 6
        assert result["battery.voltage"] == 13.40

    def test_end_sentinel_inside_value_is_not_accepted(self, mock_nut_socket):
        deceptive_prefix = (
            'BEGIN LIST VAR cyberpower\nVAR cyberpower device.note "END LIST VAR cyberpower"\n'
        ).encode()
        completed = ('VAR cyberpower battery.voltage "13.40"\nEND LIST VAR cyberpower\n').encode()
        mock_nut_socket.recv.side_effect = [deceptive_prefix, completed]

        result = NUTClient().get_ups_vars()

        assert result["device.note"] == "END LIST VAR cyberpower"
        assert result["battery.voltage"] == 13.4
        assert mock_nut_socket.recv.call_count == 2

    def test_socket_cleanup_on_success(self, mock_nut_socket):
        """Socket is closed after successful LIST VAR."""
        mock_nut_socket.recv.return_value = LIST_VAR_RESPONSE.encode()

        client = NUTClient()
        client.get_ups_vars()

        mock_nut_socket.close.assert_called_once()

    def test_socket_cleanup_on_error(self, mock_nut_socket):
        """Socket is closed even when recv fails."""
        mock_nut_socket.recv.side_effect = socket.timeout("timed out")

        client = NUTClient()
        with pytest.raises(socket.timeout):
            client.get_ups_vars()

        mock_nut_socket.close.assert_called_once()


class TestTruncatedListVar:
    """Tests for truncated LIST VAR responses (missing END sentinel)."""

    def test_truncated_list_var_raises_timeout(self, mock_nut_socket):
        """Truncated LIST VAR (no END sentinel) results in socket.timeout.

        When NUT upsd sends partial data and then goes silent (no END LIST VAR),
        _recv_until hits the socket timeout waiting for more data. This verifies
        the client doesn't hang indefinitely.
        """
        truncated_response = (
            "BEGIN LIST VAR cyberpower\n"
            'VAR cyberpower battery.voltage "13.40"\n'
            'VAR cyberpower ups.load "16"\n'
            'VAR cyberpower ups.status "OL"\n'
            # Missing: remaining VAR lines and END LIST VAR sentinel
        ).encode()

        # First recv returns partial data, second recv times out (no more data)
        mock_nut_socket.recv.side_effect = [
            truncated_response,
            socket.timeout("timed out waiting for END LIST VAR"),
        ]

        client = NUTClient(timeout=0.1)
        with pytest.raises(socket.timeout):
            client.get_ups_vars()

        # Socket must still be cleaned up
        mock_nut_socket.close.assert_called_once()

    def test_eof_before_end_sentinel_is_not_accepted(self, mock_nut_socket):
        truncated_response = (
            'BEGIN LIST VAR cyberpower\nVAR cyberpower battery.voltage "13.40"\n'
        ).encode()
        mock_nut_socket.recv.side_effect = [truncated_response, b""]

        with pytest.raises(ConnectionError, match="closed before END sentinel"):
            NUTClient().get_ups_vars()

        mock_nut_socket.close.assert_called_once()


class TestNUTProtocolValidation:
    """Tests for NUT protocol injection prevention (commit cb6c552)."""

    @pytest.mark.parametrize(
        "bad_name",
        [
            "cyber power",  # space
            "ups;DROP",  # semicolon
            'ups"quoted',  # quote
            "ups\nnewline",  # newline
            "ups\rcarriage",  # carriage return
            "ups\x00null",  # null byte
            "",  # empty
        ],
    )
    def test_invalid_ups_name_rejected(self, bad_name):
        """NUTClient rejects ups_name with injection characters."""
        with pytest.raises(ValueError, match="Invalid NUT"):
            NUTClient(ups_name=bad_name)
