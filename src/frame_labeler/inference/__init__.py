"""Vision inference prompts, strict parsers, guardrails, and OpenAI client."""

from frame_labeler.inference.guardrails import (
    EvaluatedDetection,
    GuardrailConfig,
    TileRegion,
    ViewJudgment,
    build_tile_regions,
    evaluate_detection_batch,
)
from frame_labeler.inference.openai_client import (
    OpenAIVisionClient,
    VisionCallResult,
    build_vision_payload,
    prepare_tile_image_url,
    validate_chat_completion_response,
)
from frame_labeler.inference.parsers import (
    JsonBboxParser,
    JsonClassificationParser,
    ParsedBatchResult,
    ParserError,
    RawDetection,
    ResponseParser,
    get_parser,
)
from frame_labeler.inference.prompts import (
    build_batch_prompt,
    build_chat_messages,
    build_classification_prompt,
    build_detection_prompt,
)

__all__ = [
    "EvaluatedDetection",
    "GuardrailConfig",
    "JsonBboxParser",
    "JsonClassificationParser",
    "OpenAIVisionClient",
    "ParsedBatchResult",
    "ParserError",
    "RawDetection",
    "ResponseParser",
    "TileRegion",
    "ViewJudgment",
    "VisionCallResult",
    "build_batch_prompt",
    "build_chat_messages",
    "build_classification_prompt",
    "build_detection_prompt",
    "build_tile_regions",
    "build_vision_payload",
    "evaluate_detection_batch",
    "get_parser",
    "prepare_tile_image_url",
    "validate_chat_completion_response",
]
