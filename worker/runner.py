"""GitHub Actions runner for SAIF AI jobs stored in Firebase."""
import glob
import json
import os
import pathlib
import shutil
import subprocess
import time
import traceback
import zipfile

import requests
from diagnostics import LOG_PATH, sanitize

MAX_BYTES = 209_715_200
MAX_DURATION = 240
WORK = pathlib.Path("work")
DB_URL = os.environ["FIREBASE_DB_URL"].strip().rstrip("/")
DB_SECRET = os.environ["FIREBASE_DB_SECRET"].strip()
USER_ID = os.environ["USER_ID"].strip()
JOB_ID = os.environ["JOB_ID"].strip()
FALLBACK_TYPE = os.environ["TASK_TYPE"].strip()
FALLBACK_SOURCE = os.environ.get("SOURCE_URL", "").strip()
FALLBACK_OUTPUT = os.environ.get("OUTPUT_NAME", "").strip()
downloaded_bytes = 0


def fb_url(path):
    encoded = "/".join(requests.utils.quote(part, safe="") for part in path.split("/"))
    return f"{DB_URL}/{encoded}.json?auth={requests.utils.quote(DB_SECRET, safe='')}"


def fb_patch(path, payload):
    response = requests.patch(fb_url(path), json=payload, timeout=20)
    response.raise_for_status()


def fb_delete(path):
    response = requests.delete(fb_url(path), timeout=20)
    response.raise_for_status()


def read_job_payload():
    response = requests.get(fb_url(f"jobs/{USER_ID}/{JOB_ID}"), timeout=20)
    response.raise_for_status()
    job = response.json() or {}
    if not isinstance(job, dict):
        raise ValueError("Firebase job record must be an object.")
    # Balancer writes the complete request under payload. Accept the record itself
    # too, for older jobs and clients that wrote structured fields at the root.
    payload = job.get("payload")
    if isinstance(payload, dict):
        return {**job, **payload}
    return job


def drive_token():
    response = requests.post("https://oauth2.googleapis.com/token", data={
        "client_id": os.environ["GDRIVE_CLIENT_ID"].strip(),
        "client_secret": os.environ["GDRIVE_CLIENT_SECRET"].strip(),
        "refresh_token": os.environ["GDRIVE_REFRESH_TOKEN"].strip(),
        "grant_type": "refresh_token",
    }, timeout=20)
    response.raise_for_status()
    return response.json()["access_token"]


def download(url, destination, headers=None):
    global downloaded_bytes
    destination = pathlib.Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with requests.get(url, headers=headers, stream=True, timeout=(20, 90)) as response:
        response.raise_for_status()
        with destination.open("wb") as output:
            for chunk in response.iter_content(1024 * 1024):
                if not chunk:
                    continue
                downloaded_bytes += len(chunk)
                if downloaded_bytes > MAX_BYTES:
                    raise ValueError("Total downloaded assets exceed 200 MB cloud limit.")
                output.write(chunk)
    return destination


def download_drive(file_id, destination, headers):
    if not isinstance(file_id, str) or not file_id.strip():
        raise ValueError("A Google Drive file ID is missing.")
    return download(
        f"https://www.googleapis.com/drive/v3/files/{requests.utils.quote(file_id, safe='')}?alt=media",
        destination,
        headers=headers,
    )


def safe_extract(zip_path, destination):
    destination = pathlib.Path(destination).resolve()
    destination.mkdir(parents=True, exist_ok=True)
    if not zipfile.is_zipfile(zip_path):
        raise ValueError("Downloaded project bundle is not a valid ZIP archive.")
    with zipfile.ZipFile(zip_path) as archive:
        entries = archive.infolist()
        if sum(entry.file_size for entry in entries) > 1024 * 1024 * 1024:
            raise ValueError("Archive expands beyond the 1 GB extraction limit.")
        for entry in entries:
            target = (destination / entry.filename).resolve()
            if target != destination and destination not in target.parents:
                raise ValueError("Archive contains an unsafe path.")
            # Do not allow archive symlinks to redirect writes outside the project.
            if (entry.external_attr >> 16) & 0o170000 == 0o120000:
                raise ValueError("Archive contains an unsupported symbolic link.")
        archive.extractall(destination)


