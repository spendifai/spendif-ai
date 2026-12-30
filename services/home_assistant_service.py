"""HomeAssistantClient: the two calls the desktop makes to Home Assistant (spec 39, 4.3).

The desktop asks, Home Assistant never calls back: it is always on, the
desktop is not. Only the two actions of the Spendif.ai integration are called.
"""
from __future__ import annotations

import httpx

from core.home_assistant_notes import HomeAssistantNote, NewerContractError, parse_notes

# A slow Home Assistant must not hold the page longer than this, in seconds (spec 39, 5.4).
TIMEOUT_SECONDS = 5.0
_DOMAIN = "spendifai"


class HomeAssistantError(Exception):
    """A call to Home Assistant failed, for a reason the page can tell the user.

    Attributes:
        reason: "unreachable" (no answer, or an answer that is not Home Assistant's), "unauthorized" (token refused),
            "not_installed" (the Spendif.ai integration is not there) or "newer_version" (its answer is newer than this desktop).
    """

    def __init__(self, reason: str) -> None:
        """Keep the reason only: the token and the notes never enter the message.

        Args:
            reason: one of the four reasons of the class.
        """
        super().__init__(reason)
        self.reason = reason


class HomeAssistantClient:
    """Reads the expense notes of one Home Assistant instance and removes the saved ones."""

    def __init__(self, url: str, token: str, transport: httpx.BaseTransport | None = None) -> None:
        """Bind the client to an instance.

        Args:
            url: the instance's address, such as "http://homeassistant.local:8123"; a trailing slash is ignored.
            token: the long-lived access token created in the Home Assistant profile.
            transport: the httpx transport that answers the requests; None for the network. Tests pass a mock.
        """
        self._base = url.strip().rstrip("/")
        self._headers = {"Authorization": f"Bearer {token.strip()}", "Content-Type": "application/json"}
        self._transport = transport

    def _call(self, action: str, data: dict, with_response: bool) -> dict | list:
        """Call one action of the integration and return the decoded answer.

        Args:
            action: the action's name inside the integration's domain.
            data: the action's data.
            with_response: True for an action that returns data, which Home Assistant wants asked with "?return_response".

        Raises:
            HomeAssistantError: with the reason of the failure.
        """
        url = f"{self._base}/api/services/{_DOMAIN}/{action}" + ("?return_response" if with_response else "")
        try:
            with httpx.Client(timeout=TIMEOUT_SECONDS, transport=self._transport) as client:
                answer = client.post(url, headers=self._headers, json=data)
        except httpx.HTTPError:
            raise HomeAssistantError("unreachable") from None        # "from None": the cause carries the request, and with it the token
        if answer.status_code == 401:
            raise HomeAssistantError("unauthorized")
        if answer.status_code in (400, 404):                         # Home Assistant answers 400 to an action it does not know
            raise HomeAssistantError("not_installed")
        if answer.status_code != 200:
            raise HomeAssistantError("unreachable")
        try:
            return answer.json()
        except ValueError:
            raise HomeAssistantError("unreachable") from None

    def get_notes(self) -> list[HomeAssistantNote]:
        """The notes not read yet, oldest first.

        Raises:
            HomeAssistantError: with the reason of the failure.
        """
        answer = self._call("get_notes", {}, with_response=True)
        try:
            return parse_notes(answer["service_response"])
        except NewerContractError:
            raise HomeAssistantError("newer_version") from None
        except (KeyError, TypeError, ValueError):
            raise HomeAssistantError("unreachable") from None

    def remove_note(self, uid: str) -> None:
        """Remove a note the desktop has saved.

        Args:
            uid: the note's identifier, as get_notes returned it.

        Raises:
            HomeAssistantError: with the reason of the failure; "not_installed" also when the note is no longer there.
        """
        self._call("remove_note", {"uid": uid}, with_response=False)
