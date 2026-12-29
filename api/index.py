"""
LOCAL — Vercel Python Serverless Function for all /api/* endpoints.

Reuses the exact backend modules in `Back end/` (or `app/Back end/` if nested)
so local `Back end/serve.py` and Vercel stay 100% in sync:
  - GET  /api/health
  - POST /api/chat
  - POST /api/stt          (Sarvam AI Saaras STT)
  - POST /api/tts          (Sarvam AI Bulbul TTS)
  - POST /api/routes       (Google Maps Routes API v2)
  - POST /api/translate
  - POST /api/upload-image
  - GET  /api/stories
  - POST /api/stories
  - GET  /api/reviews
  - POST /api/reviews
"""
from __future__ import annotations

import http.server
import json
import os
import sys
import tempfile
import time
import urllib.parse

# Locate project root & Back end folder (works for both root and nested `app/` layouts)
_API_DIR = os.path.dirname(os.path.abspath(__file__))
_PROJECT_ROOT = os.path.abspath(os.path.join(_API_DIR, ".."))
_CANDIDATES = [
    os.path.join(_PROJECT_ROOT, "Back end"),
    os.path.join(_PROJECT_ROOT, "app", "Back end"),
]
BACKEND_DIR = next((p for p in _CANDIDATES if os.path.isdir(p)), _CANDIDATES[0])

if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

# Load local .env during local testing (Vercel injects env vars directly)
try:
    from dotenv import load_dotenv  # type: ignore

    env_path = os.path.join(BACKEND_DIR, ".env")
    if os.path.isfile(env_path):
        load_dotenv(env_path)
except Exception:
    pass

import agent  # noqa: E402
from services import google_maps_routes, sarvam_voice, supabase_vector  # noqa: E402

# Seeded data directory in repo; writable copy goes to /tmp on Vercel
_SEED_DATA_DIR = os.path.join(BACKEND_DIR, "data")
_IS_VERCEL = bool(os.environ.get("VERCEL") or os.environ.get("AWS_LAMBDA_FUNCTION_NAME"))
_WORK_DATA_DIR = os.path.join(tempfile.gettempdir(), "local_data") if _IS_VERCEL else _SEED_DATA_DIR
os.makedirs(_WORK_DATA_DIR, exist_ok=True)

_STORIES_SEED = os.path.join(_SEED_DATA_DIR, "community_stories.json")
_STORIES_PATH = os.path.join(_WORK_DATA_DIR, "community_stories.json")
_REVIEWS_SEED = os.path.join(_SEED_DATA_DIR, "place_reviews.json")
_REVIEWS_PATH = os.path.join(_WORK_DATA_DIR, "place_reviews.json")


def _load_json_list(work_path: str, seed_path: str) -> list:
    for candidate in (work_path, seed_path):
        if os.path.isfile(candidate):
            try:
                with open(candidate, encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, list):
                        return data
            except Exception:
                pass
    return []


