"""
Gmail OAuth2 client — port of GAS implicit authentication.
Handles token creation, refresh, and returns an authorised service object.
"""
import logging
import json
from pathlib import Path

from google.auth.transport.requests import Request
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from src.secrets.connection import (
    ConnectionCheckError, DEFAULT_CONFIG, DEFAULT_GOOGLE_AUTH_CONFIG,
    prepare_json_secret_update, remove_provisioning_token,
)
from src.secrets.google import get_google_client_config, get_google_authorization

logger = logging.getLogger(__name__)

# Scopes required to read mail, add labels, and access Drive
SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/drive",
]


class GmailClient:
    """Manages Gmail API authentication and provides the service resource."""

    def __init__(self, credentials_secret: str, token_secret: str, bws_config_file=DEFAULT_CONFIG,
                 token_bws_config_file=DEFAULT_GOOGLE_AUTH_CONFIG):
        self.credentials_secret = credentials_secret
        self.bws_config_file = Path(bws_config_file)
        self.token_secret = token_secret
        self.token_bws_config_file = Path(token_bws_config_file)
        self._service = None
        self._drive_service = None

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    def authenticate(self, *, reauthorize: bool = False) -> "GmailClient":
        """Run OAuth2 flow if needed, refresh token if expired."""
        client_config = get_google_client_config(self.credentials_secret, self.bws_config_file)
        client_info = client_config.get("installed", client_config.get("web"))
        if reauthorize:
            # Authenticate the separate writer before opening browser consent.
            save = prepare_json_secret_update(self.token_secret, self.token_bws_config_file)
            logger.info("Starting explicit Google OAuth2 consent")
            flow = InstalledAppFlow.from_client_config(client_config, SCOPES)
            creds = flow.run_local_server(port=0, prompt="consent")
            token_info = json.loads(creds.to_json(strip=["client_secret"]))
            if not token_info.get("refresh_token"):
                raise ConnectionCheckError("Google did not return a refresh token; BWS authorization was not changed.")
            save(token_info)
            remove_provisioning_token()
        else:
            creds = self._load_token(client_info)
            if not creds.valid:
                logger.info("Refreshing Google access token in memory")
                previous_refresh_token = creds.refresh_token
                creds.refresh(Request())
                if creds.refresh_token != previous_refresh_token:
                    raise ConnectionCheckError("Google replaced its durable refresh token. Run explicit authorize-google to save renewed authorization in BWS.")

        self._service = build("gmail", "v1", credentials=creds)
        self._drive_service = build("drive", "v3", credentials=creds)
        logger.info("Gmail and Drive API authenticated successfully")
        return self

    @property
    def gmail(self):
        """Return the authenticated Gmail service resource."""
        if self._service is None:
            raise RuntimeError("Call authenticate() first")
        return self._service

    @property
    def drive(self):
        """Return the authenticated Drive service resource."""
        if self._drive_service is None:
            raise RuntimeError("Call authenticate() first")
        return self._drive_service

    # ------------------------------------------------------------------
    # Token helpers
    # ------------------------------------------------------------------

    def _load_token(self, client_info: dict):
        return get_google_authorization(client_info, self.token_secret,
                                        self.token_bws_config_file, SCOPES)
