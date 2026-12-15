"""Safe, bounded diagnostics shared by the worker and its failure handler."""
import os
import re

LOG_PATH = os.environ.get("SAIF_JOB_LOG", "/tmp/saif_job_run.log")
MAX_ERROR_LOG = 5000

# Redact credentials and URLs before anything is persisted to Firebase.
REDACTIONS = [
    (re.compile(r"(?i)\bBearer\s+[^\s\"'<>]+"), "[REDACTED]"),
    (re.compile(r"(?i)(?:access_token|refresh_token|client_secret|api[_-]?key|token|auth)=([^&\s\"']+)"), r"\1[REDACTED]"),
    (re.compile(r"(?i)-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S), "[REDACTED]"),
    (re.compile(r"(?i)https?://[^\s\"'<>]+"), "[REDACTED]"),
    (re.compile(r"(?i)\b(?:fileId|file_id|sourceZipFileId|source_zip_file_id|bundleFileId|input_file_id)\s*[:=]\s*[\"']?[A-Za-z0-9_-]{8,}"), "[REDACTED]"),
    (re.compile(r"(?i)AIza[0-9A-Za-z_-]{20,}"), "[REDACTED]"),
    (re.compile(r"(?i)\b(?:ya29\.[0-9A-Za-z_-]+|1//[0-9A-Za-z_-]+)\b"), "[REDACTED]"),
    (re.compile(r"(?i)\b(?:GitHub Actions|GitHub|Vercel|Google Drive|SAIF_AI_WORKER_[12]|shaifgamer2-ux|runner[.-][\w.-]+)\b"), "SAIF AI Server"),
]


def sanitize(value):
    text = str(value)
    for pattern, replacement in REDACTIONS:
        text = pattern.sub(replacement, text)
    # Avoid accidental environment dumps in diagnostics.
    text = re.sub(r"(?im)^\s*(?:[A-Z_][A-Z0-9_]*(?:TOKEN|SECRET|KEY|PASSWORD|CREDENTIAL)[A-Z0-9_]*)\s*=.*$", "[REDACTED]", text)
    return text


def actionable_log():
    try:
        with open(LOG_PATH, "r", errors="replace") as stream:
            lines = stream.readlines()
    except OSError:
        lines = []
    if not lines:
        return "No captured command output; see the failure summary."
    needles = ("e:", "error", "failure:", "exception", ".kt:", ".java:", ".xml:",
               "ffmpeg", "error while", "uncaught", "playwright", "chromium", "syntaxerror")
    priority = [line.rstrip() for line in lines if any(n in line.lower() for n in needles)]
    selected = (priority[-80:] if priority else [line.rstrip() for line in lines[-80:]])
    text = sanitize("\n".join(selected))
    if len(text) > MAX_ERROR_LOG:
        text = text[-MAX_ERROR_LOG:]
        # Keep truncation on a clean line boundary where possible.
        newline = text.find("\n")
        if newline >= 0:
            text = text[newline + 1:]
    return text[:MAX_ERROR_LOG]


def summary(log):
    lines = [line.strip() for line in log.splitlines() if line.strip()]
    chosen = next((line for line in reversed(lines) if re.search(
        r"(?i)(error|failure|exception|failed|cannot|could not|not found|syntaxerror)", line)), None)
    if not chosen:
        chosen = lines[-1] if lines else "Job failed; no actionable command output was captured."
    return sanitize(chosen.replace("\n", " "))[:240]
