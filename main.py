import asyncio
import json
import math
import os
import random
import re
import subprocess
import sys
import time
from pathlib import Path

import edge_tts
import imageio_ffmpeg
import requests

IG_TOKEN = os.environ["IG_TOKEN"].strip()
IG_USER_ID = os.environ["IG_USER_ID"].strip()
GROQ_API_KEY = os.environ["GROQ_API_KEY"].strip()
PIXABAY_API_KEY = os.environ["PIXABAY_API_KEY"].strip()
VIDEO_URL = os.environ.get("RELEASE_VIDEO_URL", "").strip()
DRY_RUN = os.environ.get("DRY_RUN", "false").lower() == "true"

WORK_DIR = Path("build")
WORK_DIR.mkdir(exist_ok=True)
FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()

GRAPH_BASE = "https://graph.facebook.com/v23.0"
VOICE = "en-US-GuyNeural"


def generate_script() -> dict:
    prompt = """You write viral 45-to-50-second Stoic psychology Reels for US Gen-Z viewers (18-26).
Tone: calm, sharp, unfiltered, modern Stoic clarity—zero corny hustle clichés or fake guru energy.
Target spoken length: 115 to 130 words so natural narration lands cleanly around 47 seconds.

Return ONLY valid JSON with these exact keys:
{
  "hook_title": "3-5 word uppercase punchy hook for top/center banner",
  "narration": "Full spoken script in natural US English (115-130 words).",
  "ig_caption": "Engaging IG Reels caption with 4-6 relevant hashtags, US audience vibe.",
  "visual_queries": ["dark city night rain", "minimalist stoic architecture", "focused solitary walk"]
}
"""
    headers = {
        "Authorization": f"Bearer {GROQ_API_KEY}",
        "Content-Type": "application/json",
    }
    models = ["openai/gpt-oss-20b", "qwen/qwen3.8-27b"]
    last_err = None
    data = None

    for model in models:
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": "Output raw JSON only. No markdown fences."},
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.85,
            "max_tokens": 700,
        }
        try:
            resp = requests.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers=headers,
                json=payload,
                timeout=45,
            )
            resp.raise_for_status()
            content = resp.json()["choices"][0]["message"]["content"].strip()
            content = re.sub(r"^```(?:json)?\s*|\s*```$", "", content, flags=re.DOTALL).strip()
            data = json.loads(content)
            if data.get("narration"):
                break
        except Exception as exc:
            last_err = exc

    if not data or not data.get("narration"):
        raise RuntimeError(f"Groq script generation failed: {last_err}")

    return data


async def synth_voice_and_cues(narration: str, mp3_path: Path) -> list[dict]:
    communicate = edge_tts.Communicate(text=narration, voice=VOICE, rate="+4%")
    cues = []
    with open(mp3_path, "wb") as audio_file:
        async for chunk in communicate.stream():
            if chunk["type"] == "audio":
                audio_file.write(chunk["data"])
            elif chunk["type"] == "WordBoundary":
                start_s = chunk["offset"] / 10_000_000.0
                dur_s = chunk["duration"] / 10_000_000.0
                cues.append({
                    "word": chunk["text"].strip(),
                    "start": start_s,
                    "end": start_s + max(dur_s, 0.08),
                })

    if not cues:
        words = narration.split()
        step = 47.0 / max(len(words), 1)
        for i, w in enumerate(words):
            cues.append({"word": w, "start": i * step, "end": (i + 1) * step})
    return cues


def group_kinetic_cues(cues: list[dict], max_words: int = 3) -> list[dict]:
    groups = []
    for i in range(0, len(cues), max_words):
        chunk = cues[i : i + max_words]
        text = " ".join(c["word"] for c in chunk if c["word"]).strip()
        if not text:
            continue
        start = chunk[0]["start"]
        end = chunk[-1]["end"] + 0.06
        groups.append({"text": text, "start": start, "end": end})
    for idx in range(len(groups) - 1):
        if groups[idx]["end"] > groups[idx + 1]["start"]:
            groups[idx]["end"] = max(groups[idx]["start"] + 0.12, groups[idx + 1]["start"] - 0.02)
    return groups


