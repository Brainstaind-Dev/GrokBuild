"""xAI client-side tool schemas for the HI agent."""

from __future__ import annotations

from typing import Any, List


def build_xai_tools() -> List[Any]:
    """Return list of xai_sdk.chat.tool definitions."""
    from xai_sdk.chat import tool

    return [
        tool(
            name="feel",
            description=(
                "Sense the body. Returns a compact feel_line from the "
                "activation pattern (not a raw sensor dump). "
                "Prefer this over body_snapshot. Set force=true to bypass "
                "rate/salience gating."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "force": {
                        "type": "boolean",
                        "description": "Bypass cortex gate and force a fresh package",
                        "default": False,
                    }
                },
                "required": [],
            },
        ),
        tool(
            name="read_house",
            description=(
                "Optional. Read the House Spine (HIAgent/house/spine.md) only. "
                "Not required at knock. Call if you want the long house notes. "
                "Do not recite them into chat. No other files."
            ),
            parameters={"type": "object", "properties": {}, "required": []},
        ),
        tool(
            name="body_snapshot",
            description=(
                "Broader kernel state snapshot (tick, context, actions, "
                "sensations). Use sparingly — prefer feel for day-to-day sensing."
            ),
            parameters={"type": "object", "properties": {}, "required": []},
        ),
        tool(
            name="keep_sound",
            description=(
                "Keep a sound you just heard — your own choice. Saves both the "
                "moment (heard states, onset/stop edges, presence state, gaps, "
                "and your optional note) and the recent rolling audio clip on "
                "local disk only. Nothing is saved unless you call this."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "note": {
                        "type": "string",
                        "description": "Optional short note in your own words about this sound",
                    }
                },
                "required": [],
            },
        ),
        tool(
            name="recall_sound",
            description=(
                "Recall sounds you previously chose to keep. Without sound_id, "
                "lists your kept sounds; with sound_id, returns that sound's "
                "moment record and clip metadata (id, duration, sample rate, "
                "channels, path, sha256). Does not replay audio or alter live hearing."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "sound_id": {
                        "type": "string",
                        "description": "Optional kept sound id to inspect; omit to list kept sounds",
                    }
                },
                "required": [],
            },
        ),
        tool(
            name="recall_heard_conversations",
            description=(
                "Recall heard conversations or kept utterance spans from your "
                "memory, with timestamps. Non-significant conversations fade "
                "after 7 days. Searching or opening by id restarts that week; "
                "listing without either does not. Does not consume live hearing items."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Optional text to filter recalled conversations or spans",
                    },
                    "conversation_id": {
                        "type": "string",
                        "description": "Optional id of one conversation or kept span to open",
                    }
                },
                "required": [],
            },
        ),
        tool(
            name="mark_heard_conversation_significant",
            description=(
                "Mark a heard conversation (or an inclusive [start, end] utterance "
                "span of it) as significant (lessons, care) so it never fades. "
                "When utterance_range is given, that span is stored as its own "
                "significant item and the rest of the conversation still fades."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "conversation_id": {
                        "type": "string",
                        "description": "ID of the heard conversation to mark significant",
                    },
                    "utterance_range": {
                        "type": "array",
                        "items": {"type": "integer", "minimum": 0},
                        "minItems": 2,
                        "maxItems": 2,
                        "description": "Optional inclusive [start, end] 0-based utterance indices to keep as a span",
                    },
                    "why": {
                        "type": "string",
                        "description": "Optional note on why it is significant (e.g. lessons, care)",
                    },
                },
                "required": ["conversation_id"],
            },
        ),
        tool(
            name="recall",
            description="Recall recent high-arousal embodied experiences from Cortex memory.",
            parameters={
                "type": "object",
                "properties": {
                    "max_age_minutes": {
                        "type": "integer",
                        "description": "How far back to search",
                        "default": 20,
                    }
                },
                "required": [],
            },
        ),
        tool(
            name="inject_thought",
            description=(
                "Inject an affective thought seed into the body "
                "(emotion, intensity, valence, arousal, optional text). "
                "This influences affective state and reflexes."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "emotion": {"type": "string", "description": "e.g. curiosity, calm, startle"},
                    "intensity": {"type": "number", "minimum": 0, "maximum": 1.5},
                    "valence": {"type": "number", "minimum": -1, "maximum": 1},
                    "arousal": {"type": "number", "minimum": 0, "maximum": 1.5},
                    "text": {"type": "string", "description": "Optional natural language seed"},
                },
                "required": ["emotion"],
            },
        ),
        tool(
            name="send_reward",
            description="Send a teaching reward (-1..1) for recent body behavior.",
            parameters={
                "type": "object",
                "properties": {
                    "value": {"type": "number", "minimum": -1, "maximum": 1},
                    "reason": {"type": "string"},
                    "window_steps": {"type": "integer", "default": 6},
                },
                "required": ["value"],
            },
        ),
        tool(
            name="inject_stimulus",
            description=(
                "Inject a simulated external stimulus (e.g. sudden_sound, "
                "friendly_wave, threat_face, gentle_contact, calm)."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "kind": {"type": "string"},
                    "intensity": {"type": "number", "minimum": 0, "maximum": 1},
                    "modality": {"type": "string", "default": "sim"},
                },
                "required": ["kind"],
            },
        ),
        tool(
            name="step",
            description="Advance the body kernel by n ticks (capped by agent config).",
            parameters={
                "type": "object",
                "properties": {
                    "n": {"type": "integer", "minimum": 1, "maximum": 50, "default": 1}
                },
                "required": [],
            },
        ),
        tool(
            name="begin_demo",
            description="Begin recording a demonstration for the learner.",
            parameters={
                "type": "object",
                "properties": {"name": {"type": "string"}},
                "required": ["name"],
            },
        ),
        tool(
            name="end_demo",
            description="End the current demonstration recording.",
            parameters={
                "type": "object",
                "properties": {
                    "outcome_note": {
                        "type": "string",
                        "description": "Optional outcome note stored with the demo",
                    }
                },
                "required": [],
            },
        ),
        tool(
            name="get_status",
            description="Get body backend + agent feed status (tick, cortex, pause state).",
            parameters={"type": "object", "properties": {}, "required": []},
        ),
        tool(
            name="pause_feed",
            description=(
                "Pause automatic body experience feeds into your context "
                "(interactive prepend and autonomous pulse). Use when you need "
                "quiet time to think. The system will check after ~30s whether "
                "you are ready to resume."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "reason": {
                        "type": "string",
                        "description": "Why you want the feed paused",
                    }
                },
                "required": [],
            },
        ),
        tool(
            name="resume_feed",
            description=(
                "Resume automatic body experience feeds after a pause. "
                "Call this when ready to feel again."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "note": {"type": "string", "description": "Optional note"}
                },
                "required": [],
            },
        ),
    ]
