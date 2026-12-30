"""The Home Assistant section of the Settings (spec 39, 5.1): where the
instance is and the key to read the expense notes written there."""
from __future__ import annotations

import streamlit as st

from services.home_assistant_service import HomeAssistantClient, HomeAssistantError
from services.settings_service import SettingsService
from ui.i18n import t


def render_home_assistant(cfg: SettingsService, settings: dict, key: str) -> None:
    """Address of the Home Assistant instance and key of its Spendif.ai integration, and a button that
    tries them. An empty address turns the reading off. Saved as typed.

    Args:
        cfg: the settings service, to save the two values.
        settings: the current settings, as SettingsService.get_all returns.
        key: a prefix for the widget keys, one per page that draws this.
    """
    st.subheader(t("settings.ha.title"))
    st.caption(t("settings.ha.intro"))
    url = st.text_input(t("settings.ha.url"), value=settings.get("ha_url") or "", placeholder="http://homeassistant.local:8123",
                        help=t("settings.ha.url_help"), key=f"{key}_ha_url").strip()
    ha_key = st.text_input(t("settings.ha.key"), value=settings.get("ha_key") or "", type="password",
                           help=t("settings.ha.key_help"), key=f"{key}_ha_key").strip()
    if url != (settings.get("ha_url") or ""):
        cfg.set("ha_url", url)
    if ha_key != (settings.get("ha_key") or ""):
        cfg.set("ha_key", ha_key)
    if url and not url.lower().startswith("https://"):
        st.caption(t("settings.ha.plain_http"))
    if st.button(t("settings.ha.test"), key=f"{key}_ha_test", disabled=not (url and ha_key)):
        try:
            waiting = len(HomeAssistantClient(url, ha_key).get_notes())
        except HomeAssistantError as failure:
            st.error(t(f"settings.ha.{failure.reason}"))
        else:
            st.success(t("settings.ha.connected", n=waiting))