def fetch_pixabay_clips(queries: list[str], target_count: int = 4) -> list[Path]:
    clips = []
    search_terms = list(queries) + [
        "dark moody city street",
        "ocean waves dark aesthetic",
        "dramatic shadows architecture",
        "night driving silhouette",
    ]
    used_urls = set()

    for query in search_terms:
        if len(clips) >= target_count:
            break
        try:
            r = requests.get(
                "https://pixabay.com/api/videos/",
                params={
                    "key": PIXABAY_API_KEY,
                    "q": query,
                    "per_page": 15,
                    "safesearch": "true",
                },
                timeout=30,
            )
            r.raise_for_status()
            hits = r.json().get("hits", [])
            random.shuffle(hits)
            for hit in hits:
                videos = hit.get("videos", {})
                # Prefer high-res sources first, then medium
                candidates = []
                for key in ("large", "medium", "small", "tiny"):
                    v = videos.get(key)
                    if v and v.get("url"):
                        candidates.append((v.get("width", 0), v.get("height", 0), v["url"]))
                candidates.sort(key=lambda item: item[0] * item[1], reverse=True)

                chosen_url = None
                for _, _, url in candidates:
                    if url not in used_urls:
                        chosen_url = url
                        break
                if not chosen_url:
                    continue

                out_file = WORK_DIR / f"clip_{len(clips)}.mp4"
                dl = requests.get(chosen_url, stream=True, timeout=60)
                dl.raise_for_status()
                with open(out_file, "wb") as f:
                    for block in dl.iter_content(chunk_size=65536):
                        if block:
                            f.write(block)
                if out_file.exists() and out_file.stat().st_size > 50_000:
                    used_urls.add(chosen_url)
                    clips.append(out_file)
                    break
        except Exception:
            continue

    if not clips:
        raise RuntimeError("Could not download any stock clips from Pixabay.")
    return clips


