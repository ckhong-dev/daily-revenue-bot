import os
import re
import io
import csv
import gzip
import json
import base64
import zipfile
from datetime import datetime, timedelta, timezone

import jwt
import requests
from dotenv import load_dotenv
from google.oauth2 import service_account
from google.cloud import storage
from googleapiclient.discovery import build


load_dotenv()


# =========================
# ENV
# =========================
SLACK_WEBHOOK_URL = os.getenv("SLACK_WEBHOOK_URL", "").strip()

APPSTORE_ISSUER_ID = os.getenv("APPSTORE_ISSUER_ID", "").strip()
APPSTORE_KEY_ID = os.getenv("APPSTORE_KEY_ID", "").strip()
APPSTORE_VENDOR_NUMBER = os.getenv("APPSTORE_VENDOR_NUMBER", "").strip()
APPSTORE_PRIVATE_KEY_PATH = os.getenv("APPSTORE_PRIVATE_KEY_PATH", "").strip()

GOOGLE_SERVICE_ACCOUNT_FILE = os.getenv("GOOGLE_SERVICE_ACCOUNT_FILE", "").strip()
GOOGLE_DELEGATED_USER = os.getenv("GOOGLE_DELEGATED_USER", "").strip()
GOOGLE_PLAY_BUCKET = os.getenv("GOOGLE_PLAY_BUCKET", "pubsite_prod_9007450408112521222").strip()

STATE_FILE = os.getenv("STATE_FILE", "combined_revenue_state.json").strip()


# =========================
# Common
# =========================
def validate_env():
    required = {
        "SLACK_WEBHOOK_URL": SLACK_WEBHOOK_URL,
        "APPSTORE_ISSUER_ID": APPSTORE_ISSUER_ID,
        "APPSTORE_KEY_ID": APPSTORE_KEY_ID,
        "APPSTORE_VENDOR_NUMBER": APPSTORE_VENDOR_NUMBER,
        "APPSTORE_PRIVATE_KEY_PATH": APPSTORE_PRIVATE_KEY_PATH,
        "GOOGLE_SERVICE_ACCOUNT_FILE": GOOGLE_SERVICE_ACCOUNT_FILE,
        "GOOGLE_DELEGATED_USER": GOOGLE_DELEGATED_USER,
    }

    missing = [k for k, v in required.items() if not v]
    if missing:
        raise ValueError(f"Missing environment variables: {', '.join(missing)}")

    if not os.path.exists(APPSTORE_PRIVATE_KEY_PATH):
        raise FileNotFoundError(
            f"App Store private key file not found: {APPSTORE_PRIVATE_KEY_PATH}"
        )

    if not os.path.exists(GOOGLE_SERVICE_ACCOUNT_FILE):
        raise FileNotFoundError(
            f"Google service account file not found: {GOOGLE_SERVICE_ACCOUNT_FILE}"
        )


def load_state():
    if not os.path.exists(STATE_FILE):
        return {}
    with open(STATE_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def get_target_report_date():
    # App Store는 T-2가 안정적, Google Play도 동일하게 맞춤
    return (datetime.now(timezone.utc) - timedelta(days=2)).strftime("%Y-%m-%d")


# =========================
# App Store
# =========================
def create_appstore_jwt():
    with open(APPSTORE_PRIVATE_KEY_PATH, "r", encoding="utf-8") as f:
        private_key = f.read().strip()

    now = datetime.now(timezone.utc)

    payload = {
        "iss": APPSTORE_ISSUER_ID,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=10)).timestamp()),
        "aud": "appstoreconnect-v1",
    }

    headers = {
        "alg": "ES256",
        "kid": APPSTORE_KEY_ID,
        "typ": "JWT",
    }

    return jwt.encode(payload, private_key, algorithm="ES256", headers=headers)


