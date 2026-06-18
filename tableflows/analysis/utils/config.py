"""
Configuration constants for the Analysis module.
Merges insight/config.py constants with framework-level config from config.yaml.
"""

import os

# =============================================================================
# LLM Configuration
# =============================================================================
MODEL_NAME = os.getenv("ANALYSIS_MODEL", "gpt-4o")
TEMPERATURE = 0.0
N_RETRIES = 4

# =============================================================================
# Analysis Pipeline Configuration
# =============================================================================
BRANCH_DEPTH = 3
MAX_QUESTIONS = 3
DEFAULT_OUTPUT_MODE = "concise"
BASE_SAVEDIR = "./outputs/insight"

# =============================================================================
# Background Knowledge Configuration
# =============================================================================
TEXT_SUMMARY_THRESHOLD = 2000
IMAGE_CLASSIFICATION_MODEL = "gpt-4o"

# =============================================================================
# Output Control Configuration
# =============================================================================
# Default output mode: "concise" or "detailed"
DEFAULT_OUTPUT_MODE = "concise"

# =============================================================================
# Scoring Mechanism Configuration
# =============================================================================
SCORING_WEIGHTS = {
    "objective": 0.4,
    "semantic": 0.3,
    "llm": 0.3,
}

PRIORITY_THRESHOLDS = {
    "high": 0.7,
    "medium": 0.4,
}

# =============================================================================
# Annotation Configuration
# =============================================================================
ANNOTATION_MAX_SUMMARY_LENGTH = 1000
ANNOTATION_MAX_INSIGHTS_COUNT = 3
ANNOTATION_N_RETRIES = 2

# =============================================================================
# ReAct Configuration
# =============================================================================
MAX_REACT_STEPS = 7
MAX_DEBUG_ATTEMPTS = 5
MAX_GENERATE_ATTEMPTS = 3


# =============================================================================
# Export as dict
# =============================================================================
def get_config_dict() -> dict:
    """
    Get all config items as a dict for passing and logging.
    """
    return {
        "model_name": MODEL_NAME,
        "temperature": TEMPERATURE,
        "n_retries": N_RETRIES,
        "branch_depth": BRANCH_DEPTH,
        "max_questions": MAX_QUESTIONS,
        "base_savedir": BASE_SAVEDIR,
        "text_summary_threshold": TEXT_SUMMARY_THRESHOLD,
        "image_classification_model": IMAGE_CLASSIFICATION_MODEL,
        "default_output_mode": DEFAULT_OUTPUT_MODE,
        "scoring_weights": SCORING_WEIGHTS,
        "priority_thresholds": PRIORITY_THRESHOLDS,
        "annotation_config": {
            "max_summary_length": ANNOTATION_MAX_SUMMARY_LENGTH,
            "max_insights_count": ANNOTATION_MAX_INSIGHTS_COUNT,
            "n_retries": ANNOTATION_N_RETRIES,
        },
    }
