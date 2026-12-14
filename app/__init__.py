"""Expose the current application package at the existing app import path."""

from pathlib import Path

__path__.append(str(Path(__file__).resolve().parent.parent / "extractor_app"))
