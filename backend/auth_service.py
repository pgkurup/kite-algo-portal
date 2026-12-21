import json
import os
from urllib.parse import urlparse, parse_qs
import pyotp
import requests
from fastapi import HTTPException
from kiteconnect import KiteConnect
from config import SESSION_FILE, CREDS_FILE
from config import SESSION_FILE, CREDS_FILE, MOCK_BROKER_URL


def save_credentials(updates: dict):
    existing = load_credentials()
    for k, v in updates.items():
        if v is not None and str(v) != "":
            # Preserve exact password characters; strip whitespace from IDs/keys
            existing[k] = str(v) if k == "password" else str(v).strip()
    CREDS_FILE.write_text(json.dumps(existing, indent=2))
    try:
        os.chmod(CREDS_FILE, 0o600)
    except Exception:
        pass


def load_credentials() -> dict:
    if not CREDS_FILE.exists():
        return {}
    try:
        return json.loads(CREDS_FILE.read_text())
    except Exception:
        return {}


def save_session(api_key: str, access_token: str):
    SESSION_FILE.write_text(
        json.dumps({"api_key": api_key, "access_token": access_token}, indent=2)
    )
    try:
        os.chmod(SESSION_FILE, 0o600)
    except Exception:
        pass


def load_session() -> dict | None:
    if not SESSION_FILE.exists():
        return None
    try:
        return json.loads(SESSION_FILE.read_text())
    except Exception:
        return None


def clear_session():
    if SESSION_FILE.exists():
        SESSION_FILE.unlink()


def get_kite_client(force_live: bool = False) -> KiteConnect:
    # Lazy import avoids circular dependency with oms.py
    from oms import get_trading_mode

    mode = "LIVE" if force_live else get_trading_mode()
    if mode == "MOCK":
        kite = KiteConnect(api_key="mock_api_key", root=MOCK_BROKER_URL)
        kite.set_access_token("mock_access_token")
        return kite

    session = load_session()
    if not session or not session.get("api_key") or not session.get("access_token"):
        raise HTTPException(status_code=401, detail="No active Zerodha session found.")
    kite = KiteConnect(api_key=session["api_key"])
    kite.set_access_token(session["access_token"])
    return kite


def perform_headless_kite_login(
    api_key: str,
    api_secret: str,
    user_id: str,
    password: str,
    totp_secret: str = "",
    otp_code: str = "",
) -> str:
    """Performs browserless Zerodha login using either a TOTP secret key or a 6-digit OTP."""
    host = "kite." + "zerodha.com"
    connect_login_url = f"https://{host}/connect/login"
    api_login_url = f"https://{host}/api/login"
    api_twofa_url = f"https://{host}/api/twofa"

    clean_user_id = user_id.strip().upper()

    http = requests.Session()
    http.headers.update(
        {
            "User-Agent": (
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept": "application/json, text/plain, */*",
            "Origin": f"https://{host}",
            "Referer": f"{connect_login_url}?v=3&api_key={api_key}",
            "X-Kite-Version": "3",
        }
    )

    # 1. Initialize Kite Connect login session cookies & capture sess_id
    login_page = http.get(
        f"{connect_login_url}?v=3&api_key={api_key}",
        allow_redirects=True,
    )
    sess_id = parse_qs(urlparse(login_page.url).query).get("sess_id", [None])[0]
    if sess_id:
        http.headers.update({"Referer": login_page.url})

    # 2. Submit User ID and Password
    res_login = http.post(
        api_login_url,
        data={
            "user_id": clean_user_id,
            "password": password,
            "source": "web",
        },
    ).json()

    if res_login.get("status") != "success":
        raise ValueError(res_login.get("message", "User ID or Password rejected."))

    request_id = res_login["data"]["request_id"]

    # 3. Determine 6-digit 2FA code
    clean_otp = otp_code.strip()
    if clean_otp:
        if not (clean_otp.isdigit() and len(clean_otp) == 6):
            raise ValueError("Manual OTP must be a 6-digit number.")
        twofa_code = clean_otp
    elif totp_secret.strip():
        twofa_code = pyotp.TOTP(totp_secret.replace(" ", "").upper()).now()
    else:
        raise ValueError("Provide either a 6-digit OTP or a TOTP Secret Key.")

    res_twofa = http.post(
        api_twofa_url,
        data={
            "user_id": clean_user_id,
            "request_id": request_id,
            "twofa_value": twofa_code,
            "twofa_type": "totp",
        },
    ).json()

    if res_twofa.get("status") != "success":
        raise ValueError(res_twofa.get("message", "TOTP 2FA verification failed."))

    # 4. Follow Zerodha's internal redirects until request_token appears in Location
    next_url = f"{connect_login_url}?v=3&api_key={api_key}"
    if sess_id:
        next_url += f"&sess_id={sess_id}"

    request_token = None
    location = ""
    status_code = 0
    for _ in range(5):
        redirect_res = http.get(next_url, allow_redirects=False)
        status_code = redirect_res.status_code
        location = redirect_res.headers.get("Location", "")
        if not location:
            break
        if location.startswith("/"):
            location = f"https://{host}{location}"

        parsed_loc = urlparse(location)
        request_token = parse_qs(parsed_loc.query).get("request_token", [None])[0]
        if request_token:
            break
        next_url = location

    if not request_token:
        raise ValueError(
            f"Could not extract request_token. Last Location: '{location}' (status {status_code})"
        )

    # 5. Exchange request_token for access_token via official SDK
    kite = KiteConnect(api_key=api_key)
    session_data = kite.generate_session(request_token, api_secret=api_secret)
    return session_data["access_token"]
