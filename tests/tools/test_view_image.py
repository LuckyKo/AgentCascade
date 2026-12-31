"""Unit tests for the view_image tool (agent_cascade/tools/custom/file_ops.py::ViewImage).

Focus: the image item is deliberately left UNCAPTIONED so the router's return-path guard
(``_has_uncaptioned_images``) triggers a GENUINE vision/LLM caption via ``caption_images()``.

view_image returns ``[ContentItem(image=...), ContentItem(text=caption)]`` where:
  * the image item carries NO ``caption`` (``caption=None``) — this is intentional so the
    guard fires a real vision caption rather than reusing a pre-filled descriptive line;
  * the separate text item carries the descriptive line ("Viewing image: <path> (WxH) ...")
    for text-only agents. It does NOT count as an image caption, so it cannot suppress
    real captioning.

This is the POST-REVERT behavior. An earlier fix (5089a51) pre-filled the image item's
``caption`` with the descriptive line to make the guard skip a second vision call; that was
reverted in 9440a15 because it suppressed genuine captioning. These tests pin the current
intended contract so a regression back to pre-filling (or to dropping the text item) fails.

File placement: existing view_image coverage lives in ``tests/test_media_storage.py``
(TestViewImageCropRegion), which sits at the tests/ root rather than tests/tools/. This new
file groups the captioning behavior with the other tool-level tests under tests/tools/,
mirroring tests/tools/test_image_gen.py. It reuses the same fixture pattern (patched
_resolve_path + real PIL image) so it stays hermetic.

Only the HTTP transport (requests.get) and, for the base64-fallback branch, the
media-storage write are stubbed at the boundary. Image decode, cropping and base64
encoding run for real; results are asserted from the returned ContentItems and the
files they point at. No network calls.
"""

import base64
import io
import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from PIL import Image

from agent_cascade.llm.schema import FUNCTION, ContentItem, Message

# Sentinel passed to TestViewImageUrl._fake_response to install a `content` property that
# records whether it was accessed (see _fake_response docstring). Distinct from any real
# bytes value so the recording branch is unambiguous.
_RECORDING_CONTENT = object()

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def test_image_200x150(tmp_path):
    """Create a 200x150 test image and return its path as a string."""
    img = Image.new('RGB', (200, 150), color='green')
    for x in range(100, 200):
        for y in range(75, 150):
            img.putpixel((x, y), (255, 0, 0))
    p = tmp_path / 'view_test_200x150.png'
    img.save(str(p), format='PNG')
    return str(p)


@pytest.fixture
def view_image_tool(test_image_200x150):
    """ViewImage tool with _resolve_path patched to allow temp paths."""
    from agent_cascade.tools.custom.file_ops import ViewImage
    tool = ViewImage()

    def _mock_resolve(path, mode='ro'):
        p = Path(path)
        if p.exists():
            return p
        raise ValueError(f"Image not found: {path}")

    tool._resolve_path = _mock_resolve
    return tool


def _guard_flags(items):
    """Wrap a tool result list in a FUNCTION message and ask the router's return-path guard
    whether any image still needs captioning (the exact check that gates the 2nd vision call)."""
    from agent_cascade.api_router_pkg.router import APIRouter
    fn_msg = Message(role=FUNCTION, name='view_image', content=list(items))
    return APIRouter._has_uncaptioned_images([fn_msg])


# ---------------------------------------------------------------------------
# Existing-file branch (plain on-disk file, no crop/capture/SVG → served in place)
# ---------------------------------------------------------------------------


