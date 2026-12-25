import os
from dataclasses import dataclass
from pathlib import Path

try:
    from dotenv import load_dotenv
    load_dotenv(override=False)
    root_dir = Path(__file__).resolve().parents[2]
    load_dotenv(root_dir / ".env", override=False)
    google_env = root_dir / ".env.google"
    if google_env.exists():
        load_dotenv(google_env, override=False)
except Exception:
    pass


@dataclass(frozen=True)
class Settings:
    app_env: str = os.getenv("APP_ENV", "development")
    database_url: str = os.getenv(
        "DATABASE_URL",
        "postgresql+psycopg2://postgres:changeme@127.0.0.1:5434/certautofill",
    )
    db_pool_size: int = int(os.getenv("DB_POOL_SIZE", "20"))
    db_max_overflow: int = int(os.getenv("DB_MAX_OVERFLOW", "20"))
    max_upload_size_mb: int = int(os.getenv("MAX_UPLOAD_SIZE_MB", "25"))
    max_pdf_pages: int = int(os.getenv("MAX_PDF_PAGES", "3"))
    max_image_dimension: int = int(os.getenv("MAX_IMAGE_DIMENSION", "8000"))
    min_image_dimension: int = int(os.getenv("MIN_IMAGE_DIMENSION", "300"))
    max_image_pixels: int = int(os.getenv("MAX_IMAGE_PIXELS", "60000000"))
    auto_downscale_threshold: int = int(os.getenv("AUTO_DOWNSCALE_THRESHOLD", "3500"))
    auto_downscale_target: int = int(os.getenv("AUTO_DOWNSCALE_TARGET", "2500"))
    max_pdf_canvas_dimension: int = int(os.getenv("MAX_PDF_CANVAS_DIMENSION", "5000"))
    rate_limit_per_minute: int = int(os.getenv("RATE_LIMIT_PER_MINUTE", "60"))
    # Only trust X-Forwarded-For when a reverse proxy is guaranteed in front.
    trust_proxy_headers: bool = os.getenv("TRUST_PROXY_HEADERS", "false").lower() == "true"
    upload_temp_dir: str = os.getenv("UPLOAD_TEMP_DIR", "/tmp/cert_uploads")
    temp_file_ttl_hours: int = int(os.getenv("TEMP_FILE_TTL_HOURS", "6"))
    # Tolak upload baru bila job queued tertua sudah lebih tua dari ini (0 = mati).
    queue_backpressure_seconds: int = int(os.getenv("QUEUE_BACKPRESSURE_SECONDS", "1800"))
    job_lease_seconds: int = int(os.getenv("JOB_LEASE_SECONDS", "900"))
    storage_cleanup_interval_seconds: int = int(os.getenv("STORAGE_CLEANUP_INTERVAL_SECONDS", "300"))
    worker_concurrency: int = int(os.getenv("WORKER_CONCURRENCY", "2"))
    worker_heartbeat_seconds: int = int(os.getenv("WORKER_HEARTBEAT_SECONDS", "15"))
    worker_heartbeat_stale_seconds: int = int(os.getenv("WORKER_HEARTBEAT_STALE_SECONDS", "60"))
    # Port metrik terpisah (0 = nonaktif). Berguna saat endpoint /metrics ikut
    # mengantre di threadpool ketika server jenuh.
    metrics_port: int = int(os.getenv("METRICS_PORT", "0"))
    worker_idle_backoff_max_seconds: int = int(os.getenv("WORKER_IDLE_BACKOFF_MAX_SECONDS", "5"))
    min_text_length: int = int(os.getenv("MIN_TEXT_LENGTH", "80"))
    enable_ocr_fallback: bool = os.getenv("ENABLE_OCR_FALLBACK", "true").lower() == "true"
    # EXP-INDRA-LLM-001: Indra OCR (datalab-to/indra-ocr, 1M param ONNX CPU).
    # Default TRUE untuk memangkas latensi OCR (~0.4s vs 3.5s). Jika FALSE,
    # fallback ke RapidOCR+Tesseract klasik.
    enable_indra_ocr: bool = os.getenv("ENABLE_INDRA_OCR", "true").lower() == "true"
    primary_ocr_engine: str = os.getenv("PRIMARY_OCR_ENGINE", "indra").lower()
    indra_ocr_threads: int = int(os.getenv("INDRA_OCR_THREADS", "2"))
    indra_ocr_variant: str = os.getenv("INDRA_OCR_VARIANT", "default").lower()
    # NC-001 (PASS eksperimen): 2-pass nomor — re-OCR region nomor (re-render
    # PDF zoom tinggi), prepend bila beda dari baseline. DEFAULT FALSE: diukur
    # lazy (nomor hilang) = 0/18 gain; varian penuh ~+2-10s/cert utk +3pt.
    enable_ocr_number_2pass: bool = os.getenv("ENABLE_OCR_NUMBER_2PASS", "false").lower() == "true"
    # EXP-OCR-LATENCY-001: thread intra-op ONNX Runtime untuk RapidOCR.
    # 0 = otomatis mengikuti kuota CPU cgroup container; -1 = default library
    # (jumlah core host, oversubscribe bila container dibatasi --cpus).
    ocr_rapid_threads: int = int(os.getenv("OCR_RAPID_THREADS", "0"))
    # PROD-002 (port produksi organizer v3+R6+format + nomor, 0 LLM): normalisasi
    # pasca-organizer_v2 (R0/PREFIX_HELD/R2/R6 + F1 alias + F3 BEM FKM + nomor
    # SERT/dot/space). DEFAULT FALSE — eksperimen belum final (handoff v29);
    # aktifkan via ENABLE_ORGANIZER_NORMALIZATION=true setelah re-eval disetujui.
    enable_organizer_normalization: bool = os.getenv("ENABLE_ORGANIZER_NORMALIZATION", "false").lower() == "true"
    # Combined v2 Staging (dummy port 0 LLM bundle: AKT-005 + ORG-004 + PROD-002 + ROUTER-004):
    # DEFAULT FALSE (gated) — aktifkan via ENABLE_COMBINED_V2=true untuk aktivasi staging pipeline.
    enable_combined_v2: bool = os.getenv("ENABLE_COMBINED_V2", "false").lower() == "true"
    # Combined v3 Staging (composite 0 LLM bundle: AKT-006 + ORG-006 + NUM-003 + DATE-002 + ROUTER-006):
    # DEFAULT FALSE (gated) — aktifkan via ENABLE_COMBINED_V3=true untuk aktivasi staging pipeline.
    enable_combined_v3: bool = os.getenv("ENABLE_COMBINED_V3", "false").lower() == "true"
    # Combined v4 Staging (EXP-V4-001: Robust Acronym & Metrology, 0 LLM):
    # DEFAULT FALSE (gated) — aktifkan via ENABLE_COMBINED_V4=true untuk aktivasi staging pipeline.
    enable_combined_v4: bool = os.getenv("ENABLE_COMBINED_V4", "false").lower() == "true"
    # Combined v4.1 Staging (EXP-V4-002: Minor Staging Refinement, 0 LLM):
    # DEFAULT FALSE (gated) — aktifkan via ENABLE_COMBINED_V4_1=true untuk aktivasi staging pipeline.
    enable_combined_v4_1: bool = os.getenv("ENABLE_COMBINED_V4_1", "false").lower() == "true"
    # Combined v4.2 menjadi fallback offline resmi. Default true saat Gemini gagal.
    enable_combined_v4_2: bool = os.getenv("ENABLE_COMBINED_V4_2", "true").lower() == "true"
    max_job_retries: int = int(os.getenv("MAX_JOB_RETRIES", "3"))
    processing_mode: str = os.getenv("PROCESSING_MODE", "background").lower()
    db_worker_poll_seconds: int = int(os.getenv("DB_WORKER_POLL_SECONDS", "1"))
    # v8: LLM tingkat (Ollama) + router. Default LLM off agar produksi tetap
    # deterministik tanpa Ollama; aktifkan via ENABLE_LLM_TINGKAT=true.
    enable_llm_tingkat: bool = os.getenv("ENABLE_LLM_TINGKAT", "false").lower() == "true"
    ollama_host: str = os.getenv("OLLAMA_HOST", "http://127.0.0.1:11434")
    ollama_model: str = os.getenv("OLLAMA_MODEL", "llama3.1:8b")
    # KHP master-aware pipeline aktif di produksi setelah promosi resmi staging.
    enable_khp_master_staging: bool = os.getenv("ENABLE_KHP_MASTER_STAGING", "true").lower() == "true"
    khp_aucc_sql_path: str = os.getenv("KHP_AUCC_SQL_PATH", "khp/aucc.sql")
    # Production Tesseract-to-Gemini path: V2 scope-aware prompt plus
    # structural title/organizer boundaries. Default true; disable to route
    # documents directly through offline extraction.
    enable_tesseract_gemini: bool = os.getenv("ENABLE_TESSERACT_GEMINI", "true").lower() == "true"
    google_api_key: str | None = os.getenv("GOOGLE_API_KEY")
    google_gemini_model: str = os.getenv("GOOGLE_GEMINI_MODEL", "gemini-3.1-flash-lite")
    gemini_timeout_seconds: float = float(os.getenv("GEMINI_TIMEOUT_SECONDS", "30.0"))
    opencode_go_api_key: str | None = os.getenv("OPENCODE_GO_API_KEY")
    opencode_go_base_url: str = os.getenv(
        "OPENCODE_GO_BASE_URL",
        "https://opencode.ai/inference/go/systemone/v1/systemone",
    )
    opencode_go_model: str = os.getenv("OPENCODE_GO_MODEL", "jev-1.16")
    jev_classifier_mode: str = os.getenv("JEV_CLASSIFIER_MODE", "off").lower()
    jev_timeout_seconds: float = float(os.getenv("JEV_TIMEOUT_SECONDS", "8.0"))
    jev_max_retries: int = int(os.getenv("JEV_MAX_RETRIES", "1"))
    jev_circuit_failure_threshold: int = int(
        os.getenv("JEV_CIRCUIT_FAILURE_THRESHOLD", "2")
    )
    jev_circuit_cooldown_seconds: float = float(
        os.getenv("JEV_CIRCUIT_COOLDOWN_SECONDS", "60.0")
    )
    admin_username: str = os.getenv("ADMIN_USERNAME", "admin")
    admin_password: str = os.getenv("ADMIN_PASSWORD", "")
    # API Key Authentication (prefix sk-, optional for internal mode)
    api_keys: str = os.getenv("API_KEYS", os.getenv("API_KEY", ""))
    require_api_key: bool = os.getenv("REQUIRE_API_KEY", "false").lower() == "true"
    cors_allowed_origins: str = os.getenv("CORS_ALLOWED_ORIGINS", "")

settings = Settings()
