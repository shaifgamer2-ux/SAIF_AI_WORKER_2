"""Persist sanitized failure diagnostics to the Firebase job record."""
import os
import time
import requests
from diagnostics import actionable_log, summary

base = os.environ["FIREBASE_DB_URL"].strip().rstrip("/")
secret = os.environ["FIREBASE_DB_SECRET"].strip()
user_id = requests.utils.quote(os.environ["USER_ID"].strip(), safe="")
job_id = requests.utils.quote(os.environ["JOB_ID"].strip(), safe="")
url = f"{base}/jobs/{user_id}/{job_id}.json?auth={requests.utils.quote(secret, safe='')}"
log = actionable_log()
payload = {"status": "failed", "error_summary": summary(log), "error_log": log[:5000], "updated_at": int(time.time())}
response = requests.patch(url, json=payload, timeout=20)
response.raise_for_status()