def run(command, **kwargs):
    """Run a build/render command, mirroring combined output to console and log."""
    pathlib.Path(LOG_PATH).parent.mkdir(parents=True, exist_ok=True)
    timeout = kwargs.pop("timeout", None)
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               text=True, errors="replace", **kwargs)
    try:
        output, _ = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as error:
        process.kill()
        output, _ = process.communicate()
        captured = output or error.output or ""
        with open(LOG_PATH, "a", encoding="utf-8", errors="replace") as log:
            log.write(sanitize(captured))
        raise subprocess.TimeoutExpired(command, timeout, output=captured) from error
    with open(LOG_PATH, "a", encoding="utf-8", errors="replace") as log:
        log.write(sanitize(output))
    print(output, end="", flush=True)
    if process.returncode:
        raise subprocess.CalledProcessError(process.returncode, command, output=output)
    return output


def check_duration(path, claimed=None):
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        raise RuntimeError("ffprobe is required but is not available on PATH.")
    path = pathlib.Path(path)
    if not path.is_file() or path.stat().st_size <= 0:
        raise ValueError("Rendered video is missing or empty.")
    result = run([
        ffprobe, "-v", "error", "-show_entries", "format=duration:stream=codec_type",
        "-of", "json", str(path),
    ]).strip()
    probe = json.loads(result or "{}")
    duration = float(probe.get("format", {}).get("duration") or 0)
    if duration <= 0 or not any(stream.get("codec_type") == "video" for stream in probe.get("streams", [])):
        raise ValueError("Rendered MP4 failed ffprobe validation or has no video stream.")
    if duration > MAX_DURATION:
        raise ValueError("Video duration exceeds the 4 minute cloud limit (240 seconds).")
    if claimed and duration > float(claimed) + 2:
        raise ValueError("Rendered video duration is longer than the requested duration.")
    return duration


def _project_root(extracted):
    extracted = pathlib.Path(extracted)
    directories = sorted(path for path in extracted.iterdir() if path.is_dir())
    markers = ("build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts",
               "AndroidManifest.xml", "index.html")
    candidates = [directory for directory in directories
                  if any((directory / marker).is_file() for marker in markers)
                  or any((directory / "src/main" / marker).is_file() for marker in markers)]
    if len(candidates) == 1:
        return candidates[0]
    if len(directories) == 1 and all(path.is_dir() or path.name.startswith(".")
                                     for path in extracted.iterdir()):
        return directories[0]
    return extracted


def _has_native_markers(root):
    markers = ("build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts")
    if any((root / marker).is_file() for marker in markers):
        return True
    manifest = (root / "AndroidManifest.xml").is_file() or (root / "src/main/AndroidManifest.xml").is_file()
    return manifest and any((root / folder).exists() for folder in
                            ("src/main/java", "src/main/kotlin", "src/main/res", "java", "res"))


def _prepare_minimal_native(root):
    """Wrap a flat manifest/java/res source tree in a deterministic AGP project."""
    manifest = root / "AndroidManifest.xml"
    if not manifest.is_file():
        manifest = root / "src/main/AndroidManifest.xml"
    if not manifest.is_file():
        return
    app = root / "app"
    (app / "src/main").mkdir(parents=True, exist_ok=True)
    source = root / "src/main"
    for name in ("java", "kotlin", "res"):
        candidates = [root / name, source / name]
        found = next((candidate for candidate in candidates if candidate.exists()), None)
        if found:
            target = app / "src/main" / name
            if found.resolve() != target.resolve():
                if target.exists():
                    shutil.rmtree(target)
                shutil.copytree(found, target)
    target_manifest = app / "src/main/AndroidManifest.xml"
    if manifest.resolve() != target_manifest.resolve():
        shutil.copy2(manifest, target_manifest)
    if not (root / "settings.gradle").exists() and not (root / "settings.gradle.kts").exists():
        (root / "settings.gradle").write_text("pluginManagement { repositories { google(); mavenCentral(); gradlePluginPortal() } }\n" "dependencyResolutionManagement { repositoriesMode.set(RepositoriesMode.FAIL_ON_PROJECT_REPOS); repositories { google(); mavenCentral() } }\nrootProject.name = 'SaifGeneratedApp'\ninclude ':app'\n")
    if not (root / "build.gradle").exists() and not (root / "build.gradle.kts").exists():
        (root / "build.gradle").write_text("plugins { id 'com.android.application' version '8.6.1' apply false }\n")
    if not (app / "build.gradle").exists() and not (app / "build.gradle.kts").exists():
        (app / "build.gradle").write_text("plugins { id 'com.android.application' }\nandroid { namespace 'com.saif.generated'; compileSdk 35; defaultConfig { applicationId 'com.saif.generated'; minSdk 23; targetSdk 28 } }\n")


