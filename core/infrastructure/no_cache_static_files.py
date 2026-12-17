from starlette.staticfiles import StaticFiles


class NoCacheStaticFiles(StaticFiles):
    """StaticFiles whose responses the browser must revalidate before reuse.

    Without a Cache-Control header the OBS browser source (Chromium) caches
    the overlay JS/CSS heuristically and kept running a weeks-old overlay after
    updates. "no-cache" still lets it keep the file: each use is a cheap
    conditional request (ETag -> 304 when unchanged)."""

    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-cache"
        return response
