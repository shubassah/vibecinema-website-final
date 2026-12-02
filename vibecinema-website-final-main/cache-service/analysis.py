"""Sentiment analysis with aspect detection.

Each eligible whole comment is scored by the BERT model service (SENTIMENT_API_URL).
There is no word-list fallback: if the model service fails, analyze() raises.

P = 100 * N+ / (N+ + N-);  P >= 65 Mostly Positive, P <= 35 Mostly Negative, else Mixed,
no scored sentences -> Not enough data.
"""
from __future__ import annotations

import os
import re
import math
import time
from copy import deepcopy
from typing import Any

import httpx
from langdetect import DetectorFactory, LangDetectException

DetectorFactory.seed = 0  # makes language detection repeatable
from dotenv import load_dotenv
load_dotenv()  # reads .env from the project root (run the service from there)
SENTIMENT_API_URL = (os.getenv("SENTIMENT_API_URL") or ("http://" + os.environ["SENTIMENT_HOSTPORT"] if os.getenv("SENTIMENT_HOSTPORT") else "")).rstrip("/")
SENTIMENT_API_KEY = os.getenv("SENTIMENT_API_KEY", "")
MIN_CONFIDENCE = float(os.getenv("MIN_SENTIMENT_CONFIDENCE", "0.75"))

# Used only to tag WHICH aspect a sentence talks about. Sentiment comes from the model.
ASPECTS: dict[str, set[str]] = {
    "Acting": {"acting", "actor", "actors", "actress", "actresses", "performance", "performances", "cast", "portrayal", "role"},
    "Story": {"story", "storyline", "plot", "script", "writing", "screenplay", "ending", "twist", "dialogue", "twists"},
    "Visuals": {"visual", "visuals", "cinematography", "effects", "cgi", "camera", "shots", "animation", "scenery", "imax", "vfx"},
    "Music": {"music", "score", "soundtrack", "song", "songs", "sound", "composer"},
    "Pacing": {"pacing", "pace", "paced", "runtime", "length", "editing", "dragged", "drags", "rushed"},
}
SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+|\n+")
TOKEN = re.compile(r"[a-z][a-z'\-]*")


from .preprocess import clean_text, strip_emoji, non_latin_ratio

MAX_COMMENTS = 600
REASONS = ("empty_or_emoji_only", "too_short", "duplicate", "non_english", "hinglish", "neutral", "uncertain", "sample_limit", "model_skipped")


def _model_scores(texts):
    if not texts:
        return []
    if not SENTIMENT_API_URL:
        raise RuntimeError("SENTIMENT_API_URL is not set")
    results = []
    for start in range(0, len(texts), 40):
        batch = texts[start:start+40]
        for attempt in range(2):
            try:
                r = httpx.post(f"{SENTIMENT_API_URL}/predict_batch", json={"texts": batch}, headers={"x-api-key": SENTIMENT_API_KEY}, timeout=httpx.Timeout(150, connect=15))
                r.raise_for_status()
                rows = r.json()["results"]
                if len(rows) != len(batch):
                    raise RuntimeError("Model returned the wrong number of results")
                if any("reason" not in row for row in rows):
                    raise RuntimeError("Update the sentiment service to pipeline v2 (reason fields required)")
                results.extend(rows)
                break
            except Exception as exc:
                if attempt == 1 or (isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in (400, 401, 403, 404, 413)):
                    raise RuntimeError("Sentiment model request failed") from exc
                time.sleep(2)
    return results


def _reason(item):
    reason = item.get("reason")
    if reason:
        return reason if reason in REASONS else "model_skipped"
    label = item.get("label")
    conf = float(item.get("confidence") or 0)
    if label == "Skipped" or item.get("prob_positive", 1) is None:
        return "model_skipped"
    if label == "Neutral":
        return "neutral"
    if label not in ("Positive", "Negative"):
        return "model_skipped"
    if not math.isfinite(conf) or conf < MIN_CONFIDENCE:
        return "uncertain"
    return None

def verdict_for(pct: float | None) -> str:
    if pct is None:
        return "Not enough data"
    if pct >= 65:
        return "Mostly Positive"
    if pct <= 35:
        return "Mostly Negative"
    return "Mixed"