def download_appstore_sales_report(report_date: str) -> str:
    token = create_appstore_jwt()

    url = "https://api.appstoreconnect.apple.com/v1/salesReports"
    params = {
        "filter[frequency]": "DAILY",
        "filter[reportDate]": report_date,
        "filter[reportType]": "SALES",
        "filter[reportSubType]": "SUMMARY",
        "filter[vendorNumber]": APPSTORE_VENDOR_NUMBER,
        "filter[version]": "1_0",
    }
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/a-gzip",
    }

    response = requests.get(url, headers=headers, params=params, timeout=60)
    if response.status_code != 200:
        raise RuntimeError(
            f"App Store sales report error: {response.status_code} {response.text}"
        )

    with gzip.GzipFile(fileobj=io.BytesIO(response.content)) as gz:
        return gz.read().decode("utf-8")


def get_exchange_rates():
    response = requests.get("https://open.er-api.com/v6/latest/USD", timeout=30)
    response.raise_for_status()
    data = response.json()

    if data.get("result") != "success":
        raise RuntimeError(f"Exchange rate API error: {data}")

    rates = data.get("rates")
    if not rates or "KRW" not in rates:
        raise RuntimeError(f"Invalid exchange rate response: {data}")

    return rates


def convert_to_krw(amount: float, currency: str, usd_rates: dict) -> float:
    currency = (currency or "").strip()

    if currency == "KRW":
        return amount

    if currency not in usd_rates:
        return 0.0

    krw_per_usd = usd_rates["KRW"]
    currency_per_usd = usd_rates[currency]

    if not currency_per_usd:
        return 0.0

    return amount * (krw_per_usd / currency_per_usd)


def calculate_appstore_revenue_krw(report_text: str) -> int:
    reader = csv.DictReader(io.StringIO(report_text), delimiter="\t")
    usd_rates = get_exchange_rates()

    total_krw = 0.0

    for row in reader:
        proceeds_raw = row.get("Developer Proceeds")
        currency = row.get("Currency of Proceeds")

        if not proceeds_raw:
            continue

        try:
            proceeds = float(proceeds_raw)
        except (ValueError, TypeError):
            continue

        if proceeds <= 0:
            continue

        total_krw += convert_to_krw(proceeds, currency, usd_rates)

    return round(total_krw)


def get_appstore_revenue(report_date: str) -> int:
    report_text = download_appstore_sales_report(report_date)
    return calculate_appstore_revenue_krw(report_text)


# =========================
# Google Play
# =========================
def get_storage_client():
    return storage.Client.from_service_account_json(GOOGLE_SERVICE_ACCOUNT_FILE)


def get_googleplay_revenue(report_date: str) -> int:
    """
    Google Play earnings 버킷에서 해당 월의 zip 파일을 다운로드 후
    Transaction Date 기준으로 당일 순매출(Charge + Google fee 합산) 반환.
    파일명 예시: earnings_202603_XXXXXXXXXXXXXXXXX.zip
    """
    yyyymm = datetime.strptime(report_date, "%Y-%m-%d").strftime("%Y%m")
    prefix = f"earnings/earnings_{yyyymm}_"

    client = get_storage_client()
    bucket = client.bucket(GOOGLE_PLAY_BUCKET)
    blobs = list(bucket.list_blobs(prefix=prefix))

    if not blobs:
        print(f"[Google Play] No earnings file found for {yyyymm}")
        return 0

    # 같은 달에 파일이 여러 개일 경우 가장 최신 파일 사용
    blobs.sort(key=lambda b: b.name)
    blob = blobs[-1]

    zip_bytes = blob.download_as_bytes()

    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        csv_name = next((n for n in zf.namelist() if n.endswith(".csv")), None)
        if not csv_name:
            raise RuntimeError(f"[Google Play] No CSV in zip: {blob.name}")
        csv_text = zf.read(csv_name).decode("utf-8")

    reader = csv.DictReader(io.StringIO(csv_text))
    total_krw = 0.0

    for row in reader:
        tx_date_raw = row.get("Transaction Date", "").strip()
        amount_raw = row.get("Amount (Merchant Currency)", "").strip()
        merchant_currency = row.get("Merchant Currency", "KRW").strip()
        tx_type = row.get("Transaction Type", "").strip()

        # Charge(매출) 및 Google fee(수수료, 음수) 모두 합산 → 순매출
        if tx_type not in ("Charge", "Google fee"):
            continue

        # Transaction Date 형식: "Jul 25, 2024" → 파싱 후 비교
        try:
            tx_date = datetime.strptime(tx_date_raw, "%b %d, %Y").strftime("%Y-%m-%d")
        except ValueError:
            continue

        if tx_date != report_date:
            continue

        try:
            amount = float(amount_raw)
        except (ValueError, TypeError):
            continue

        if merchant_currency == "KRW":
            total_krw += amount
        else:
            usd_rates = get_exchange_rates()
            total_krw += convert_to_krw(amount, merchant_currency, usd_rates)

    return round(total_krw)


