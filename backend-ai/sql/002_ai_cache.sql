CREATE TABLE IF NOT EXISTS ai_summary_cache (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    material_id BIGINT UNSIGNED NOT NULL,
    content_hash CHAR(64) NOT NULL,
    model_name VARCHAR(120) NOT NULL,
    summary_text MEDIUMTEXT NOT NULL,
    key_points_json JSON NOT NULL,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    UNIQUE KEY uq_ai_summary_material_hash (material_id, content_hash),
    KEY idx_ai_summary_hash (content_hash)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
