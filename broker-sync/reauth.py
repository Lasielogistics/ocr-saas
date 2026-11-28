"""Sign the broker-sheet sync in to Google again (when sync.log shows invalid_grant).

Run on the server:  ./.venv/bin/python reauth.py
It prints a Google link. Open it, sign in with an account that can open the broker sheet,
allow read-only access. Google then sends the browser to http://localhost:8085/... which
won't load (the listener is on the server, not your PC): in the address bar change
"localhost" to the server's address (192.168.50.100) and press Enter. The server receives
the one-time code itself, so nothing secret is pasted anywhere.

Reuses the OAuth client id/secret already in token.json; the old token.json is backed up.
"""
import json
import shutil
import time
from pathlib import Path

from google_auth_oauthlib.flow import InstalledAppFlow

SCOPES = ["https://www.googleapis.com/auth/spreadsheets.readonly"]
TOKEN = Path(__file__).with_name("token.json")
PORT = 8085

old = json.loads(TOKEN.read_text())
client = {"installed": {
    "client_id": old["client_id"], "client_secret": old["client_secret"],
    "auth_uri": "https://accounts.google.com/o/oauth2/auth", "token_uri": old["token_uri"],
    "redirect_uris": ["http://localhost"]}}

flow = InstalledAppFlow.from_client_config(client, SCOPES)
creds = flow.run_local_server(
    host="localhost", bind_addr="0.0.0.0", port=PORT, open_browser=False,
    access_type="offline", prompt="consent",
    authorization_prompt_message="Open this link to sign in to Google:\n{url}\n",
    success_message="Done: the TMS broker-sheet sync is signed in again. You can close this tab.",
)
backup = TOKEN.with_name(f"token.json.bak-{time.strftime('%Y%m%d-%H%M%S')}")
shutil.copy2(TOKEN, backup)
backup.chmod(0o600)
TOKEN.write_text(creds.to_json())
TOKEN.chmod(0o600)
print(f"Saved new token.json (old one kept as {backup.name}); refresh token: {'yes' if creds.refresh_token else 'NO'}")
