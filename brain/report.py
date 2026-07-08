"""
report.py — the Whisper Full Report: WHY a signal has its confidence, in plain sight.

Two halves, deliberately separated by cost:
  1. The receipt — confidence_explain() from the ledger. Deterministic, free,
     always available: per-source trust, corroboration saturation, event-type
     record, freshness decay, and what would move the score up or down.
  2. The brief — a short Haiku-written summary of the corroborating headlines
     and what to watch next. Generated ON CLICK only, cached per ticker until
     the story actually changes, headline-capped. With no ANTHROPIC_API_KEY it
     falls back to a template brief built from the same data, so the report
     never goes dark — same degrade-gracefully pattern as news_intelligence.
"""
import os
import time
import logging
from datetime import datetime, timezone

from brain.signal_ledger import SignalLedger

log = logging.getLogger("Midas.Report")

# Cost caps, same env-overridable style as the classifier.
MAX_HEADLINES = int(os.getenv("MIDAS_REPORT_MAX_HEADLINES", "20"))
_CACHE_TTL_S = int(os.getenv("MIDAS_REPORT_CACHE_S", "1800"))
_CACHE_MAX = 200

# ticker -> {"fp": fingerprint, "ts": epoch, "summary": {...}}
_summary_cache = {}

_SYSTEM = """You are the desk editor of The Midas Wire, a market-whispers newspaper.
You will get: a ticker, its whisper stage (leak/whisper/swell/hauler), direction,
confidence score, and the corroborating headlines with their sources.

Write a tight brief in 2-3 short paragraphs, plain language, no hype.
PLAIN TEXT ONLY: no markdown, no #headers, no **bold**, no bullet lists —
just paragraphs separated by a blank line. Cover, in order:
1. THE STORY — what is actually being reported, synthesized across the headlines.
2. THE SIGNAL — how solid this looks: which sources corroborate, whether they are
   independent or echoing each other, anything that smells like noise.
3. WHAT TO WATCH — the concrete next thing that would confirm or kill this signal.

Judge only from the headlines given. If they are thin or contradictory, say so.
Never invent facts, numbers, or sources. No investment advice, no "you should"."""


def _client():
    """Anthropic client or None — never raises (no SDK / no key = keyless mode)."""
    try:
        import anthropic
    except ImportError:
        return None
    if not os.getenv("ANTHROPIC_API_KEY"):
        return None
    return anthropic.Anthropic()


def _fingerprint(events):
    """Changes only when the story does — new mention or new event."""
    return "|".join(f"{e['id']}:{e.get('mentions', 0)}:{e.get('last_seen', '')}"
                    for e in events)


def _headline_block(events):
    """Newest-first headlines across the ticker's events, capped for cost."""
    arts = []
    for ev in events:
        for m in ev.get("mentions_log", []):
            arts.append({"title": m.get("title") or "", "source": m.get("source") or "",
                         "sentiment": m.get("sentiment") or "neutral", "ts": m.get("ts") or ""})
    arts.sort(key=lambda a: a["ts"], reverse=True)
    arts = [a for a in arts if a["title"]][:MAX_HEADLINES]
    return arts


def _ai_brief(ticker, stage, direction, confidence, arts, model=None):
    """One small Haiku call. Returns text or None on any failure."""
    client = _client()
    if client is None:
        return None
    lines = "\n".join(f"- [{a['source']}] ({a['sentiment']}) {a['title']}" for a in arts)
    prompt = (f"Ticker: {ticker}\nStage: {stage}\nDirection: {direction}\n"
              f"Confidence: {round(confidence)}\n\nHeadlines (newest first):\n{lines}")
    try:
        resp = client.messages.create(
            model=model or os.getenv("ANTHROPIC_MODEL", "claude-haiku-4-5"),
            max_tokens=450,
            system=[{"type": "text", "text": _SYSTEM,
                     "cache_control": {"type": "ephemeral"}}],
            messages=[{"role": "user", "content": prompt}],
        )
        text = next((b.text for b in resp.content if b.type == "text"), "").strip()
        return text or None
    except Exception as e:
        log.warning(f"Report brief failed for {ticker}: {e}")
        return None


def _template_brief(ticker, stage, direction, confidence, arts, explain):
    """Keyless fallback — an honest brief built from the same data, no model."""
    n_src = len({a["source"] for a in arts if a["source"]})
    newest = arts[0]["title"] if arts else "no recorded headlines"
    hours = explain.get("recency", {}).get("hours_since_last", 0)
    p1 = (f"{ticker} is at the '{stage}' stage, leaning {direction}, "
          f"confidence {round(confidence)}. Latest: “{newest}”")
    p2 = (f"{len(arts)} recorded mention{'s' if len(arts) != 1 else ''} across "
          f"{n_src} source{'s' if n_src != 1 else ''}; the score counts only "
          f"independent corroboration, weighted by each source's track record. "
          f"Last heard {hours}h ago.")
    p3 = ("What to watch: a new independent source picking this up raises the score; "
          "silence decays it. Set ANTHROPIC_API_KEY for an AI-written brief of the "
          "story itself.")
    return "\n\n".join([p1, p2, p3])


def build_report(ticker: str) -> dict:
    """
    The Full Report for one ticker: confidence receipt(s) + a summary brief.
    Always returns a well-formed dict; {"available": False} when the ledger has
    never heard of the ticker (e.g. keyless wire cards, which are not ledger-backed).
    """
    led = SignalLedger()
    tk = (ticker or "").upper()
    events = [ev for ev in led.state["events"].values() if ev.get("ticker") == tk]
    if not events:
        return {"ticker": tk, "available": False}

    events.sort(key=lambda e: led.confidence(e), reverse=True)
    top = events[0]
    confidence = led.confidence(top)
    stage = led.stage(top)
    direction = led.direction(top)
    explain = led.confidence_explain(top)
    arts = _headline_block(events)

    # Brief: cache until the story changes or the TTL passes.
    fp = _fingerprint(events)
    hit = _summary_cache.get(tk)
    if hit and hit["fp"] == fp and time.time() - hit["ts"] < _CACHE_TTL_S:
        summary = hit["summary"]
    else:
        text = _ai_brief(tk, stage, direction, confidence, arts)
        summary = {"text": text or _template_brief(tk, stage, direction, confidence,
                                                   arts, explain),
                   "ai": bool(text),
                   "generated_at": datetime.now(timezone.utc).isoformat()}
        if len(_summary_cache) >= _CACHE_MAX:
            _summary_cache.pop(next(iter(_summary_cache)))
        _summary_cache[tk] = {"fp": fp, "ts": time.time(), "summary": summary}

    other = [{"event_type": ev["event_type"], "stage": led.stage(ev),
              "confidence": led.confidence(ev), "direction": led.direction(ev),
              "source_count": len(ev["sources"])} for ev in events[1:5]]

    return {
        "ticker": tk, "available": True,
        "confidence": confidence, "stage": stage, "direction": direction,
        "event_type": top["event_type"],
        "first_seen": top.get("first_seen"), "last_seen": top.get("last_seen"),
        "explain": explain,
        "summary": summary,
        "headlines_used": len(arts),
        "other_events": other,
    }
