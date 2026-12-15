def video_transcode_upstream_receipt(wildcards):
    return video_upstream_receipt_inputs(
        RECEIPT_DIRECTORY, WORKFLOW_CONFIG.video_transcodes[wildcards.job]
    )


def video_hls_upstream_receipt(wildcards):
    return video_upstream_receipt_inputs(
        RECEIPT_DIRECTORY, WORKFLOW_CONFIG.video_hls_materializations[wildcards.job]
    )
