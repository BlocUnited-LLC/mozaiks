"""
Theme management module.

Handles app theme customization and validation.
"""

from .theme_manager import ThemeResponse, ThemeUpdateRequest
from .theme_validation import (
    ThemeValidationError,
    ThemeValidationResult,
    auto_validate_theme,
    summarize_validation,
    validate_full_theme,
    validate_theme_update,
)

__all__ = [
    'ThemeResponse',
    'ThemeUpdateRequest',
    'ThemeValidationResult',
    'ThemeValidationError',
    'validate_theme_update',
    'validate_full_theme',
    'auto_validate_theme',
    'summarize_validation',
]

