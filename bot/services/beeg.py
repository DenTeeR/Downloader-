"""Handle the Beeg playback service when the public extractor has no formats."""
from urllib.parse import urljoin, urlsplit

from yt_dlp.extractor.common import InfoExtractor
from yt_dlp.utils import ExtractorError, int_or_none


class BeegPlaybackIE(InfoExtractor):
    _VALID_URL = r"https://(?:www\.)?beeg\.com/(?:video/)?-?(?P<id>[0-9]+)/?$"
    IE_NAME = "beeg-playback"

    def _real_extract(self, url):
        public_id = self._match_id(url)
        identifier = str(int(public_id))
        headers = {"Origin": "https://beeg.com", "Referer": "https://beeg.com/"}
        endpoint = "https://store.externulls.com"
        metadata = self._download_json(f"{endpoint}/facts/file/{identifier}", public_id,
                                       headers=headers, fatal=False)
        if not isinstance(metadata, dict):
            metadata = {}
        address = self._download_webpage(f"{endpoint}/video/play_url/{identifier}", public_id,
                                         headers=headers).strip()
        playlist = urljoin("https://video.externulls.com/", address)
        parsed = urlsplit(playlist)
        if parsed.scheme != "https" or parsed.netloc not in {"video.externulls.com", "video.beeg.com"}:
            raise ExtractorError("Beeg playback returned an unsupported address", expected=True)
        if not address or len(address) > 8192 or any(character.isspace() for character in address):
            raise ExtractorError("Beeg playback address is invalid", expected=True)
        formats = self._extract_m3u8_formats(playlist, public_id, ext="mp4", headers=headers)
        details = metadata.get("file") or {}
        title = (details.get("stuff") or {}).get("sf_name")
        if not title:
            title = next((item.get("cd_value") for item in details.get("data") or []
                          if isinstance(item, dict) and item.get("cd_column") == "sf_name"), None)
        thumb = None
        if str(details.get("id")) == identifier:
            offsets = [offset for fact in metadata.get("fc_facts") or [] if isinstance(fact, dict)
                       and isinstance(fact.get("fc_thumbs"), list) for offset in fact["fc_thumbs"]
                       if type(offset) is int and 0 <= offset < 2**31]
            if offsets:
                thumb = f"https://thumbs.externulls.com/videos/{identifier}/{offsets[-1]}.webp?w=640"
        return {"id": public_id, "title": title or public_id, "formats": formats,
                "thumbnail": thumb, "duration": int_or_none(details.get("fl_duration")),
                "http_headers": headers}
