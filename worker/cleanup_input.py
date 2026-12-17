"""Best-effort cleanup of source archives and stale worker intermediates."""
import datetime
import os

TEMP_PREFIXES = ("beat-", "test-trim-", "audio_mixed", "upi_motion", "input-",
                 "bundle", "clip-", "scene-", "temp-")
TEMP_SUFFIXES = (".wav", ".html")


def _drive_headers():
    import requests
    token_response = requests.post("https://oauth2.googleapis.com/token", data={
        "client_id": os.environ["GDRIVE_CLIENT_ID"].strip(),
        "client_secret": os.environ["GDRIVE_CLIENT_SECRET"].strip(),
        "refresh_token": os.environ["GDRIVE_REFRESH_TOKEN"].strip(),
        "grant_type": "refresh_token",
    }, timeout=20)
    token_response.raise_for_status()
    return {"Authorization": f"Bearer {token_response.json()['access_token']}"}


def main():
    import requests
    base = os.environ["FIREBASE_DB_URL"].strip().rstrip("/")
    secret = requests.utils.quote(os.environ["FIREBASE_DB_SECRET"].strip(), safe="")
    user = requests.utils.quote(os.environ["USER_ID"].strip(), safe="")
    job = requests.utils.quote(os.environ["JOB_ID"].strip(), safe="")
    response = requests.get(f"{base}/jobs/{user}/{job}.json?auth={secret}", timeout=20)
    response.raise_for_status()
    record = response.json() or {}
    payload = record.get("payload") if isinstance(record, dict) else None
    data = {**record, **payload} if isinstance(payload, dict) else (record if isinstance(record, dict) else {})

    output_ids = {str(data.get(key)) for key in (
        "fileId", "outputFileId", "file_id", "output_file_id",
    ) if data.get(key)}
    source_id = next((data.get(key) for key in (
        "input_file_id", "inputFileId", "sourceZipFileId", "source_zip_file_id",
        "source_file_id", "sourceFileId", "uploaded_archive_id", "uploadedArchiveId",
    ) if data.get(key)), None)
    headers = _drive_headers()
    delete_ids = set()
    if source_id and str(source_id) not in output_ids:
        delete_ids.add(str(source_id))

    # The configured Drive folder is the worker's staging folder. Sweep only
    # recognizable intermediate names/files older than two hours; never outputs.
    folder = os.environ.get("GDRIVE_FOLDER_ID", "").strip()
    if folder:
        url = "https://www.googleapis.com/drive/v3/files"
        params = {"q": f"'{folder}' in parents and trashed = false",
                 "fields": "files(id,name,modifiedTime,mimeType)", "pageSize": 1000,
                 "supportsAllDrives": "true", "includeItemsFromAllDrives": "true"}
        cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=2)
        while True:
            listing = requests.get(url, headers=headers, params=params, timeout=30)
            listing.raise_for_status()
            body = listing.json()
            for item in body.get("files", []):
                file_id, name = str(item.get("id", "")), item.get("name", "").lower()
                if not file_id or file_id in output_ids:
                    continue
                modified = item.get("modifiedTime")
                if not modified:
                    continue
                timestamp = datetime.datetime.fromisoformat(modified.replace("Z", "+00:00"))
                if timestamp >= cutoff:
                    continue
                if name.startswith(TEMP_PREFIXES) or name.endswith(TEMP_SUFFIXES):
                    delete_ids.add(file_id)
            token = body.get("nextPageToken")
            if not token:
                break
            params["pageToken"] = token

    for file_id in delete_ids:
        deleted = requests.delete(
            "https://www.googleapis.com/drive/v3/files/" + requests.utils.quote(file_id, safe=""),
            headers=headers, timeout=20,
        )
        if deleted.status_code not in (200, 204, 404):
            deleted.raise_for_status()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        # Cleanup is best-effort and must not mask task failure or lock cleanup.
        pass
