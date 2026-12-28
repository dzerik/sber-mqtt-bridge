"""TLS policy for the explicit broker certificate preview."""

import ssl
from unittest.mock import MagicMock

import pytest

from custom_components.sber_mqtt_bridge import ssl_utils


@pytest.mark.parametrize("minimum", [ssl.TLSVersion.MINIMUM_SUPPORTED, ssl.TLSVersion.TLSv1_3])
def test_certificate_preview_tls_floor(monkeypatch, minimum):
    """Inspect an untrusted certificate without weakening a stricter protocol floor."""
    context = ssl.create_default_context()
    context.minimum_version = minimum
    monkeypatch.setattr(ssl_utils.ssl, "create_default_context", lambda: context)
    monkeypatch.setattr(ssl_utils.socket, "create_connection", MagicMock())
    wrap = MagicMock(side_effect=ssl.SSLError("stop before handshake"))
    monkeypatch.setattr(context, "wrap_socket", wrap)

    with pytest.raises(ssl.SSLError, match="stop before handshake"):
        ssl_utils.inspect_server_certificate("broker.example", 8883)

    assert context.minimum_version == max(minimum, ssl.TLSVersion.TLSv1_2)
    assert wrap.call_args.kwargs["server_hostname"] == "broker.example"