def _prepare_html_webview(root):
    html = next((p for p in [root / "index.html", *root.rglob("index.html")] if p.is_file()), None)
    if not html:
        return False
    app = root / "app"
    assets = app / "src/main/assets"
    assets.mkdir(parents=True, exist_ok=True)
    shutil.copytree(html.parent, assets, dirs_exist_ok=True)
    main = app / "src/main/java/com/saif/generated"
    main.mkdir(parents=True, exist_ok=True)
    (main / "MainActivity.java").write_text("package com.saif.generated;\nimport android.app.Activity;\nimport android.os.Bundle;\nimport android.webkit.WebView;\npublic class MainActivity extends Activity { public void onCreate(Bundle b){ super.onCreate(b); WebView w=new WebView(this); w.getSettings().setJavaScriptEnabled(true); setContentView(w); w.loadUrl(\"file:///android_asset/index.html\"); } }\n")
    (app / "src/main/AndroidManifest.xml").write_text("<manifest xmlns:android=\"http://schemas.android.com/apk/res/android\"><application android:theme=\"@android:style/Theme.Material.Light.NoActionBar\" android:label=\"SAIF App\"><activity android:name=\".MainActivity\" android:exported=\"true\"><intent-filter><action android:name=\"android.intent.action.MAIN\"/><category android:name=\"android.intent.category.LAUNCHER\"/></intent-filter></activity></application></manifest>")
    _prepare_minimal_native(root)
    return True


def compile_apk(payload, task_type, source_url, token):
    zip_path = WORK / "source.zip"
    if task_type == "apk_compile":
        download_drive(payload.get("sourceZipFileId") or payload.get("source_zip_file_id") or payload.get("input_file_id"), zip_path, token)
        build_type = str(payload.get("buildType", payload.get("build_type", "debug"))).lower()
        if build_type not in ("debug", "release"):
            raise ValueError("buildType must be debug or release.")
    else:
        if not source_url:
            raise ValueError("Legacy APK source_url is required.")
        download(source_url, zip_path)
        build_type = "debug"
    extracted = WORK / "project"
    safe_extract(zip_path, extracted)
    project_dir = _project_root(extracted)
    native = _has_native_markers(project_dir)
    if not native:
        if not _prepare_html_webview(project_dir):
            files = sorted(str(p.relative_to(extracted)) for p in extracted.iterdir())
            raise ValueError("No valid native Android project or index.html found. Extracted top-level files: " + ", ".join(files[:80]))
        native = True
    if native:
        _prepare_minimal_native(project_dir)
    wrapper = project_dir / "gradlew"
    if wrapper.is_file():
        run(["chmod", "+x", str(wrapper)], cwd=project_dir)
        command = ["./gradlew"]
    elif shutil.which("gradle"):
        command = ["gradle"]
    else:
        raise ValueError("Native Android project found but neither gradlew nor Gradle is available.")
    gradle_task = "assembleRelease" if build_type == "release" else "assembleDebug"
    run(command + [gradle_task, "--no-daemon", "--stacktrace"], cwd=project_dir, timeout=900)
    apks = glob.glob(str(project_dir / "**" / "outputs" / "apk" / "**" / "*.apk"), recursive=True)
    if not apks:
        raise ValueError("Native build completed but no APK output was found.")
    return pathlib.Path(sorted(apks)[0])


def compile_single_video(source_url, token, output_path):
    input_path = WORK / "input-media"
    download(source_url, input_path)
    check_duration(input_path)
    run([
        "ffmpeg", "-y", "-i", str(input_path), "-c:v", "libx264", "-preset", "veryfast",
        "-crf", "23", "-c:a", "aac", "-b:a", "128k", str(output_path),
    ])
    return output_path


