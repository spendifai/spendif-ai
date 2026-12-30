"""HomeAssistantClient: the two requests the desktop makes to Home Assistant (spec 39, 4.3).

The desktop asks, Home Assistant never calls back: it is always on, the
desktop is not. The requests go to the Spendif.ai integration's own endpoint,
with the integration's own key: no Home Assistant token is involved, so a
lost key opens the expense notes and nothing else of the house.
"""
from __future__ import annotations

import httpx

from core.home_assistant_notes import HomeAssistantNote, NewerContractError, parse_notes

# A slow Home Assistant must not hold the page longer than this, in seconds (spec 39, 5.4).
TIMEOUT_SECONDS = 5.0
_NOTES_PATH = "/api/spendifai/notes"
_KEY_HEADER = "X-Spendifai-Key"


class HomeAssistantError(Exception):
    """A call to Home Assistant failed, for a reason the page can tell the user.

    Attributes:
        reason: "unreachable" (no answer, or an answer that is not Home Assistant's), "unauthorized" (key refused),
            "not_installed" (the Spendif.ai integration is not there) or "newer_version" (its answer is newer than this desktop).
    """

    def __init__(self, reason: str) -> None:
        """Keep the reason only: the key and the notes never enter the message.

        Args:
            reason: one of the four reasons of the class.
        """
        super().__init__(reason)
        self.reason = reason


class HomeAssistantClient:
    """Reads the expense notes of one Home Assistant instance and removes the saved ones."""

    def __init__(self, url: str, key: str, transport: httpx.BaseTransport | None = None) -> None:
        """Bind the client to an instance.

        Args:
            url: the instance's address, such as "http://homeassistant.local:8123"; a trailing slash is ignored.
            key: the key the Spendif.ai integration showed when it was set up.
            transport: the httpx transport that answers the requests; None for the network. Tests pass a mock.
        """
        self._base = url.strip().rstrip("/")
        self._headers = {_KEY_HEADER: key.strip()}
        self._transport = transport

    def _request(self, method: str, path: str) -> httpx.Response:
        """Send one request to the integration's endpoint and return the answer, whatever its status.

        Args:
            method: "GET" or "DELETE".
            path: the path under the instance's address.

        Raises:
            HomeAssistantError: "unreachable" when no answer came, "unauthorized" when the key was refused.
        """
        try:
            with httpx.Client(timeout=TIMEOUT_SECONDS, transport=self._transport) as client:
                answer = client.request(method, f"{self._base}{path}", headers=self._headers)
        except httpx.HTTPError:
            raise HomeAssistantError("unreachable") from None        # "from None": the cause carries the request, and with it the key
        if answer.status_code == 401:
            raise HomeAssistantError("unauthorized")
        return answer

    def get_notes(self) -> list[HomeAssistantNote]:
        """The notes not read yet, oldest first.

        Raises:
            HomeAssistantError: with the reason of the failure.
        """
        answer = self._request("GET", _NOTES_PATH)
        if answer.status_code == 404:                                # Home Assistant is there, the integration's endpoint is not
            raise HomeAssistantError("not_installed")
        if answer.status_code != 200:
            raise HomeAssistantError("unreachable")
        try:
            return parse_notes(answer.json())
        except NewerContractError:
            raise HomeAssistantError("newer_version") from None
        except (KeyError, TypeError, ValueError):
            raise HomeAssistantError("unreachable") from None

    def remove_note(self, uid: str) -> None:
        """Remove a note the desktop has saved; a note already gone is not an error.

        Args:
            uid: the note's identifier, as get_notes returned it.

        Raises:
            HomeAssistantError: with the reason of the failure.
        """
        answer = self._request("DELETE", f"{_NOTES_PATH}/{uid}")
        if answer.status_code not in (200, 404):
            raise HomeAssistantError("unreachable")
