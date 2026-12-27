"""What YouTube has in writing about one video: its title, description and captions, as JSON.

Run as a program of its own by video.py, so it can be stopped when it hangs and so an updated yt-dlp is used at once.
usage: video_fetch.py VIDEO_ID [FOLDER WITH A NEWER yt-dlp]
"""
import json
import re
import sys
import time


def track(info):
    """(link, kind) of the best captions in English: written by a person, else what YouTube heard."""
    for kind, tracks in (("written", info.get("subtitles")), ("heard", info.get("automatic_captions"))):
        tracks = tracks or {}
        names = sorted((n for n in tracks if re.match(r"en(?:$|-)", n)), key=lambda n: (n not in ("en-orig", "en", "en-GB"), n != "en-orig", n))
        for name in names:
            for form in tracks[name]:
                # tlang: a translation by YouTube, which it refuses to give
                if form.get("ext") == "json3" and form.get("url") and "tlang=" not in form["url"]:
                    return form["url"], kind
    return "", ""


def main():
    if len(sys.argv) > 2:
        sys.path.insert(0, sys.argv[2])
    from yt_dlp import YoutubeDL
    options = {"skip_download": True, "quiet": True, "no_warnings": True, "noprogress": True, "noplaylist": True, "cachedir": False,
               "socket_timeout": 15, "retries": 1, "extractor_retries": 1,
               "ignore_no_formats_error": True, "js_runtimes": {}}  # only the text is wanted, which needs neither
    with YoutubeDL(options) as ydl:
        try:
            info = ydl.extract_info("https://www.youtube.com/watch?v=" + sys.argv[1], download=False)
        except Exception as exc:
            return {"error": str(exc)[:500]}
        out = {k: info.get(k) for k in ("title", "description", "uploader", "duration", "thumbnail", "live_status")}
        out |= {"captions": [], "kind": ""}
        url, kind = track(info)
        if url:
            try:
                try:
                    answer = ydl.urlopen(url)
                except Exception:  # it refuses now and then, and not a moment later
                    time.sleep(4)
                    answer = ydl.urlopen(url)
                events = json.loads(answer.read()).get("events") or []
                said = ["".join(s.get("utf8") or "" for s in e.get("segs") or []) for e in events]
                out |= {"captions": [" ".join(s.split()) for s in said if s.strip()], "kind": kind}
            except Exception as exc:
                out["captions_error"] = str(exc)[:500]
        return out


if __name__ == "__main__":
    print(json.dumps(main()))