class TestViewImageExistingFileUncaptioned:

    def test_existing_file_served_in_place_no_copy(self, view_image_tool, test_image_200x150):
        """Viewing a PLAIN EXISTING image file (no crop/capture/SVG) is served IN PLACE: the
        tool reuses the already-resolved original path (forward-slash normalized), does NOT
        call save_image_to_media, and appends "(existing file, no copy saved)" to the text.

        The image item is still left UNCAPTIONED (caption=None) by design so the return-path
        guard triggers a genuine vision caption. The descriptive line lives in the separate
        text item for text-only agents.

        save_image_to_media is NOT patched here: it must not be reached for an existing plain
        file, and any accidental call would write to real media storage (a test smell)."""
        result = view_image_tool.call(json.dumps({'path': test_image_200x150}))

        assert isinstance(result, list)
        assert len(result) == 2
        # Image item points at the ORIGINAL resolved path (forward-slash normalized),
        # NOT a newly-minted media path.
        assert result[0].image == test_image_200x150.replace('\\', '/')
        # Image item is deliberately NOT pre-filled with a caption (post-revert behavior).
        assert result[0].caption is None
        # The separate descriptive text item carries the "Viewing image ... (WxH)" line
        # plus the in-place marker.
        assert isinstance(result[1], ContentItem)
        assert result[1].text is not None
        assert 'Viewing image' in result[1].text
        assert '200x150' in result[1].text
        assert '(existing file, no copy saved)' in result[1].text

    def test_guard_fires_for_genuine_caption(self, view_image_tool, test_image_200x150):
        """The return-path guard MUST report the image as uncaptioned so the router generates
        a genuine vision/LLM caption. A pre-filled caption (the reverted behavior) would make
        this False and suppress real captioning — that is the regression we must not reintroduce."""
        result = view_image_tool.call(json.dumps({'path': test_image_200x150}))

        assert _guard_flags(result) is True

    def test_uncaptioned_state_survives_dump_round_trip(self, view_image_tool, test_image_200x150):
        """The uncaptioned image item must survive model_dump (exclude_none) and a JSON
        round-trip so the guard STILL fires after a session restore — i.e. caption=None is not
        accidentally dropped into a pre-filled state by serialization."""
        result = view_image_tool.call(json.dumps({'path': test_image_200x150}))

        fn_msg = Message(role=FUNCTION, name='view_image', content=list(result))
        dumped = json.loads(fn_msg.model_dump_json())
        # The image item must NOT carry a caption key after serialization (exclude_none
        # drops the None), so it is unambiguously uncaptioned on restore.
        assert not dumped['content'][0].get('caption'), (
            'image item unexpectedly carried a caption through serialization; '
            'this would suppress genuine vision captioning on session restore')
        # Re-parse the persisted form (dict items) and confirm the guard still fires.
        restored = Message(**dumped)
        assert _guard_flags(restored.content) is True


# ---------------------------------------------------------------------------
# Base64 fallback branch (save_image_to_media raises MediaStorageError)
# ---------------------------------------------------------------------------


