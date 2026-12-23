from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv
from google_auth_oauthlib.flow import InstalledAppFlow


ENV_PATH = Path(__file__).resolve().parent / ".env"
SCOPE = "https://www.googleapis.com/auth/calendar.events"


def main() -> None:
    load_dotenv(ENV_PATH)
    client_id = os.getenv("GOOGLE_OAUTH_CLIENT_ID")
    client_secret = os.getenv("GOOGLE_OAUTH_CLIENT_SECRET")
    if not client_id or not client_secret:
        raise SystemExit(
            "Сначала укажите GOOGLE_OAUTH_CLIENT_ID и GOOGLE_OAUTH_CLIENT_SECRET в .env"
        )

    flow = InstalledAppFlow.from_client_config(
        {
            "installed": {
                "client_id": client_id,
                "client_secret": client_secret,
                "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                "token_uri": "https://oauth2.googleapis.com/token",
                "redirect_uris": ["http://localhost"],
            }
        },
        scopes=[SCOPE],
    )
    credentials = flow.run_local_server(
        host="localhost", port=0, access_type="offline", prompt="consent"
    )
    if not credentials.refresh_token:
        raise SystemExit(
            "Google не выдал refresh token. Проверьте тип OAuth клиента и повторите consent."
        )
    print("Сохраните это значение как GOOGLE_OAUTH_REFRESH_TOKEN в .env/Azure settings:")
    print(credentials.refresh_token)


if __name__ == "__main__":
    main()