# =========================
# Gmail via Service Account
# =========================
def get_gmail_service():
    credentials = service_account.Credentials.from_service_account_file(
        GOOGLE_SERVICE_ACCOUNT_FILE,
        scopes=["https://www.googleapis.com/auth/gmail.readonly"],
    )

    delegated_credentials = credentials.with_subject(GOOGLE_DELEGATED_USER)

    return build("gmail", "v1", credentials=delegated_credentials, cache_discovery=False)


def decode_message_part(data):
    if not data:
        return ""
    decoded = base64.urlsafe_b64decode(data.encode("utf-8"))
    return decoded.decode("utf-8", errors="ignore")


def html_to_text(html):
    html = re.sub(r"<br\s*/?>", "\n", html, flags=re.I)
    html = re.sub(r"</p>", "\n", html, flags=re.I)
    html = re.sub(r"<[^>]+>", " ", html)
    html = re.sub(r"&nbsp;", " ", html, flags=re.I)
    html = re.sub(r"\s+", " ", html)
    return html.strip()


def extract_text_from_payload(payload):
    mime_type = payload.get("mimeType", "")
    body = payload.get("body", {})
    data = body.get("data")

    if mime_type == "text/plain" and data:
        return decode_message_part(data)

    if mime_type == "text/html" and data:
        return html_to_text(decode_message_part(data))

    texts = []
    for part in payload.get("parts", []):
        text = extract_text_from_payload(part)
        if text:
            texts.append(text)

    return "\n".join(texts).strip()


def parse_toss_email_date(text: str):
    compact = re.sub(r"\s+", " ", text).strip()

    patterns = [
        r"매출일\s*([0-9]{4}-[0-9]{2}-[0-9]{2})",
        r"매출일.*?([0-9]{4}-[0-9]{2}-[0-9]{2})",
        r"정산일\s*([0-9]{4}-[0-9]{2}-[0-9]{2})",
        r"정산일.*?([0-9]{4}-[0-9]{2}-[0-9]{2})",
    ]

    for pattern in patterns:
        match = re.search(pattern, compact)
        if match:
            return match.group(1)

    return None


def parse_toss_email_revenue(text: str):
    compact = re.sub(r"\s+", " ", text).strip()

    match = re.search(
        r"매출액\s*([0-9]{1,3}(?:,[0-9]{3})*)원\s*PG이용료",
        compact,
    )
    if match:
        return int(match.group(1).replace(",", ""))

    match = re.search(
        r"상점아이디\(MID\)\s*매출액\s*PG이용료\s*PG부가세\s*당일 정산액\s*[A-Za-z0-9_\-]+\s*([0-9]{1,3}(?:,[0-9]{3})*)원\s*[0-9,]+원\s*[0-9,]+원\s*[0-9,]+원",
        compact,
    )
    if match:
        return int(match.group(1).replace(",", ""))

    match = re.search(
        r"[A-Za-z0-9_\-]+\s*([0-9]{1,3}(?:,[0-9]{3})*)원\s*([0-9]{1,3}(?:,[0-9]{3})*)원\s*([0-9]{1,3}(?:,[0-9]{3})*)원\s*([0-9]{1,3}(?:,[0-9]{3})*)원",
        compact,
    )
    if match:
        return int(match.group(1).replace(",", ""))

    return None


