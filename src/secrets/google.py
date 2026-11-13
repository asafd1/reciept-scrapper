"""Google OAuth client configuration, retrieved from BWS into memory."""
from pathlib import Path

from .connection import ConnectionCheckError, DEFAULT_CONFIG, DEFAULT_GOOGLE_AUTH_CONFIG, get_json_secret

GOOGLE_CLIENT_SECRET = "GOOGLE_OAUTH_CLIENT_JSON"
GOOGLE_TOKEN_SECRET = "GOOGLE_OAUTH_AUTHORIZED_USER_JSON"


def validate_google_client(config: dict) -> dict:
    """Validate without embedding credential values in error messages."""
    try:
        sections = [key for key in ("installed", "web") if key in config]
        if len(sections) != 1:
            raise ValueError
        client = config[sections[0]]
        if not isinstance(client, dict):
            raise ValueError
        for field in ("client_id", "client_secret", "auth_uri", "token_uri"):
            if not isinstance(client.get(field), str) or not client[field].strip():
                raise ValueError
        from google_auth_oauthlib.flow import InstalledAppFlow

        # Construction validates Google's format without opening a browser or
        # making requests. The actual consent flow is started by GmailClient.
        InstalledAppFlow.from_client_config(config, scopes=[])
        return client
    except Exception:
        raise ConnectionCheckError("BWS Google OAuth client JSON is missing required fields or has an invalid format.") from None


def get_google_client_config(name: str = GOOGLE_CLIENT_SECRET,
                             config_path: Path = DEFAULT_CONFIG) -> dict:
    config = get_json_secret(name, config_path)
    validate_google_client(config)
    return config


def credentials_from_token_info(token_info: dict, client_info: dict, scopes=None):
    """Merge BWS client settings into user authorization only in memory."""
    if token_info.get("client_id") != client_info["client_id"]:
        raise ConnectionCheckError("BWS Google authorization belongs to a different OAuth client; explicit reauthorization is required.")
    if not isinstance(token_info.get("refresh_token"), str) or not token_info["refresh_token"].strip():
        raise ConnectionCheckError("BWS Google authorization has no refresh token; explicit reauthorization is required.")
    info = dict(token_info)
    info.update({key: client_info[key] for key in ("client_id", "client_secret", "token_uri")})
    try:
        from google.oauth2.credentials import Credentials
        return Credentials.from_authorized_user_info(info, scopes)
    except Exception:
        raise ConnectionCheckError("BWS Google authorization JSON has an invalid format; explicit reauthorization is required.") from None


def get_google_authorization(client_info: dict, name: str = GOOGLE_TOKEN_SECRET,
                             config_path: Path = DEFAULT_GOOGLE_AUTH_CONFIG, scopes=None):
    token_info = get_json_secret(name, config_path)
    return credentials_from_token_info(token_info, client_info, scopes)
