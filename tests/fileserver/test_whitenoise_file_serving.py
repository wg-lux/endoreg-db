from __future__ import annotations

import pytest
from django.test import TestCase

from ..helpers.data_loader import load_center_data, load_gender_data
from ..helpers.default_objects import (
    get_default_egd_pdf,
    get_default_video_file,
)


class WhiteNoiseFileServingTest(TestCase):
    @pytest.mark.ffmpeg
    def test_video_file_accessible_via_url(self) -> None:
        video_file = get_default_video_file()
        self.addCleanup(video_file.delete_with_file)
        with video_file.ensure_local_raw_file() as local_path:
            self.assertTrue(
                local_path.exists(),
                f"Video file {video_file.raw_file.name} does not exist.",
            )

        video_url = video_file.active_file_url
        assert isinstance(video_url, str)
        self.assertTrue(video_url.startswith("/endoreg-api/media/videos/"))
        self.assertFalse(video_url.startswith("/protected_media/"))
        self.assertFalse(video_url.startswith("/media/"))

    def test_pdf_file_accessible_via_url(self) -> None:
        load_center_data()
        load_gender_data()
        pdf_url = get_default_egd_pdf().file_url
        assert isinstance(pdf_url, str)
        self.assertTrue(pdf_url.startswith("/endoreg-api/media/pdfs/"))
        self.assertFalse(pdf_url.startswith("/protected_media/"))
        self.assertFalse(pdf_url.startswith("/media/"))
