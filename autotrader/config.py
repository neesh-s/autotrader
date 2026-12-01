"""Loads config.toml and Alpaca credentials from .env."""
from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent


@dataclass
class Credentials:
    api_key: str
    secret_key: str
    paper: bool


def load_config(path: str | Path = ROOT / "config.toml") -> dict:
    with open(path, "rb") as f:
        return tomllib.load(f)


def load_credentials() -> Credentials:
    load_dotenv(ROOT / ".env")
    key, secret = os.getenv("ALPACA_API_KEY"), os.getenv("ALPACA_SECRET_KEY")
    if not key or not secret or key == "your_key_here":
        raise SystemExit("Missing Alpaca keys: copy .env.example to .env and fill them in.")
    paper = os.getenv("ALPACA_PAPER", "true").strip().lower() not in ("false", "0", "no")
    return Credentials(key, secret, paper)
