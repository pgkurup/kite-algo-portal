import json
from pathlib import Path
from urllib.parse import urlparse, parse_qs
import pyotp
import requests
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse
from pydantic import BaseModel
from kiteconnect import KiteConnect
from signals_scanner import scan_nifty100_crossovers


app = FastAPI(title="Kite Connect Portal API")

FRONTEND_URL = "http://localhost:5173"

app.add_middleware(
    CORSMiddleware,
    allow_origins=[FRONTEND_URL],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

DATA_DIR = Path("/app/data")
DATA_DIR.mkdir(parents=True, exist_ok=True)
SESSION_FILE = DATA_DIR / "session.json"
CREDS_FILE = DATA_DIR / "credentials.json"


class AutoLoginRequest(BaseModel):
    api_key: str | None = None
    api_secret: str | None = None
    user_id: str | None = None
    password: str | None = None
    totp_secret: str | None = None
    otp_code: str | None = None  # <-- ADD THIS LINE



class BrowserCredsRequest(BaseModel):
    api_key: str | None = None
    api_secret: str | None = None


def save_credentials(updates: dict):
    existing = load_credentials()
    for k, v in updates.items():
        if v and str(v).strip():
            existing[k] = str(v).strip()
    CREDS_FILE.write_text(json.dumps(existing, indent=2))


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


def load_session():
    if not SESSION_FILE.exists():
        return None
    try:
        return json.loads(SESSION_FILE.read_text())
    except Exception:
        return None


def get_kite_client() -> KiteConnect:
    session = load_session()
    if not session or not session.get("api_key") or not session.get("access_token"):
        raise HTTPException(status_code=401, detail="No active session found.")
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
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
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

    # 3. Use manual 6-digit OTP if provided, otherwise generate from TOTP secret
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

    # 4. Trigger OAuth redirect without following it to intercept request_token
    # 4. Follow Zerodha's internal redirects until request_token appears in Location
    next_url = f"{connect_login_url}?v=3&api_key={api_key}"
    if sess_id:
        next_url += f"&sess_id={sess_id}"

    request_token = None
    for _ in range(5):
        redirect_res = http.get(next_url, allow_redirects=False)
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
            f"Could not extract request_token. Last redirect Location: '{location}' (status {redirect_res.status_code})"
        )

    # 5. Exchange request_token for access_token via official SDK
    kite = KiteConnect(api_key=api_key)
    session_data = kite.generate_session(request_token, api_secret=api_secret)
    return session_data["access_token"]





@app.get("/api/session")
def check_session():
    creds = load_credentials()
    has_api_creds = bool(creds.get("api_key") and creds.get("api_secret"))
    has_login_creds = all(
        creds.get(k) for k in ("api_key", "api_secret", "user_id", "password")
    )
    has_auto_creds = has_login_creds and bool(creds.get("totp_secret"))

    try:
        kite = get_kite_client()
        profile = kite.profile()
        return {
            "authenticated": True,
            "user_id": profile.get("user_id"),
            "has_api_creds": has_api_creds,
            "has_login_creds": has_login_creds,
            "has_auto_creds": has_auto_creds,
            "api_key": creds.get("api_key", ""),
        }
    except Exception:
        return {
            "authenticated": False,
            "has_api_creds": has_api_creds,
            "has_login_creds": has_login_creds,
            "has_auto_creds": has_auto_creds,
            "api_key": creds.get("api_key", ""),
            "user_id": creds.get("user_id", ""),
        }




@app.post("/api/auto-login")
def auto_login(payload: AutoLoginRequest):
    saved = load_credentials()
    api_key = (payload.api_key or saved.get("api_key") or "").strip()
    api_secret = (payload.api_secret or saved.get("api_secret") or "").strip()
    user_id = (payload.user_id or saved.get("user_id") or "").strip().upper()
    password = (payload.password or saved.get("password") or "").strip()
    totp_secret = (payload.totp_secret or saved.get("totp_secret") or "").strip()
    otp_code = (payload.otp_code or "").strip()

    if not all([api_key, api_secret, user_id, password]):
        raise HTTPException(
            status_code=400,
            detail="API Key, API Secret, User ID, and Password are required.",
        )

    if not otp_code and not totp_secret:
        raise HTTPException(
            status_code=400,
            detail="Provide either a 6-digit OTP or a TOTP Secret Key.",
        )

    try:
        access_token = perform_headless_kite_login(
            api_key=api_key,
            api_secret=api_secret,
            user_id=user_id,
            password=password,
            totp_secret=totp_secret,
            otp_code=otp_code,
        )
        save_credentials(
            {
                "api_key": api_key,
                "api_secret": api_secret,
                "user_id": user_id,
                "password": password,
                "totp_secret": payload.totp_secret or "",
            }
        )
        save_session(api_key, access_token)
        return {"status": "success", "message": "Headless authentication successful"}
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Auto-Login Failed: {str(e)}")


@app.post("/api/login-url")
def prepare_browser_login(payload: BrowserCredsRequest):
    """Mode 2 (Step A): Saves API Key/Secret if provided and returns official Zerodha login URL."""
    saved = load_credentials()
    api_key = (payload.api_key or saved.get("api_key") or "").strip()
    api_secret = (payload.api_secret or saved.get("api_secret") or "").strip()

    if not api_key or not api_secret:
        raise HTTPException(
            status_code=400, detail="API Key and API Secret are required for browser login."
        )

    save_credentials({"api_key": api_key, "api_secret": api_secret})
    kite = KiteConnect(api_key=api_key)
    return {"login_url": kite.login_url()}


@app.get("/api/callback")
def kite_callback(request_token: str | None = None, status: str | None = None):
    """Mode 2 (Step B): Official OAuth redirect receiver from Zerodha."""
    if status != "success" or not request_token:
        return RedirectResponse(url=f"{FRONTEND_URL}?error=login_failed")

    creds = load_credentials()
    api_key = creds.get("api_key")
    api_secret = creds.get("api_secret")

    if not api_key or not api_secret:
        return RedirectResponse(url=f"{FRONTEND_URL}?error=missing_credentials")

    try:
        kite = KiteConnect(api_key=api_key)
        data = kite.generate_session(request_token, api_secret=api_secret)
        save_session(api_key, data["access_token"])
        return RedirectResponse(url=FRONTEND_URL)
    except Exception:
        return RedirectResponse(url=f"{FRONTEND_URL}?error=token_exchange_failed")


@app.get("/api/profile")
def get_profile():
    try:
        kite = get_kite_client()
        profile = kite.profile()
        return {
            "user_name": profile.get("user_name"),
            "user_id": profile.get("user_id"),
            "products": profile.get("products", []),
            "exchanges": profile.get("exchanges", []),
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=401, detail=f"Session expired or invalid: {str(e)}")


@app.post("/api/logout")
def logout():
    if SESSION_FILE.exists():
        SESSION_FILE.unlink()
    return {"status": "logged_out"}

@app.get("/api/signals")
def get_sma_signals(
    short_sma: int = 6,
    long_sma: int = 30,
    lookback_days: int = 15,
    max_stocks: int = 100,
):
    """Scans Nifty 100 constituents for SMA crossovers ranked by most recent date."""
    try:
        kite = get_kite_client()
        return scan_nifty100_crossovers(
            kite=kite,
            short_sma=short_sma,
            long_sma=long_sma,
            lookback_days=lookback_days,
            max_stocks=max_stocks,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Signal scan failed: {str(e)}")