def analyze(comments: list[dict[str, Any]], source_errors: dict[str, str] | None = None, progress=None) -> dict[str, Any]:
    def bucket():
        return {"received": 0, "positive": 0, "negative": 0, "positive_examples": [], "negative_examples": [], "removed_by_reason": dict.fromkeys(REASONS, 0)}
    overall = bucket()
    aspects = {name: bucket() for name in ASPECTS}
    videos = {}
    positive, negative = [], []
    seen = set()
    submitted = 0
    emoji_cleaned = 0
    def remove(buckets, reason):
        for b in buckets: b["removed_by_reason"][reason] += 1
    def snapshot():
        for b in [overall, *aspects.values(), *videos.values()]:
            b["used"] = b["positive"] + b["negative"]
            b["removed"] = sum(b["removed_by_reason"].values())
            assert b["received"] == b["used"] + b["removed"]
        n_pos, n_neg = overall["positive"], overall["negative"]
        total = n_pos + n_neg
        pct = round(100*n_pos/total, 1) if total else None
        verdict = verdict_for(pct)
        def top(items): return [text for _, text in sorted(items, key=lambda x: -x[0])[:12]]
        def highlights(side, other):
            return sorted([{"aspect": n, "mentions": a[side], "examples": a[side+"_examples"]} for n,a in aspects.items() if a[side]>a[other]], key=lambda x:-x["mentions"])
        result = {"source":"youtube", "pipeline_version":2, "reviews_analyzed":total, "comments_received":overall["received"], "comments_used":total,
                  "sentences_scored":total, "scoring_unit":"comment", "positive_sentences":n_pos, "negative_sentences":n_neg,
                  "overall_positive_pct":pct, "overall_verdict":verdict, "filtering":{**overall, "emoji_cleaned":emoji_cleaned, "submitted_to_model":submitted},
                  "summary": f"{verdict}: {pct}% positive across {total} retained comments." if total else "No eligible directional comments.",
                  "aspects":aspects, "videos":videos, "pros":highlights("positive","negative"), "cons":highlights("negative","positive"), "positive_reviews":top(positive), "negative_reviews":top(negative)}
        if source_errors: result["source_errors"] = source_errors
        return deepcopy(result)

    for offset in range(0, len(comments), 40):
        pending = []
        for comment in comments[offset:offset+40]:
            raw = str(comment.get("text") or "")
            text = clean_text(raw)
            emoji_cleaned += int(strip_emoji(raw) != re.sub(r"\s+", " ", raw).strip())
            tokens = set(TOKEN.findall(text.lower()))
            video = videos.setdefault(str(comment.get("video_id") or "unknown"), bucket())
            buckets = [overall, video] + [aspects[n] for n, keys in ASPECTS.items() if tokens & keys]
            for b in buckets: b["received"] += 1
            fingerprint = re.sub(r"[^\w]+", " ", text.casefold()).strip()
            if not fingerprint or not any(c.isalpha() for c in text): reason = "empty_or_emoji_only"
            elif non_latin_ratio(text) > 0.3: reason = "non_english"
            elif len(TOKEN.findall(text.lower())) < 2: reason = "too_short"
            elif fingerprint in seen: reason = "duplicate"
            elif submitted >= MAX_COMMENTS: reason = "sample_limit"
            else: reason = None
            if reason:
                remove(buckets, reason)
                continue
            seen.add(fingerprint)
            pending.append((text, buckets))
            submitted += 1
        for (text, buckets), item in zip(pending, _model_scores([t for t, _ in pending])):
            reason = _reason(item)
            if reason:
                remove(buckets, reason)
                continue
            # Keep non-English detection conservative; the trained Hinglish model is evaluated first.
            try:
                # Short comments could never be removed by this rule; avoid wasted detection.
                if len(text.split()) >= 6:
                    from langdetect import detect_langs
                    langs = detect_langs(text)
                    if langs and langs[0].lang != "en" and langs[0].prob >= 0.95:
                        remove(buckets, "non_english")
                        continue
            except LangDetectException:
                pass
            side = item["label"].lower()
            sample = clean_text(item.get("cleaned_text") or text)[:300]
            (positive if side == "positive" else negative).append((float(item["confidence"]), sample))
            for b in buckets:
                b[side] += 1
                if len(b[side+"_examples"]) < 3: b[side+"_examples"].append(sample)
        if progress:
            progress(snapshot(), min(offset+40, len(comments)), len(comments))
    return snapshot()
