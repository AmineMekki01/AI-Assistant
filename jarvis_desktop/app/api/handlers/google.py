"""Google OAuth handlers."""
import os
import secrets
import time

from aiohttp import web

try:
    from google.oauth2.credentials import Credentials
    _GOOGLE_AVAILABLE = True
except ImportError:
    Credentials = None
    _GOOGLE_AVAILABLE = False

from ...services.google_auth import clear_google_credentials, load_google_credentials, token_path


# OAuth "state" values handed to the UI and not yet used: value -> expiry time.
_PENDING_STATES: dict[str, float] = {}
_STATE_TTL_SECONDS = 600


async def handle_google_auth_state(request):
    """Give the UI a one-time state to put in the Google sign-in URL."""
    now = time.time()
    for value in [v for v, expires in _PENDING_STATES.items() if expires < now]:
        del _PENDING_STATES[value]
    state = secrets.token_urlsafe(24)
    _PENDING_STATES[state] = now + _STATE_TTL_SECONDS
    return web.json_response({"state": state})


def _state_is_ours(state) -> bool:
    """True once per state we issued in the last ten minutes."""
    return bool(state) and _PENDING_STATES.pop(state, 0.0) >= time.time()


async def handle_google_status(request):
    """Check if Google OAuth tokens exist."""
    token_file = token_path()
    connected = False

    last_connected = None
    if token_file.exists():
        try:
            load_google_credentials(token_file, repair=False)
            connected = True
            stat = os.stat(token_file)
            last_connected = stat.st_mtime
        except Exception as e:
            print(f"⚠️  [BACKEND] Google token file invalid: {e}")

    print(f"🔐 [BACKEND] Google status check: connected={connected}")

    return web.json_response({
        "connected": connected,
        "lastConnected": last_connected
    })


async def handle_google_disconnect(request):
    """Clear persisted Google credentials so the user can reconnect from scratch."""
    token_file = token_path()
    removed = clear_google_credentials(token_file)
    print(f"🔐 [BACKEND] Google disconnect requested: removed={removed}")
    return web.json_response({"connected": False, "removed": removed})


async def handle_oauth_callback(request):
    """Handle Google OAuth callback - exchange code for tokens."""
    print(f"🔐 [BACKEND] OAuth callback received")

    from ...core.config import get_settings

    settings = get_settings()
    code = request.query.get('code')
    state = request.query.get('state')

    if not code:
        return web.json_response({"error": "No authorization code received"}, status=400)

    if not _state_is_ours(state):
        # Not a sign-in started from the JARVIS settings: someone else's link.
        return web.json_response({"error": "Unknown or expired sign-in request"}, status=400)

    print(f"🔐 [BACKEND] Exchanging code for tokens...")

    import aiohttp

    token_url = "https://oauth2.googleapis.com/token"
    token_data = {
        "code": code,
        "client_id": settings.google_client_id,
        "client_secret": settings.google_client_secret,
        "redirect_uri": "http://localhost:8001/auth/callback",
        "grant_type": "authorization_code"
    }

    async with aiohttp.ClientSession() as session:
        async with session.post(token_url, data=token_data) as response:
            if response.status != 200:
                error_text = await response.text()
                print(f"X [BACKEND] Token exchange failed: {error_text}")
                return web.json_response({"error": "Token exchange failed"}, status=400)

            tokens = await response.json()

    if not _GOOGLE_AVAILABLE:
        return web.json_response({"error": "Google client libraries are not installed"}, status=500)

    scopes = [scope for scope in (tokens.get("scope") or "").split() if scope]
    creds = Credentials(
        token=tokens.get("access_token"),
        refresh_token=tokens.get("refresh_token"),
        token_uri=token_url,
        client_id=settings.google_client_id,
        client_secret=settings.google_client_secret,
        scopes=scopes or None,
    )

    token_file = token_path()
    token_file.parent.mkdir(parents=True, exist_ok=True)
    token_file.write_text(creds.to_json())

    print(f"🔐 [BACKEND] Google OAuth tokens saved successfully")

    raise web.HTTPFound('/auth/success')


async def handle_auth_success(request):
    """Show OAuth success page."""
    html = """
    <!DOCTYPE html>
    <html>
    <head>
        <title>Google Connected - JARVIS</title>
        <style>
            body {
                font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
                background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
                color: white;
                display: flex;
                justify-content: center;
                align-items: center;
                min-height: 100vh;
                margin: 0;
            }
            .container {
                text-align: center;
                padding: 2rem;
            }
            .success-icon {
                font-size: 4rem;
                margin-bottom: 1rem;
            }
            h1 {
                font-size: 2rem;
                margin-bottom: 0.5rem;
            }
            p {
                opacity: 0.9;
                margin-bottom: 2rem;
            }
            .btn {
                background: white;
                color: #667eea;
                padding: 0.75rem 1.5rem;
                border-radius: 8px;
                text-decoration: none;
                font-weight: 600;
                display: inline-block;
            }
        </style>
    </head>
    <body>
        <div class="container">
            <div class="success-icon">✅</div>
            <h1>Google Account Connected!</h1>
            <p>Your Gmail and Google Calendar are now linked to JARVIS.</p>
            <a href="/" class="btn">Return to JARVIS</a>
        </div>
    </body>
    </html>
    """
    return web.Response(text=html, content_type='text/html')
