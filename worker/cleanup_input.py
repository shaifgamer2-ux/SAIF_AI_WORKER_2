"""Best-effort removal of the job's uploaded source archive (never its output)."""
import os


def main():
    import requests
    base = os.environ["FIREBASE_DB_URL"].strip().rstrip("/")
    secret = os.environ["FIREBASE_DB_SECRET"].strip()
    user = requests.utils.quote(os.environ["USER_ID"].strip(), safe="")
    job = requests.utils.quote(os.environ["JOB_ID"].strip(), safe="")
    auth = requests.utils.quote(secret, safe="")
    url = f"{base}/jobs/{user}/{job}.json?auth={auth}"
    response = requests.get(url, timeout=20)
    response.raise_for_status()
    record = response.json() or {}
    payload = record.get("payload") if isinstance(record, dict) else None
    data = {**record, **payload} if isinstance(payload, dict) else (record if isinstance(record, dict) else {})
    source_id = next((data.get(key) for key in (
        "input_file_id", "inputFileId", "sourceZipFileId", "source_zip_file_id",
        "source_file_id", "sourceFileId", "uploaded_archive_id", "uploadedArchiveId",
    ) if data.get(key)), None)
    output_ids = {str(data.get(key)) for key in (
        "fileId", "outputFileId", "file_id", "output_file_id", "outputFileId",
    ) if data.get(key)}
    if not source_id or str(source_id) in output_ids:
        return
    token_response = requests.post("https://oauth2.googleapis.com/token", data={
        "client_id": os.environ["GDRIVE_CLIENT_ID"].strip(),
        "client_secret": os.environ["GDRIVE_CLIENT_SECRET"].strip(),
        "refresh_token": os.environ["GDRIVE_REFRESH_TOKEN"].strip(),
        "grant_type": "refresh_token",
    }, timeout=20)
    token_response.raise_for_status()
    bearer = token_response.json()["access_token"]
    drive_url = "https://www.googleapis.com/drive/v3/files/" + requests.utils.quote(str(source_id), safe="")
    deleted = requests.delete(drive_url, headers={"Authorization": f"Bearer {bearer}"}, timeout=20)
    if deleted.status_code not in (200, 204, 404):
        deleted.raise_for_status()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        # Cleanup is best-effort and must never mask the task result or lock cleanup.
        pass
