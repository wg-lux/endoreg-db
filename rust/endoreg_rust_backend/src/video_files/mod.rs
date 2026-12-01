//! Frame records, frame ancestry and timeline index; mirrors endoreg_db/services/video_files.

pub(crate) mod activation_alignment;
pub(crate) mod encoder_policy;
pub(crate) mod ffmpeg_commands;
pub(crate) mod frame_ancestry;
pub(crate) mod frames;
pub(crate) mod roi_filters;
pub(crate) mod segment_coordinates;
pub(crate) mod temporal_options;
pub(crate) mod temporal_score_timeline;
pub(crate) mod timeline_arithmetic;
pub(crate) mod timeline_index;
pub(crate) mod transcode_policy;
