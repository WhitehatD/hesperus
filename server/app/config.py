"""
Hesperus Server — Configuration
Environment-based settings using pydantic-settings.
"""

from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    # ── App ─────────────────────────────────────────────
    app_name: str = "Hesperus — Autonomous IoT Visual Monitoring"
    debug: bool = True

    # ── MQTT ────────────────────────────────────────────
    mqtt_broker_host: str = "localhost"
    mqtt_broker_port: int = 1883
    mqtt_topic_commands: str = "device/stm32/commands"
    mqtt_topic_status: str = "device/stm32/status"
    mqtt_topic_dashboard_images: str = "dashboard/images/new"
    mqtt_topic_dashboard_analysis: str = "dashboard/analysis/new"
    mqtt_topic_dashboard_schedules: str = "dashboard/schedules/updated"

    # ── Database ────────────────────────────────────────
    database_url: str = "sqlite+aiosqlite:///./data/thesis.db"

    # ── AI Backends ─────────────────────────────────────
    # OpenRouter is the PRODUCTION default as of 2026-08-19 (one key,
    # OpenAI-compatible API, provider-agnostic model routing) — chat
    # planning/tool-use, schedule generation, and image analysis all prefer
    # it when openrouter_api_key is set. Hybrid routing: a cheap
    # tools-capable model for chat/schedule planning (never sees images),
    # a vision-capable model for image analysis — see planner/analysis
    # model settings below. Does NOT alter the frozen benchmark methodology
    # already published in results/findings_v3.md — those numbers were
    # measured against direct provider APIs and are historical; the
    # anthropic_api_key/gemini_api_key/vllm_* settings below stay in place
    # for scripts/run_benchmark.py and manual model_key selection. Only the
    # going-forward production system's default wiring changed.
    anthropic_api_key: str = ""
    claude_sonnet_model: str = "claude-sonnet-4-6"
    claude_haiku_model: str = "claude-haiku-4-5-20251001"

    openrouter_api_key: str = ""
    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    # Used for the chat tool-use loop + schedule generation — text-only in
    # practice (this role never reasons about images), so the selection
    # criterion is cost + tool-calling reliability, not vision capability.
    # Cheapest tools-capable model on OpenRouter as of 2026-08-19 per live
    # pricing check (it happens to also support vision, unused here).
    #
    # 2026-11-12: switched from qwen/qwen3.7-flash, which OpenRouter now
    # refuses for this account with "404 - 0 endpoints ... ZDR violation":
    # the account requires zero-data-retention providers and that model has
    # none. qwen3.6-35b-a3b has several ZDR providers and picked the right
    # tool (with confirm=false on delete) in a live probe; openai/gpt-oss-120b
    # also passed and is the fallback. List ZDR endpoints with
    # GET https://openrouter.ai/api/v1/endpoints/zdr.
    openrouter_planner_model: str = "qwen/qwen3.6-35b-a3b"
    # Vision model for image analysis. Same model family already benchmarked
    # in results/findings_v3.md (self-hosted Qwen3-VL-30B-A3B) — known T1
    # quality tier — via OpenRouter instead of the VPN-gated Ernis tunnel.
    openrouter_analysis_model: str = "qwen/qwen3-vl-30b-a3b-instruct"
    # Which implementation makes the OpenRouter calls. Both stay in the
    # codebase on purpose and behave the same from the outside:
    #   "sdk"       — written straight on the OpenAI SDK
    #   "langchain" — the agent loop is a LangGraph StateGraph
    #                 (app/agent/graph.py); schedule planning and image
    #                 analysis are LangChain chains (build_planning_chain in
    #                 app/planning/engine.py, build_analysis_chain in
    #                 app/analysis/engine.py)
    llm_framework: str = "sdk"

    # ── RAG over past findings (app/rag/findings.py) ─────
    # Embedding model for the semantic half of the hybrid search, served by
    # OpenRouter (probed 2026-11-12: available under the account's ZDR rule).
    rag_embedding_model: str = "openai/text-embedding-3-small"

    # ── Owner login (app/auth.py) ───────────────────────
    # The one password for the dashboard, the API and the phone camera page.
    # Empty = login disabled (local dev). Production MUST set OWNER_PASSWORD.
    owner_password: str = ""

    # Alternate vision backends (thesis multi-backend benchmark)
    # Each open-weight model runs on its own llama-server instance — the
    # *_base_url settings let the engine pick the right backend by model_key.
    vllm_base_url: str = "http://localhost:8001/v1"          # qwen3-vl (30B)
    vllm_model: str = "Qwen/Qwen3-VL-30B-A3B"
    vllm_qwen25_base_url: str = "http://localhost:8002/v1"   # qwen2.5-vl (3B)
    vllm_qwen25_model: str = "Qwen/Qwen2.5-VL-3B-Instruct"
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3-flash"

    # ── Storage ─────────────────────────────────────────
    upload_dir: str = "./data/uploads"
    firmware_dir: str = "./data/firmware"

    # ── Firmware OTA ───────────────────────────────────
    firmware_upload_token: str = ""  # API key for CI firmware uploads (empty = no auth)

    # ── MQTT Auth ───────────────────────────────────────
    # Empty = anonymous (dev only — mosquitto.conf allows it). Production uses
    # mosquitto.prod.conf (allow_anonymous false); these must be set to match
    # the password_file generated at deploy time (see infra/deploy.sh).
    mqtt_username: str = ""
    mqtt_password: str = ""

    # ── WiFi Config Encryption ────────────────────────
    # Fernet key for encrypting WiFi passwords at rest.
    # Generate with: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    wifi_config_encryption_key: str = ""

    # ── Cameras (app/devices) ─────────────────────────
    # Cameras running the Hesperus device agent dial out to this SSH gateway and
    # hold a reverse tunnel, so the server controls them with no port forward on
    # the camera's network. 0 disables the gateway.
    device_gateway_port: int = 2223
    # Where cameras reach the gateway (DNS-only name, not proxied). Goes into
    # adoption codes. Port defaults to device_gateway_port.
    device_gateway_public_host: str = ""
    device_gateway_public_port: int = 0
    # Loopback ports handed out to cameras for their HTTPS and RTSP, two each.
    device_gateway_port_range: str = "20000-20999"
    # Gateway host key and (dev only) the camera-login key live here.
    device_data_dir: str = "./data/devices"
    # Fernet key encrypting camera logins at rest. Production must set it.
    device_secret_key: str = ""
    # Address the camera tunnels listen on inside this container. Loopback by
    # default; production uses 0.0.0.0 so the go2rtc container on the private
    # compose network can read the camera's RTSP (the ports are never published).
    device_tunnel_bind: str = "127.0.0.1"
    # Hostname this server is reached by from the go2rtc container.
    device_tunnel_host: str = "127.0.0.1"
    # go2rtc (live video relay, WebRTC with MSE fallback). Empty = live view off.
    go2rtc_url: str = ""

    model_config = {"env_file": ".env", "env_file_encoding": "utf-8"}


settings = Settings()