class TestViewImageBase64FallbackUncaptioned:

    def test_base64_fallback_leaves_image_uncaptioned(self, view_image_tool, test_image_200x150):
        """When media storage fails on a TRANSIENT insert, the base64 fallback path ALSO leaves
        the image item uncaptioned (caption=None) — so the guard fires a genuine vision caption
        on that branch too. The descriptive line stays in the separate text item.

        NOTE: the base64 fallback is only reachable for transient inserts (capture/SVG/crop),
        because plain existing files are now served in place and never attempt a media save.
        We therefore drive it with a CROP (crop_tmp set → needs_save=True) so the save is
        actually attempted and its failure falls through to base64."""
        # Import MediaStorageError from file_ops (NOT media_utils) so the raised
        # exception's class is exactly the object bound in file_ops' `except` clause.
        # A module reload elsewhere in the suite would recreate the media_utils class,
        # and importing it here would break isinstance() matching in file_ops.py:724.
        from agent_cascade.tools.custom.file_ops import MediaStorageError

        # Only the media-storage write is stubbed (file-IO boundary); the real
        # base64 encoder runs on the cropped temp file.
        with patch('agent_cascade.tools.custom.file_ops.save_image_to_media',
                    side_effect=MediaStorageError('disk full')):
            result = view_image_tool.call(json.dumps({
                'path': test_image_200x150,
                'crop_region': '0,0,100,75',
            }))

        assert isinstance(result, list)
        assert len(result) == 2
        # The fallback actually ran: a real, decodable data URL for the crop,
        # not a placeholder payload.
        assert result[0].image.startswith('data:image/')
        payload = result[0].image.split(',', 1)[1]
        with Image.open(io.BytesIO(base64.b64decode(payload))) as decoded:
            assert decoded.size == (100, 75)
        # Image item left uncaptioned on the fallback branch as well (post-revert behavior).
        assert result[0].caption is None
        # Descriptive line carried by the separate text item.
        assert isinstance(result[1], ContentItem)
        assert 'Viewing image' in result[1].text
        assert 'Media storage failed; served inline (base64)' in result[1].text

    def test_base64_fallback_guard_fires_for_genuine_caption(self, view_image_tool, test_image_200x150):
        """The base64 fallback result must ALSO be reported as uncaptioned by the guard so a
        genuine vision caption is generated (not suppressed by a pre-filled caption).

        Driven with a CROP because the base64 fallback is only reachable for transient
        inserts — plain existing files are served in place and never attempt a media save."""
        # Import MediaStorageError from file_ops (NOT media_utils) so the raised
        # exception's class is exactly the object bound in file_ops' `except` clause.
        # A module reload elsewhere in the suite would recreate the media_utils class,
        # and importing it here would break isinstance() matching in file_ops.py:724.
        from agent_cascade.tools.custom.file_ops import MediaStorageError

        with patch('agent_cascade.tools.custom.file_ops.save_image_to_media',
                    side_effect=MediaStorageError('disk full')):
            result = view_image_tool.call(json.dumps({
                'path': test_image_200x150,
                'crop_region': '0,0,100,75',
            }))

        assert result[0].image.startswith('data:image/')
        assert _guard_flags(result) is True


# ---------------------------------------------------------------------------
# Crop region branch (caption includes crop info; still captioned)
# ---------------------------------------------------------------------------


class TestViewImageCropRegionUncaptioned:

    def test_crop_region_result_still_uncaptioned(self, view_image_tool, test_image_200x150):
        """A cropped view carries the crop region in its descriptive text item AND is left
        uncaptioned (caption=None) so the guard still fires a genuine vision caption."""
        result = view_image_tool.call(json.dumps({
            'path': test_image_200x150,
            'crop_region': '10,20,100,80',
        }))

        assert isinstance(result, list) and len(result) == 2
        # Image item left uncaptioned (post-revert behavior).
        assert result[0].caption is None
        # The real media save persisted the crop itself: a 100x80 PNG under
        # the public images dir.
        from agent_cascade.utils.media_utils import get_images_dir
        media_path = result[0].image
        try:
            assert media_path.startswith(get_images_dir().replace('\\', '/'))
            assert Path(media_path).is_file()
            with Image.open(media_path) as saved:
                assert saved.size == (100, 80)
        finally:
            Path(media_path).unlink(missing_ok=True)
        # Descriptive text item carries the size AND the crop region.
        desc = result[1].text
        assert '200x150' in desc
        assert 'cropped region x=10,y=20,w=100,h=80' in desc
        # Guard still fires for genuine captioning.
        assert _guard_flags(result) is True


# ---------------------------------------------------------------------------
# URL branch (http(s) image URL → downloaded to a tempdir file, then the single
# existing save_image_to_media call persists it to the media folder ONCE).
# No real network: requests.get is mocked. The REAL save_image_to_media runs so we
# can assert the persistent media file survives cleanup (regression guard for the
# v1 bug where the finally-block unlinked the temp_png that pointed at media).
# ---------------------------------------------------------------------------