def compile_video_assets(payload, token, output_path):
    assets = payload.get("assets") or payload.get("clips") or []
    if not isinstance(assets, list):
        raise ValueError("video_compile assets must be a list.")
    assets = sorted(assets, key=lambda item: int(item.get("order", 0)))
    is_audio = lambda asset: str(asset.get("type", "")).lower().startswith("audio") or "music" in str(asset.get("type", "")).lower()
    video_assets = [asset for asset in assets if not is_audio(asset)]
    audio_assets = [asset for asset in assets if is_audio(asset)]
    if not video_assets:
        raise ValueError("video_compile needs at least one video asset.")
    normalized = []
    for index, asset in enumerate(video_assets):
        if not isinstance(asset, dict):
            raise ValueError(f"assets[{index}] must be an object.")
        file_id = asset.get("fileId") or asset.get("file_id")
        source = download_drive(file_id, WORK / f"clip-{index}-source", token)
        asset_type = str(asset.get("type", "")).lower()
        asset_name = str(asset.get("name", asset.get("fileName", asset.get("file_name", "")))).lower()
        is_image = (asset_type.startswith("image")
                    or str(asset.get("mimeType", asset.get("mime_type", ""))).startswith("image/")
                    or pathlib.Path(asset_name).suffix in (".jpg", ".jpeg", ".png", ".webp"))
        if is_image:
            still_duration = float(asset.get("durationSec", asset.get("duration_sec", 5)) or 5)
            if still_duration <= 0:
                raise ValueError(f"assets[{index}].durationSec must be positive for a still image.")
            clip_path = WORK / f"clip-{index}.mp4"
            run(["ffmpeg", "-y", "-loop", "1", "-framerate", "30", "-i", str(source), "-t", str(still_duration),
                 "-vf", "scale=1280:720:force_original_aspect_ratio=decrease,pad=1280:720:(ow-iw)/2:(oh-ih)/2,fps=30,format=yuv420p",
                 "-an", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "23", str(clip_path)])
            normalized.append(clip_path)
            continue
        trim_start = float(asset.get("trimStart", asset.get("trim_start", 0)) or 0)
        trim_end = asset.get("trimEnd", asset.get("trim_end"))
        if trim_start < 0:
            raise ValueError(f"assets[{index}].trimStart cannot be negative.")
        if trim_end is not None and float(trim_end) <= trim_start:
            raise ValueError(f"assets[{index}].trimEnd must be after trimStart.")
        clip_path = WORK / f"clip-{index}.mp4"
        command = ["ffmpeg", "-y", "-ss", str(trim_start), "-i", str(source)]
        if trim_end is not None:
            command += ["-t", str(float(trim_end) - trim_start)]
        command += ["-map", "0:v:0", "-map", "0:a?", "-vf", "scale=1280:720:force_original_aspect_ratio=decrease,pad=1280:720:(ow-iw)/2:(oh-ih)/2,fps=30,format=yuv420p",
                    "-c:v", "libx264", "-preset", "ultrafast", "-crf", "23", "-c:a", "aac", "-b:a", "128k", str(clip_path)]
        run(command)
        normalized.append(clip_path)

    list_path = WORK / "concat.txt"
    list_path.write_text("".join(f"file '{path.resolve()}'\n" for path in normalized))
    joined = WORK / "joined.mp4"
    run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(list_path), "-c", "copy", str(joined)])
    joined_duration = check_duration(joined, payload.get("durationSec", payload.get("duration_sec")))

    options = payload.get("options") if isinstance(payload.get("options"), dict) else {}
    audio_id = payload.get("audioFileId") or payload.get("audio_file_id") or options.get("audioFileId") or options.get("audio_file_id")
    audio_id = audio_id or ((audio_assets[0].get("fileId") or audio_assets[0].get("file_id")) if audio_assets else None)
    if audio_id:
        audio_path = download_drive(audio_id, WORK / "mix-audio", token)
        audio_probe = run([
            "ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=index",
            "-of", "csv=p=0", str(joined),
        ]).strip()
        command = ["ffmpeg", "-y", "-i", str(joined), "-i", str(audio_path)]
        if audio_probe:
            command += ["-filter_complex", "[0:a][1:a]amix=inputs=2:duration=first:dropout_transition=2[a]",
                        "-map", "0:v:0", "-map", "[a]"]
        else:
            command += ["-map", "0:v:0", "-map", "1:a:0"]
        command += ["-t", str(joined_duration), "-c:v", "copy", "-c:a", "aac", str(output_path)]
        run(command)
    else:
        shutil.copyfile(joined, output_path)
    check_duration(output_path, payload.get("durationSec"))
    return output_path


