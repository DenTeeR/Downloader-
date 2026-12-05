"""Serialization for music requests stored between radio sessions."""
from __future__ import annotations

from dataclasses import asdict

from ..platforms import Platform
from .downloader import Job
from .spotify import SpotifyTrack


def encode_job(job: Job) -> dict:
    return asdict(job)


def decode_job(data: dict) -> Job:
    track = data.get("spotify")
    return Job(**{
        **data, "platform": Platform(data["platform"]),
        "spotify": SpotifyTrack(**track) if track else None,
    })