class TestViewImageUrl:
    """Tests for view_image's http(s) URL download branch.

    The URL branch writes the downloaded bytes to a TEMPDIR file and falls through,
    so the existing pipeline (dimensions + crop + single save_image_to_media call)
    handles it exactly like a screen capture. We exercise the REAL save_image_to_media
    (no mock) for the success cases so we can assert the persistent media file still
    exists on disk after cleanup — the regression guard for the v1 deletion bug.
    """

    def _png_bytes(self, w=200, h=150):
        buf = io.BytesIO()
        Image.new('RGB', (w, h), color='blue').save(buf, format='PNG')
        return buf.getvalue()

    @staticmethod
    def _fake_response(content=b'', content_length=None, status_code=200):
        """Build a fake requests.Response.

        ``content`` is normally a plain bytes value. Pass the module-level sentinel
        ``_RECORDING_CONTENT`` to get a response whose ``content`` is a *property* that
        records whether it was accessed (sets ``resp._body_read_flag[0] = True``) instead
        of returning bytes — used by the oversized test to prove the body was never read
        when the guard fires. A plain MagicMock attribute cannot be a property, so the
        recording case returns a dedicated wrapper instance (no shared-class mutation).
        """
        headers = {} if content_length is None else {'Content-Length': str(content_length)}

        if content is _RECORDING_CONTENT:
            # A plain (non-MagicMock) object so that `content` is a REAL class-level
            # property: accessing resp.content invokes the getter and records the read.
            # (Setting an attribute on a MagicMock would NOT install a property — it just
            # stores/returns the value, which would make the "body not read" assertion
            # vacuous. This is exactly the flaw the original test had.)
            flag = [False]
            _sc, _hdrs = status_code, headers  # capture before class-body shadowing

            class _RecordingResponse:
                status_code = _sc
                headers = _hdrs

                @property
                def content(self):
                    flag[0] = True
                    return b''  # opaque; never a valid image

                @property
                def body_read(self):
                    return flag[0]

                def raise_for_status(self):
                    return None

                def close(self):
                    return None

            return _RecordingResponse()

        resp = MagicMock()
        resp.status_code = status_code
        resp.headers = headers
        resp.content = content
        resp.raise_for_status.return_value = None
        resp.close.return_value = None
        return resp

    def test_url_downloaded_to_media_and_captioned(self, view_image_tool):
        """URL → media download: mocked fetch returns known PNG bytes; the result is an image
        ContentItem under the real media images dir, and the caption includes dimensions."""
        from agent_cascade.utils.media_utils import get_images_dir

        with patch('agent_cascade.tools.custom.file_ops.requests.get',
                   return_value=self._fake_response(self._png_bytes(200, 150))) as mock_get:
            result = view_image_tool.call(json.dumps({'path': 'http://example.com/img.png'}))

        assert mock_get.called
        assert isinstance(result, list) and len(result) == 2
        media_path = result[0].image
        # Media path lives under the public media/images/ dir and is a real file.
        images_dir_str = get_images_dir().replace('\\', '/')
        assert media_path.startswith(images_dir_str), f"{media_path} not under {images_dir_str}"
        try:
            assert Path(media_path).is_file()
        finally:
            Path(media_path).unlink(missing_ok=True)
        # Caption (text item) carries dimensions.
        assert isinstance(result[1], ContentItem)
        assert 'Viewing image' in result[1].text
        assert '200x150' in result[1].text

    def test_url_media_file_persists_after_cleanup(self, view_image_tool):
        """CRITICAL regression guard: after the URL call returns, the returned media path MUST
        still exist on disk. The v1 bug pointed temp_png at the media file and let the
        finally-block unlink it; with the v2 approach temp_png is a tempdir file so cleanup
        must NOT touch the persistent media output."""
        with patch('agent_cascade.tools.custom.file_ops.requests.get',
                   return_value=self._fake_response(self._png_bytes(120, 80))):
            result = view_image_tool.call(json.dumps({'path': 'http://example.com/persist.png'}))

        media_path = result[0].image
        try:
            assert Path(media_path).exists(), (f"media file was deleted by cleanup (v1 regression): {media_path}")
        finally:
            Path(media_path).unlink(missing_ok=True)  # clean up our test artifact

    def test_url_non_image_returns_clean_error(self, view_image_tool):
        """Non-image URL (HTML bytes) → clean error string, no exception."""
        with patch('agent_cascade.tools.custom.file_ops.requests.get',
                   return_value=self._fake_response(b'<html>oops</html>', content_length=17)):
            result = view_image_tool.call(json.dumps({'path': 'http://example.com/page.html'}))

        assert isinstance(result, str)
        assert result.startswith('ERROR:')
        assert 'did not return a valid viewable image' in result

    def test_url_download_failure_returns_clean_error(self, view_image_tool):
        """requests.RequestException → clean error string (do NOT raise)."""
        import requests as _requests
        with patch('agent_cascade.tools.custom.file_ops.requests.get',
                   side_effect=_requests.RequestException('connection refused')):
            result = view_image_tool.call(json.dumps({'path': 'http://example.com/down.png'}))

        assert isinstance(result, str)
        assert result.startswith('ERROR:')
        assert 'Failed to download image from' in result

    def test_url_oversized_rejected_without_body(self, view_image_tool):
        """Content-Length over the 50 MB cap → rejected WITHOUT downloading the body.

        The declared size (Content-Length) is what triggers rejection; the actual
        `content` payload is intentionally a small opaque blob that is NOT a valid image,
        so if the guard were bypassed the code would fall through to PIL validation and
        return a DIFFERENT error — which is exactly how this test detects a regression."""
        declared = 51 * 1024 * 1024  # 51 MB > 50 MB cap
        # Use the recording sentinel: resp.content becomes a property that flips
        # resp._body_read_flag[0] to True if (and only if) the body is accessed.
        resp = self._fake_response(content=_RECORDING_CONTENT, content_length=declared)
        with patch('agent_cascade.tools.custom.file_ops.requests.get', return_value=resp) as mock_get:
            result = view_image_tool.call(json.dumps({'path': 'http://example.com/huge.png'}))

        assert isinstance(result, str)
        assert result.startswith('ERROR:')
        assert 'too large' in result.lower()
        # Body was never read — only the Content-Length header was inspected before
        # rejecting. If the guard regressed and the code fell through to `response.content`,
        # this property would have been accessed and the flag would be True → test fails.
        assert resp.body_read is False, ('Content-Length guard should reject BEFORE reading the body; '
                                                  'resp.content was accessed')
        mock_get.assert_called_once()

    def test_url_no_content_length_small_image_downloads(self, view_image_tool):
        """A response with NO Content-Length header but a small valid image body downloads
        successfully and is saved to media. The pre-download guard is skipped (no header), so
        this exercises the post-download backstop path: the actual byte count is checked and,
        being under the cap, processing proceeds normally."""
        from agent_cascade.utils.media_utils import get_images_dir

        # content_length=None → headers={} → no Content-Length key.
        with patch('agent_cascade.tools.custom.file_ops.requests.get',
                   return_value=self._fake_response(self._png_bytes(200, 150), content_length=None)) as mock_get:
            result = view_image_tool.call(json.dumps({'path': 'http://example.com/noclen.png'}))

        assert mock_get.called
        assert isinstance(result, list) and len(result) == 2
        media_path = result[0].image
        images_dir_str = get_images_dir().replace('\\', '/')
        assert media_path.startswith(images_dir_str), f"{media_path} not under {images_dir_str}"
        assert isinstance(result[1], ContentItem)
        assert '200x150' in result[1].text
        try:
            assert Path(media_path).exists()
        finally:
            Path(media_path).unlink(missing_ok=True)

    def test_url_crop_region_saved_to_media(self, view_image_tool):
        """crop_region on a downloaded URL image works and the result is saved to media."""
        from agent_cascade.utils.media_utils import get_images_dir

        with patch('agent_cascade.tools.custom.file_ops.requests.get',
                   return_value=self._fake_response(self._png_bytes(200, 150))):
            result = view_image_tool.call(
                json.dumps({
                    'path': 'http://example.com/crop.png',
                    'crop_region': '10,20,100,80',
                }))

        assert isinstance(result, list) and len(result) == 2
        media_path = result[0].image
        images_dir_str = get_images_dir().replace('\\', '/')
        assert media_path.startswith(images_dir_str), f"{media_path} not under {images_dir_str}"
        desc = result[1].text
        assert '200x150' in desc
        assert 'cropped region x=10,y=20,w=100,h=80' in desc
        try:
            assert Path(media_path).exists()
        finally:
            Path(media_path).unlink(missing_ok=True)