def _save_json_list(work_path: str, items: list) -> None:
    os.makedirs(os.path.dirname(work_path), exist_ok=True)
    with open(work_path, "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False, indent=2)


def _compute_stats(items: list[dict]) -> dict:
    dist = {"5": 0, "4": 0, "3": 0, "2": 0, "1": 0}
    total = 0
    rating_sum = 0
    recommend = 0
    for r in items:
        try:
            stars = int(r.get("rating", 0))
        except (TypeError, ValueError):
            continue
        if 1 <= stars <= 5:
            dist[str(stars)] += 1
            total += 1
            rating_sum += stars
            if stars >= 4:
                recommend += 1
    avg = round(rating_sum / total, 1) if total > 0 else 0.0
    rec_pct = round((recommend / total) * 100) if total > 0 else 0
    latest = sorted(items, key=lambda x: str(x.get("createdAt", "")), reverse=True)[:5]
    return {
        "count": total,
        "avgRating": avg,
        "recommendPercent": rec_pct,
        "distribution": dist,
        "latestComments": [
            {
                "author": str(x.get("author", "Traveller")),
                "rating": int(x.get("rating", 5)),
                "comment": str(x.get("comment", "")),
                "createdAt": str(x.get("createdAt", "")),
            }
            for x in latest
            if str(x.get("comment", "")).strip()
        ],
    }


def _get_reviews_summary(place_id: str | None = None) -> dict:
    all_reviews = _load_json_list(_REVIEWS_PATH, _REVIEWS_SEED)
    if place_id:
        filtered = [r for r in all_reviews if str(r.get("placeId", "")) == place_id]
        filtered.sort(key=lambda x: str(x.get("createdAt", "")), reverse=True)
        return {
            "placeId": place_id,
            "reviews": filtered,
            "stats": _compute_stats(filtered),
        }

    by_place: dict[str, list[dict]] = {}
    for r in all_reviews:
        pid = str(r.get("placeId", "")).strip()
        if pid:
            by_place.setdefault(pid, []).append(r)

    stats_by_place: dict[str, dict] = {}
    for pid, items in by_place.items():
        st = _compute_stats(items)
        st["placeName"] = str(items[0].get("placeName", pid))
        stats_by_place[pid] = st

    overall = _compute_stats(all_reviews)
    overall["placesReviewed"] = len(stats_by_place)
    return {
        "stats": stats_by_place,
        "overall": overall,
        "totalReviews": len(all_reviews),
    }


def _merge_stories(server_stories: list, client_stories: list) -> list:
    seen = set()
    merged = []
    for s in list(server_stories) + list(client_stories):
        if isinstance(s, dict) and s.get("id") and s["id"] not in seen:
            seen.add(s["id"])
            merged.append(s)
    return merged


class handler(http.server.BaseHTTPRequestHandler):
    def _send_json(self, code: int, payload: dict | list) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self, limit: int = 4_500_000) -> dict:
        length = int(self.headers.get("Content-Length", "0"))
        if length > limit:
            raise ValueError("Payload too large for serverless request.")
        raw = self.rfile.read(max(0, length))
        return json.loads(raw.decode("utf-8") or "{}")

    def _clean_path(self) -> str:
        return self.path.split("?", 1)[0].rstrip("/")

    def do_OPTIONS(self):
        self._send_json(200, {"ok": True})

    def do_GET(self):
        path = self._clean_path()
        qs = urllib.parse.parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}

        if path in ("/api/health", "/api/index/health"):
            health = agent.get_health()
            health["runtime"] = "vercel-serverless" if _IS_VERCEL else "local-serverless"
            self._send_json(200, health)
            return

        if path in ("/api/stories", "/api/index/stories"):
            self._send_json(200, {"stories": _load_json_list(_STORIES_PATH, _STORIES_SEED)})
            return

        if path in ("/api/reviews", "/api/index/reviews"):
            place_id = (qs.get("placeId") or [None])[0]
            self._send_json(200, _get_reviews_summary(place_id))
            return

        self._send_json(404, {"error": f"Unknown GET endpoint: {path}"})

    def do_POST(self):
        path = self._clean_path()

        if path == "/api/chat":
            try:
                payload = self._read_json(limit=2_500_000)
                payload["stories"] = _merge_stories(
                    _load_json_list(_STORIES_PATH, _STORIES_SEED),
                    payload.get("stories") or [],
                )
                payload["reviewsStats"] = _get_reviews_summary()
                result = agent.answer_query(payload)
                self._send_json(200, result)
            except json.JSONDecodeError:
                self._send_json(400, {"error": "Invalid JSON payload."})
            except Exception as exc:
                self._send_json(500, {"error": f"Agent error: {exc}"})
            return

        if path == "/api/stt":
            try:
                payload = self._read_json(limit=4_500_000)
                result = sarvam_voice.transcribe_audio(
                    audio_data_url=payload.get("audioDataUrl", ""),
                    lang=payload.get("lang", "te-IN"),
                    mode=payload.get("mode", "transcribe"),
                    mime_type=payload.get("mimeType", "audio/webm"),
                )
                code = 200 if result.get("ok") else (503 if not result.get("configured") else 502)
                self._send_json(code, result)
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})
            return

        if path == "/api/tts":
            try:
                payload = self._read_json(limit=500_000)
                result = sarvam_voice.synthesize_speech(
                    text=payload.get("text", ""),
                    lang=payload.get("lang", "te-IN"),
                    speaker=payload.get("speaker"),
                )
                code = 200 if result.get("ok") else (503 if not result.get("configured") else 502)
                self._send_json(code, result)
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})
            return

        if path == "/api/routes":
            try:
                payload = self._read_json(limit=500_000)
                result = google_maps_routes.compute_route(
                    stop_ids=payload.get("stopIds"),
                    duration_key=payload.get("duration", "4h"),
                    travel_mode=payload.get("travelMode", "DRIVE"),
                    stops=payload.get("stops"),
                )
                self._send_json(200, result)
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})
            return

        if path == "/api/translate":
            try:
                payload = self._read_json(limit=500_000)
                target = str(payload.get("targetLang", "te")).strip().lower()
                source = str(payload.get("sourceLang", "auto")).strip().lower()
                texts = payload.get("texts")
                if isinstance(texts, list):
                    translated_list = [agent.translate_text(str(t), target, source) for t in texts[:20]]
                    self._send_json(200, {"ok": True, "targetLang": target, "translations": translated_list})
                    return
                text = str(payload.get("text", ""))
                self._send_json(200, {"ok": True, "targetLang": target, "translated": agent.translate_text(text, target, source)})
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})
            return

        if path == "/api/upload-image":
            try:
                payload = self._read_json(limit=4_500_000)
                data_url = str(payload.get("dataUrl", "")).strip()
                if not data_url.startswith("data:image/"):
                    self._send_json(400, {"error": "Invalid image format."})
                    return
                # Return inline data URL on serverless (no persistent local disk)
                self._send_json(200, {"url": data_url})
            except Exception as exc:
                self._send_json(500, {"error": f"Upload failed: {exc}"})
            return

        if path == "/api/stories":
            try:
                payload = self._read_json(limit=4_500_000)
                story = payload.get("story")
                if not isinstance(story, dict) or not story.get("title"):
                    self._send_json(400, {"error": "Story object with title is required."})
                    return
                story = agent.enrich_story_translations(story)
                stories = _load_json_list(_STORIES_PATH, _STORIES_SEED)
                stories.insert(0, story)
                _save_json_list(_STORIES_PATH, stories)
                vec_sync = supabase_vector.upsert_story(story)
                self._send_json(201, {"story": story, "count": len(stories), "vectorSync": vec_sync})
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
            except Exception as exc:
                self._send_json(500, {"error": f"Save story failed: {exc}"})
            return

        if path == "/api/reviews":
            try:
                payload = self._read_json(limit=250_000)
                place_id = str(payload.get("placeId", "")).strip()
                comment = str(payload.get("comment", "")).strip()
                author = str(payload.get("author", "")).strip() or "Traveller"
                place_name = str(payload.get("placeName", "")).strip() or place_id
                try:
                    rating = int(payload.get("rating", 0))
                except (TypeError, ValueError):
                    rating = 0
                if not place_id:
                    self._send_json(400, {"error": "placeId is required."})
                    return
                if not (1 <= rating <= 5):
                    self._send_json(400, {"error": "rating must be between 1 and 5."})
                    return
                if not comment:
                    self._send_json(400, {"error": "comment is required."})
                    return
                review = {
                    "id": f"rev-{int(time.time() * 1000)}",
                    "placeId": place_id,
                    "placeName": place_name,
                    "author": author[:60],
                    "rating": rating,
                    "comment": comment[:600],
                    "createdAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                }
                reviews = _load_json_list(_REVIEWS_PATH, _REVIEWS_SEED)
                reviews.insert(0, review)
                _save_json_list(_REVIEWS_PATH, reviews)
                updated = _get_reviews_summary(place_id)
                self._send_json(201, {"ok": True, "review": review, "stats": updated["stats"], "reviews": updated["reviews"]})
            except json.JSONDecodeError:
                self._send_json(400, {"error": "Invalid JSON payload."})
            except Exception as exc:
                self._send_json(500, {"error": f"Save review failed: {exc}"})
            return

        self._send_json(404, {"error": f"Unknown POST endpoint: {path}"})