def probe_duration(media_path: Path) -> float:
    proc = subprocess.run(
        [FFMPEG, "-i", str(media_path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    match = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", proc.stderr)
    if not match:
        return 47.0
    h, m, s = int(match.group(1)), int(match.group(2)), float(match.group(3))
    return h * 3600 + m * 60 + s


def escape_drawtext(text: str) -> str:
    cleaned = text.replace("\\", "\\\\").replace("'", "\u2019").replace(":", "\\:")
    cleaned = cleaned.replace("%", "\\%").replace("[", "\\[").replace("]", "\\]")
    cleaned = re.sub(r"[\r\n]+", " ", cleaned).strip()
    return cleaned


def find_font_file() -> str | None:
    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
    ]
    for path in candidates:
        if os.path.exists(path):
            return path
    return None


def render_reel(clips: list[Path], audio_path: Path, cues: list[dict], out_mp4: Path) -> float:
    audio_dur = probe_duration(audio_path)
    total_dur = max(45.0, min(50.0, round(audio_dur + 0.6, 2)))

    # Loop/extend clips evenly to fill total_dur
    expanded = []
    while len(expanded) < max(len(clips), 4):
        for c in clips:
            expanded.append(c)
            if len(expanded) >= max(len(clips), 6):
                break
    seg_dur = total_dur / len(expanded)

    filter_parts = []
    concat_inputs = []
    for idx, clip in enumerate(expanded):
        label = f"v{idx}"
        # Crop/scale to crisp 1080x1920 @ 30fps with subtle dark moody grade
        chain = (
            f"[{idx}:v]trim=duration={seg_dur:.3f},setpts=PTS-STARTPTS,"
            f"scale=1080:1920:force_original_aspect_ratio=increase,"
            f"crop=1080:1920,setsar=1,fps=30,"
            f"eq=contrast=1.12:brightness=-0.05:saturation=0.82,"
            f"vignette=PI/4[{label}]"
        )
        filter_parts.append(chain)
        concat_inputs.append(f"[{label}]")

    concat_out = "[vbase]"
    filter_parts.append(f"{''.join(concat_inputs)}concat=n={len(expanded)}:v=1:a=0{concat_out}")

    font_file = find_font_file()
    font_arg = f"fontfile={font_file}:" if font_file else ""

    groups = group_kinetic_cues(cues, max_words=3)
    curr_label = concat_out
    for g_idx, grp in enumerate(groups):
        if grp["start"] >= total_dur:
            break
        end_t = min(grp["end"], total_dur)
        if end_t <= grp["start"] + 0.05:
            end_t = min(total_dur, grp["start"] + 0.25)
        txt = escape_drawtext(grp["text"].upper())
        next_label = f"[vc{g_idx}]"
        # Pop-in kinetic caption near lower-middle safe zone
        filter_parts.append(
            f"{curr_label}drawtext={font_arg}text='{txt}':"
            f"fontcolor=white:fontsize=64:"
            f"borderw=5:bordercolor=black@0.92:"
            f"shadowcolor=black@0.65:shadowx=0:shadowy=4:"
            f"x=(w-text_w)/2:y=h*0.64-10*sin(min(1,(t-{grp['start']:.3f})/0.12)*PI/2):"
            f"enable='between(t,{grp['start']:.3f},{end_t:.3f})'{next_label}"
        )
        curr_label = next_label

    # Subtle ambient dark bed + clear voiceover mixed cleanly
    filter_parts.append(
        f"sine=frequency=55:beep_factor=0:sample_rate=48000:duration={total_dur:.3f},"
        f"volume=0.025[amb]"
    )
    filter_parts.append(
        f"[{len(expanded)}:a]apad=whole_dur={total_dur:.3f},volume=1.35[voice]"
    )
    filter_parts.append("[voice][amb]amix=inputs=2:duration=first:weights=1 0.35[aout]")

    cmd = [FFMPEG, "-y"]
    for clip in expanded:
        cmd.extend(["-stream_loop", "-1", "-i", str(clip)])
    cmd.extend(["-i", str(audio_path)])
    cmd.extend([
        "-filter_complex", ";".join(filter_parts),
        "-map", curr_label,
        "-map", "[aout]",
        "-c:v", "libx264",
        "-profile:v", "high",
        "-pix_fmt", "yuv420p",
        "-r", "30",
        "-g", "60",
        "-b:v", "10M",
        "-maxrate", "12M",
        "-bufsize", "16M",
        "-c:a", "aac",
        "-b:a", "256k",
        "-ar", "48000",
        "-movflags", "+faststart",
        "-t", f"{total_dur:.2f}",
        str(out_mp4),
    ])

    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if res.returncode != 0 or not out_mp4.exists():
        raise RuntimeError(f"FFmpeg render failed:\n{res.stderr[-1500:]}")
    return total_dur


def publish_to_instagram(video_url: str, caption: str) -> str:
    create_resp = requests.post(
        f"{GRAPH_BASE}/{IG_USER_ID}/media",
        params={
            "media_type": "REELS",
            "video_url": video_url,
            "caption": caption,
            "share_to_feed": "true",
            "access_token": IG_TOKEN,
        },
        timeout=60,
    )
    create_data = create_resp.json()
    if "id" not in create_data:
        raise RuntimeError(f"IG container error: {create_data}")
    container_id = create_data["id"]

    # Poll until Instagram finishes processing the Reel container
    for _ in range(40):
        status_resp = requests.get(
            f"{GRAPH_BASE}/{container_id}",
            params={"fields": "status_code,status", "access_token": IG_TOKEN},
            timeout=30,
        )
        status_json = status_resp.json()
        code = status_json.get("status_code")
        if code == "FINISHED":
            break
        if code == "ERROR":
            raise RuntimeError(f"IG container processing failed: {status_json}")
        time.sleep(6)
    else:
        raise RuntimeError("Timed out waiting for IG container to finish processing.")

    pub_resp = requests.post(
        f"{GRAPH_BASE}/{IG_USER_ID}/media_publish",
        params={"creation_id": container_id, "access_token": IG_TOKEN},
        timeout=60,
    )
    pub_data = pub_resp.json()
    if "id" not in pub_data:
        raise RuntimeError(f"IG publish error: {pub_data}")
    return pub_data["id"]


def main() -> None:
    print("1/4 Generating US Gen-Z Stoic script via Groq...")
    script = generate_script()
    narration = script["narration"].strip()
    caption = script.get("ig_caption", "").strip() or (
        f"{script.get('hook_title', 'Stoic Frame')}\n\n#stoicism #mindset #discipline #psychology #reels"
    )
    queries = script.get("visual_queries") or ["dark moody city", "minimalist architecture"]

    print(f"Script word count: {len(narration.split())} words")
    print("2/4 Synthesizing voiceover + kinetic word timing...")
    mp3_path = WORK_DIR / "voiceover.mp3"
    cues = asyncio.run(synth_voice_and_cues(narration, mp3_path))

    print("3/4 Fetching vertical stock clips & rendering 1080x1920 @ 30fps Reel...")
    clips = fetch_pixabay_clips(queries, target_count=4)
    out_mp4 = WORK_DIR / "reel_final.mp4"
    duration = render_reel(clips, mp3_path, cues, out_mp4)
    size_mb = out_mp4.stat().st_size / (1024 * 1024)
    print(f"Rendered {out_mp4} ({duration:.2f}s, {size_mb:.2f} MB)")

    if DRY_RUN or not VIDEO_URL:
        print("DRY_RUN enabled or RELEASE_VIDEO_URL not set—skipping Instagram publish.")
        return

    print("4/4 Publishing Reel to Instagram...")
    media_id = publish_to_instagram(VIDEO_URL, caption)
    print(f"Published Reel successfully! Media ID: {media_id}")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)
  
