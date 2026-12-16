# pyright: reportPrivateUsage=false
import logging
import os
import unittest
from logging import getLogger

import pytest
from django.conf import settings
from django.test import TransactionTestCase
from endoreg_db.utils.ffmpeg_wrapper import is_ffmpeg_available

from endoreg_db.models import VideoFile

from .mock_video_anonym_annotation import mock_video_manual_validation
from .test_temporal_prediction_materialization import (
    _test_temporal_prediction_materialization,
)
from .test_video_anonymization import _test_video_anonymization
from tests.conftest import (
    temporarily_disable_global_video_mocks,
)

RUN_VIDEO_TESTS = settings.RUN_VIDEO_TESTS
assert isinstance(RUN_VIDEO_TESTS, bool), "RUN_VIDEO_TESTS must be a boolean value"

# Environment-based test control
SKIP_EXPENSIVE_TESTS = os.environ.get("SKIP_EXPENSIVE_TESTS", "true").lower() == "true"


logger = getLogger("video_file")
logger.setLevel(logging.WARNING)

from ...helpers.default_objects import get_default_video_file
from ...helpers.model_weights import local_inference_model
from ...helpers.optimized_video_fixtures import MockVideoFile

FFMPEG_AVAILABLE = is_ffmpeg_available()


@pytest.mark.usefixtures("base_db_data")
class VideoFileModelExtractedTest(TransactionTestCase):
    video_file: VideoFile | MockVideoFile

    @pytest.mark.expensive
    @pytest.mark.video
    @pytest.mark.ffmpeg
    @pytest.mark.ai
    @unittest.skipUnless(
        FFMPEG_AVAILABLE, "FFmpeg command not found, skipping frame extraction test."
    )
    def test_pipeline_with_mocked_operations(self):
        """
        Test the pipeline with optimized approach - uses mocked operations for fast testing.

        This test validates the prediction and anonymization workflow:
        - Temporal prediction segment materialization - MOCKED for speed
        - Simulated manual validation - MOCKED
        - Video anonymization - MOCKED
        """
        if not RUN_VIDEO_TESTS:
            self.skipTest("Video tests disabled (RUN_VIDEO_TESTS=False)")

        # Always use mock video file for this test, regardless of SKIP_EXPENSIVE_TESTS
        # since this test is specifically for mocked operations
        self.video_file = MockVideoFile()

        # Test with mocked operations
        _test_temporal_prediction_materialization(self)
        mock_video_manual_validation(self)
        _test_video_anonymization(self)

    @pytest.mark.slow
    @pytest.mark.pipeline
    @pytest.mark.integration
    @unittest.skipUnless(FFMPEG_AVAILABLE, "FFmpeg command not found")
    @unittest.skipIf(SKIP_EXPENSIVE_TESTS, "Skipping real pipeline test")
    def test_pipeline_real_operations(self):
        """
        Test the complete pipeline with real video processing.

        This is the full integration test that performs actual:
        - Video frame extraction (FFmpeg)
        - AI model inference
        - Video anonymization processing

        Only runs when specifically requested due to computational cost.
        """
        if not RUN_VIDEO_TESTS:
            self.skipTest("Video tests disabled (RUN_VIDEO_TESTS=False)")

        self.enterContext(temporarily_disable_global_video_mocks())

        self.ai_model_meta = self.enterContext(local_inference_model())
        self.video_file = get_default_video_file()
        self.addCleanup(self.video_file.delete_with_file)

        _test_temporal_prediction_materialization(self)
        mock_video_manual_validation(self)
        _test_video_anonymization(self)