def search_recent_toss_emails(service):
    query = 'from:settlement.tosspayments.com newer_than:5d'
    result = service.users().messages().list(
        userId="me",
        q=query,
        maxResults=30,
    ).execute()

    return result.get("messages", [])


def find_latest_toss_revenue_email(service, target_report_date: str):
    messages = search_recent_toss_emails(service)
    candidates = []

    for msg in messages:
        msg_id = msg["id"]

        full = service.users().messages().get(
            userId="me",
            id=msg_id,
            format="full",
        ).execute()

        payload = full.get("payload", {})
        headers = payload.get("headers", [])
        internal_ts = int(full.get("internalDate", "0"))

        subject = ""
        for h in headers:
            if h.get("name", "").lower() == "subject":
                subject = h.get("value", "")
                break

        text = extract_text_from_payload(payload)
        email_date = parse_toss_email_date(text)
        revenue_krw = parse_toss_email_revenue(text)

        if revenue_krw is None:
            continue

        if email_date and email_date != target_report_date:
            continue

        candidates.append(
            {
                "id": msg_id,
                "subject": subject,
                "internal_ts": internal_ts,
                "email_date": email_date,
                "revenue_krw": revenue_krw,
            }
        )

    if not candidates:
        return None

    candidates.sort(key=lambda x: x["internal_ts"], reverse=True)
    return candidates[0]


def get_website_revenue(target_report_date: str):
    service = get_gmail_service()
    latest = find_latest_toss_revenue_email(service, target_report_date)

    if not latest:
        return None

    return latest


# =========================
# Slack
# =========================
def send_slack_combined_message(
    report_date: str,
    appstore_revenue: int,
    googleplay_revenue: int,
    website_revenue: int,
):
    total_revenue = appstore_revenue + googleplay_revenue + website_revenue

    message = {
        "text": (
            f"📊 Daily Revenue\n\n"
            f"Date: {report_date}\n\n"
            f"🍎 App Store:    ₩{appstore_revenue:,.0f}\n"
            f"▶️  Google Play:  ₩{googleplay_revenue:,.0f}\n"
            f"🌐 Website:      ₩{website_revenue:,.0f}\n\n"
            f"💰 Total:        ₩{total_revenue:,.0f}"
        )
    }

    response = requests.post(SLACK_WEBHOOK_URL, json=message, timeout=30)
    if response.status_code != 200:
        raise RuntimeError(f"Slack send failed: {response.status_code} {response.text}")


# =========================
# Main
# =========================
def main():
    validate_env()
    state = load_state()

    report_date = get_target_report_date()

    if state.get("last_sent_report_date") == report_date:
        print(f"Already sent for report_date={report_date}. Skip.")
        return

    appstore_revenue = get_appstore_revenue(report_date)
    googleplay_revenue = get_googleplay_revenue(report_date)
    website_data = get_website_revenue(report_date)

    if not website_data:
        raise RuntimeError(f"No valid Toss revenue email found for report_date={report_date}")

    send_slack_combined_message(
        report_date=report_date,
        appstore_revenue=appstore_revenue,
        googleplay_revenue=googleplay_revenue,
        website_revenue=website_data["revenue_krw"],
    )

    state["last_sent_report_date"] = report_date
    state["last_website_message_id"] = website_data["id"]
    save_state(state)

    print(
        {
            "report_date": report_date,
            "appstore_revenue": appstore_revenue,
            "googleplay_revenue": googleplay_revenue,
            "website_revenue": website_data["revenue_krw"],
            "website_subject": website_data["subject"],
            "website_email_date": website_data["email_date"],
        }
    )


if __name__ == "__main__":
    main()
