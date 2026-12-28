"""Local AI assistant for Raspberry Pi 4: chat (Ollama) + alerting TTS (Piper).

Two responsibilities, deliberately in different processes/threads:

* ``sensors.py``  -- a dedicated **process** that samples temperature/humidity
  and never blocks, whatever the LLM or the speech engine is doing.
* ``alerts.py``   -- a **thread** that watches those readings, evaluates
  thresholds with hysteresis and drives a looping spoken alarm.
* ``app.py``      -- the chat REPL: text -> Ollama -> Piper -> speaker.

``audio.py`` and ``tts.py`` provide the shared, preemptible output path.
"""

__version__ = "1.0.0"
