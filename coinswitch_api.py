import os, time, urllib.parse, urllib.request, urllib.error, json
from cryptography.hazmat.primitives.asymmetric import ed25519

BASE = "https://coinswitch.co"

def signed_request(method, path, base=BASE):
    api_key = os.getenv("COINSWITCH_API_KEY", "")
    secret_hex = os.getenv("COINSWITCH_SECRET_KEY", "")
    if not api_key or not secret_hex:
        raise RuntimeError("CoinSwitch API credentials are not configured in Render environment")
    secret = bytes.fromhex(secret_hex)
    if len(secret) != 32:
        raise RuntimeError("CoinSwitch secret key format is invalid")
    epoch = str(int(time.time() * 1000))
    message = method.upper() + urllib.parse.unquote_plus(path) + epoch
    signature = ed25519.Ed25519PrivateKey.from_private_bytes(secret).sign(message.encode()).hex()
    headers = {
        "Content-Type": "application/json",
        "X-AUTH-APIKEY": api_key,
        "X-AUTH-SIGNATURE": signature,
        "X-AUTH-EPOCH": epoch,
    }
    req = urllib.request.Request(base + path, headers=headers, method=method.upper())
    with urllib.request.urlopen(req, timeout=15) as response:
        return response.status, json.loads(response.read().decode())

def validate_keys():
    return signed_request("GET", "/trade/api/v2/validate/keys")


HFT_BASE = "https://dma.coinswitch.co"

def check_options_access():
    """Read-only probe for the allowlisted CoinSwitch HFT Options API; never submits orders."""
    path = "/v5/market/instruments-info?category=option&limit=1"
    try:
        status, payload = signed_request("GET", path, base=HFT_BASE)
        code = payload.get("retCode") if isinstance(payload, dict) else None
        result = payload.get("result") if isinstance(payload, dict) else {}
        rows = result.get("list") if isinstance(result, dict) else []
        enabled = status == 200 and code == 0
        return {
            "enabled": enabled,
            "http_status": status,
            "contract_count_sample": len(rows) if isinstance(rows, list) else 0,
            "message": "CoinSwitch Options API access verified (read-only)." if enabled else str((payload or {}).get("retMsg") or "CoinSwitch Options API access not verified.")[:180],
            "source": "CoinSwitch HFT Options API",
            "orders_submitted": False,
        }
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        try:
            payload = json.loads(detail)
            message = str(payload.get("retMsg") or payload.get("message") or detail)[:180]
        except Exception:
            message = detail[:180]
        return {
            "enabled": False, "http_status": exc.code,
            "contract_count_sample": 0, "message": message,
            "source": "CoinSwitch HFT Options API", "orders_submitted": False,
        }
    except Exception as exc:
        return {
            "enabled": False, "http_status": None,
            "contract_count_sample": 0, "message": str(exc)[:180],
            "source": "CoinSwitch HFT Options API", "orders_submitted": False,
        }