def render_motion_graphics(payload, token, output_path):
    bundle = payload.get("bundleFileId") or payload.get("bundle_file_id")
    if bundle:
        bundle_path = download_drive(bundle, WORK / "bundle-input", token)
        motion_dir = WORK / "motion"
        motion_dir.mkdir(parents=True, exist_ok=True)
        if zipfile.is_zipfile(bundle_path):
            safe_extract(bundle_path, motion_dir)
            candidates = list(motion_dir.rglob("index.html"))
            if not candidates:
                candidates = list(motion_dir.rglob("*.html"))
            if not candidates:
                raise ValueError("Motion graphics bundle must contain an HTML entry file.")
            html_path = candidates[0]
        else:
            # Some clients upload a standalone HTML scene rather than a ZIP.
            sample = bundle_path.read_bytes()[:4096].decode("utf-8", errors="ignore").lower()
            if "<html" not in sample and "<!doctype html" not in sample:
                raise ValueError("Motion graphics input must be a ZIP bundle or raw HTML file.")
            html_path = motion_dir / "index.html"
            shutil.copyfile(bundle_path, html_path)
    else:
        code = payload.get("code", payload.get("inlineCode", payload.get("inline_code", "")))
        if not isinstance(code, str) or not code.strip():
            raise ValueError("motion_graphics_render requires bundleFileId or inline code.")
        html = code if "<html" in code.lower() else f"<!doctype html><html><head><meta charset='utf-8'></head><body><script>{code}</script></body></html>"
        html_path = WORK / "motion" / "index.html"
        html_path.parent.mkdir(parents=True, exist_ok=True)
        html_path.write_text(html, encoding="utf-8")

    duration = float(payload.get("durationSec", payload.get("duration_sec", 0)))
    if duration <= 0 or duration > MAX_DURATION:
        raise ValueError("Motion graphics duration must be between 0 and 240 seconds.")
    fps = int(payload.get("fps", 24 if duration > 30 else 30))
    if fps < 1 or fps > 60:
        raise ValueError("Motion graphics fps must be between 1 and 60.")
    width, height = [int(value) for value in str(payload.get("resolution", "1280x720")).lower().split("x", 1)]
    if width < 320 or height < 240 or width > 3840 or height > 2160:
        raise ValueError("Motion graphics resolution must be between 320x240 and 3840x2160.")
    capture_script = WORK / "capture-motion.cjs"
    capture_script.write_text("""const { chromium } = require('playwright');
const { pathToFileURL } = require('node:url');
(async () => {
 const browser = await chromium.launch({headless:true,args:['--no-sandbox']});
 try {
  const page = await browser.newPage({viewport:{width:Number(process.env.WIDTH),height:Number(process.env.HEIGHT)}});
  await page.goto(pathToFileURL(process.env.HTML_FILE).href, {waitUntil:'load'});
  const fps=Number(process.env.FPS), frames=Number(process.env.FRAME_COUNT);
  for(let i=0;i<frames;i++){
   const t=i/fps;
   await page.evaluate(t=>{window.__SAIF_TIME=t;window.dispatchEvent(new CustomEvent('saif:frame',{detail:{time:t}}));},t);
   await page.waitForTimeout(1000/fps);
   if(!process.stdout.write(await page.screenshot({type:'png'}))){
    await new Promise(resolve=>process.stdout.once('drain',resolve));
   }
  }
 } finally { await browser.close(); }
})().catch(e=>{console.error(e);process.exit(1)});
""", encoding="utf-8")
    frame_count = max(1, int(duration * fps))
    env = os.environ.copy()
    env.update({"WIDTH": str(width), "HEIGHT": str(height), "FPS": str(fps), "FRAME_COUNT": str(frame_count),
                "HTML_FILE": str(html_path.resolve())})
    audio_id = payload.get("audioFileId") or payload.get("audio_file_id")
    audio_path = download_drive(audio_id, WORK / "motion-audio", token) if audio_id else None
    import shlex
    ffmpeg_command = ["ffmpeg", "-y", "-f", "image2pipe", "-vcodec", "png", "-framerate", str(fps), "-i", "pipe:0"]
    if audio_path:
        ffmpeg_command += ["-i", str(audio_path), "-map", "0:v:0", "-map", "1:a:0", "-c:a", "aac"]
    ffmpeg_command += ["-t", str(duration), "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(output_path)]
    pipeline = f"node {shlex.quote(str(capture_script))} | {shlex.join(ffmpeg_command)}"
    run(["bash", "-o", "pipefail", "-c", pipeline], env=env, timeout=720)
    check_duration(output_path, duration)
    return output_path


def main():
    global downloaded_bytes
    if not USER_ID or not JOB_ID:
        raise ValueError("workflow_dispatch must provide user_id and job_id.")
    task = read_job_payload()
    task_type = str(task.get("task_type") or task.get("taskType") or FALLBACK_TYPE).lower()
    source_url = str(task.get("source_url") or task.get("sourceUrl") or FALLBACK_SOURCE)
    output_name = str(task.get("outputName") or task.get("output_name") or FALLBACK_OUTPUT).strip()
    extension = ".apk" if task_type in ("apk", "apk_compile") else ".mp4" if task_type in (
        "video", "video_compile", "motion_graphics_render"
    ) else ".txt"
    if not output_name:
        output_name = f"{JOB_ID}{extension}"
    elif not output_name.lower().endswith(extension):
        output_name = f"{pathlib.Path(output_name).stem}{extension}"
    if not output_name or pathlib.Path(output_name).name != output_name or output_name in (".", ".."):
        raise ValueError("outputName must be a plain filename, not a path.")
    WORK.mkdir(exist_ok=True)
    output_path = WORK / output_name
    fb_patch(f"jobs/{USER_ID}/{JOB_ID}", {
        "status": "running", "task_type": task_type, "started_at": int(time.time()), "error": None,
    })
    token = {"Authorization": f"Bearer {drive_token()}"}

    if task_type == "test":
        output_path.write_text(f"SAIF AI Main Worker Test OK for job {JOB_ID}")
        result = output_path
    elif task_type in ("apk", "apk_compile"):
        result = compile_apk(task, task_type, source_url, token)
    elif task_type == "video":
        if not source_url:
            raise ValueError("Legacy video source_url is required.")
        result = compile_single_video(source_url, token, output_path)
    elif task_type == "video_compile":
        result = compile_video_assets(task, token, output_path)
    elif task_type == "motion_graphics_render":
        result = render_motion_graphics(task, token, output_path)
    else:
        raise ValueError(f"Unknown task_type: {task_type}")

    if downloaded_bytes > MAX_BYTES:
        raise ValueError("Total downloaded assets exceed the 200 MB cloud limit.")
    if result.stat().st_size > MAX_BYTES:
        raise ValueError("Output file exceeds the 200 MB cloud limit.")
    if extension == ".mp4":
        if not shutil.which("ffmpeg"):
            raise RuntimeError("ffmpeg is required but is not available on PATH.")
        check_duration(result, task.get("durationSec", task.get("duration_sec")))
    metadata = {"name": output_name, "parents": [os.environ["GDRIVE_FOLDER_ID"].strip()]}
    with result.open("rb") as source_file:
        response = requests.post(
            "https://www.googleapis.com/upload/drive/v3/files?uploadType=multipart&supportsAllDrives=true",
            headers=token,
            files={"data": ("metadata", json.dumps(metadata), "application/json; charset=UTF-8"), "file": source_file},
            timeout=300,
        )
    response.raise_for_status()
    file_id = response.json().get("id")
    if not file_id:
        raise ValueError("Google Drive upload succeeded without returning a file ID.")
    requests.post(
        f"https://www.googleapis.com/drive/v3/files/{requests.utils.quote(file_id, safe='')}/permissions?supportsAllDrives=true",
        headers=token, json={"role": "reader", "type": "anyone"}, timeout=20,
    ).raise_for_status()
    download_url = f"https://drive.google.com/uc?export=download&id={file_id}"
    fb_patch(f"jobs/{USER_ID}/{JOB_ID}", {
        "status": "completed",
        "download_url": download_url,
        "output_url": download_url,
        "outputUrl": download_url,
        "fileId": file_id,
        "outputFileId": file_id,
        "file_id": file_id,
        "output_file_id": file_id,
        "file_name": output_name,
        "completed_at": int(time.time()),
    })
    print("SUCCESS: Completed job uploaded to Drive and linked to Firebase.")


try:
    main()
except Exception as error:
    message = sanitize(str(error) or error.__class__.__name__)
    with open(LOG_PATH, "a", encoding="utf-8", errors="replace") as log:
        log.write(sanitize(traceback.format_exc()))
    print("JOB FAILED:", message)
    try:
        fb_delete(f"users/{USER_ID}/active_job")
    except Exception as firebase_error:
        print("Unable to release active job lock:", sanitize(str(firebase_error)))
    raise
else:
    try:
        fb_delete(f"users/{USER_ID}/active_job")
    except Exception as error:
        # Keep the completed job result authoritative even if lock cleanup is flaky.
        print("Unable to release Firebase active_job lock:", str(error))
