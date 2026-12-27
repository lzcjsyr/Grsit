"""Configuration loading, validation, and runtime parameter objects.

User-facing settings live in config.yaml; config.example.yaml holds the built-in
defaults. Read values through `from core.config import config`.
"""

import os
from pathlib import Path
from typing import Dict, Optional, Mapping
from dotenv import load_dotenv
import yaml

# 加载环境变量
load_dotenv()


# =============================================================================
# 静态声明配置常量占位符，以消除 IDE 未定义变量报警。
# 运行时会被 globals().update(...) 动态加载的 YAML 默认值覆盖。
# =============================================================================
OPENING_QUOTE: bool = True

STEP1_AGENT_SKILL: str = ""

STEP1_5_SPLIT_MODE: str = "punctuation"

LLM_SERVER_STEP2: str = ""
LLM_MODEL_STEP2: str = ""
LLM_TEMPERATURE_DESCRIPTION: float = 0.5

VOICE: str = ""
RESOURCE_ID: str = ""
TTS_MODEL: str = ""
TTS_EMOTION: str = ""
TTS_EMOTION_SCALE: int = 0
TTS_SPEECH_RATE: int = 0
TTS_LOUDNESS_RATE: int = 0
TRIM_SILENCE: bool = True
MUTE_CUT_THRESHOLD: int = 0
MUTE_CUT_MIN_SILENCE_MS: int = 0
MUTE_CUT_REMAIN_MS: int = 0
MAX_CONCURRENT_VOICE_SYNTHESIS: int = 1

OPENING_MOTION_IP_NAME: str = ""
OPENING_MOTION_DURATION_SECONDS: float = 0.0
OPENING_MOTION_FPS: int = 0
OPENING_MOTION_FIRST_LINE_SECONDS: float = 0.0
OPENING_MOTION_LAST_LINE_SECONDS: float = 0.0
OPENING_MOTION_MAX_LINES: int = 0
OPENING_MOTION_MAX_CHARS_PER_LINE: int = 0

VISUAL_MODE: str = ""
MOTION_STYLE_PRESET: str = ""
MOTION_MAX_TURNS: int = 60
MOTION_RENDER_FPS: int = 0
MOTION_CONCURRENCY: int = 1
IMAGE_SERVER: str = ""
IMAGE_SIZE: str = ""
IMAGE_MODEL: str = ""
IMAGE_STYLE_PRESET: str = ""
IMAGE_PROMPT_TEMPLATE: str = "keywords"
MAX_CONCURRENT_IMAGE_GENERATION: int = 1
SEEDREAM_MAX_CONCURRENT_IMAGE_GENERATION: int = 5
LLM_SERVER_STEP4: str = ""
LLM_MODEL_STEP4: str = ""

VIDEO_SIZE: str = ""
COMPOSER_BACKEND: str = "ffmpeg"
VIDEO_OUTPUT_FPS: int = 0
VIDEO_BITRATE_MODE: str = ""
VIDEO_QUALITY_LEVEL: int = 0
THREE_BY_FOUR_QUALITY_LEVEL: int = 86
THREE_BY_FOUR_ENABLED: bool = True
THREE_BY_FOUR_THEME: str = "ink"
THREE_BY_FOUR_TOP_SHARE: float = 0.5
THREE_BY_FOUR_TOP_CONTENT: str = "title_subtitle"
THREE_BY_FOUR_TITLE_TEXT: str = ""
THREE_BY_FOUR_SUBTITLE_TEXT: str = ""
THREE_BY_FOUR_BOTTOM_CONTENT: str = "quote"
THREE_BY_FOUR_BOTTOM_TEXT: str = ""
THREE_BY_FOUR_ACCENT_COLOR: str = "#C45A47"
ENABLE_SUBTITLES: bool = True
DEFAULT_BGM_FILENAME: str = ""
BGM_DEFAULT_VOLUME: float = 0.0
NARRATION_DEFAULT_VOLUME: float = 0.0
NARRATION_SPEED_FACTOR: float = 1.0
IMAGE_ZOOM_IN_RATIO: float = 1.0
BGM_NORMALIZE_LOUDNESS: bool = False
BGM_TARGET_LOUDNESS: float = 0.0
BGM_LOUDNESS_RANGE: float = 0.0
AUDIO_DUCKING_ENABLED: bool = False
AUDIO_DUCKING_STRENGTH: float = 0.0
AUDIO_DUCKING_SMOOTH_SECONDS: float = 0.0
OPENING_FADEIN_SECONDS: float = 0.0
ENDING_FADE_SECONDS: float = 0.0
ENABLE_TRANSITIONS: bool = False
TRANSITION_DURATION: float = 0.0
TRANSITION_STYLE: str = ""
VIDEO_MATERIAL_REMOVE_AUDIO: bool = False
VIDEO_MATERIAL_LONGER_THAN_AUDIO_MODE: str = ""

SUBTITLE_FONT_SIZE: int = 0
SUBTITLE_STYLE: str = "classic"
SUBTITLE_FONT_FAMILY: str = ""
SUBTITLE_FONT_TTC_INDEX: int = 0
SUBTITLE_COLOR: str = ""
SUBTITLE_STROKE_COLOR: str = ""
SUBTITLE_STROKE_WIDTH: int = 0
SUBTITLE_POSITION: tuple = ("center", "bottom")
SUBTITLE_MARGIN_BOTTOM: int = 0
SUBTITLE_MAX_CHARS_PER_LINE: int = 0
SUBTITLE_MAX_LINES: int = 0
SUBTITLE_LINE_SPACING: int = 0
SUBTITLE_LETTER_SPACING: int = 0
SUBTITLE_BACKGROUND_COLOR: tuple = (0, 0, 0)
SUBTITLE_BACKGROUND_OPACITY: float = 0.0
SUBTITLE_BACKGROUND_H_PADDING: int = 0
SUBTITLE_BACKGROUND_V_PADDING: int = 0
SUBTITLE_SHADOW_ENABLED: bool = False
SUBTITLE_SHADOW_COLOR: str = ""
SUBTITLE_SHADOW_OFFSET: tuple = (0, 0)

COVER_IMAGE_SIZE_PRESETS: dict = {}
COVER_IMAGE_SIZE_KEYS: list = []
COVER_IMAGE_MODEL: str = ""
COVER_IMAGE_SERVER: str = ""
COVER_IMAGE_STYLE: str = ""
COVER_IMAGE_COUNT: int = 1


_YAML_SCHEMA: Dict[str, Dict[str, str]] = {
    "global": {"opening_quote": "OPENING_QUOTE"},
    "step1": {
        "agent_skill": "STEP1_AGENT_SKILL",
    },
    "step1_5": {
        "split_mode": "STEP1_5_SPLIT_MODE",
    },
    "step2": {
        "llm_server": "LLM_SERVER_STEP2",
        "llm_model": "LLM_MODEL_STEP2",
        "llm_temperature_description": "LLM_TEMPERATURE_DESCRIPTION",
    },
    "step3": {
        "voice": "VOICE",
        "resource_id": "RESOURCE_ID",
        "tts_model": "TTS_MODEL",
        "emotion": "TTS_EMOTION",
        "emotion_scale": "TTS_EMOTION_SCALE",
        "speech_rate": "TTS_SPEECH_RATE",
        "loudness_rate": "TTS_LOUDNESS_RATE",
        "trim_silence": "TRIM_SILENCE",
        "mute_cut_threshold": "MUTE_CUT_THRESHOLD",
        "mute_cut_min_silence_ms": "MUTE_CUT_MIN_SILENCE_MS",
        "mute_cut_remain_ms": "MUTE_CUT_REMAIN_MS",
        "max_concurrent_voice_synthesis": "MAX_CONCURRENT_VOICE_SYNTHESIS",
    },
    "motion_opening": {
        "ip_name": "OPENING_MOTION_IP_NAME",
        "duration_seconds": "OPENING_MOTION_DURATION_SECONDS",
        "fps": "OPENING_MOTION_FPS",
        "first_line_seconds": "OPENING_MOTION_FIRST_LINE_SECONDS",
        "last_line_seconds": "OPENING_MOTION_LAST_LINE_SECONDS",
        "max_lines": "OPENING_MOTION_MAX_LINES",
        "max_chars_per_line": "OPENING_MOTION_MAX_CHARS_PER_LINE",
    },
    "step4": {
        "visual_mode": "VISUAL_MODE",
        "motion_style_preset": "MOTION_STYLE_PRESET",
        "motion_max_turns": "MOTION_MAX_TURNS",
        "motion_render_fps": "MOTION_RENDER_FPS",
        "motion_concurrency": "MOTION_CONCURRENCY",
        "image_server": "IMAGE_SERVER",
        "image_size": "IMAGE_SIZE",
        "image_model": "IMAGE_MODEL",
        "image_style_preset": "IMAGE_STYLE_PRESET",
        "image_prompt_template": "IMAGE_PROMPT_TEMPLATE",
        "max_concurrent_image_generation": "MAX_CONCURRENT_IMAGE_GENERATION",
        "seedream_max_concurrent_image_generation": "SEEDREAM_MAX_CONCURRENT_IMAGE_GENERATION",
        "llm_server": "LLM_SERVER_STEP4",
        "llm_base_url": "LLM_BASE_URL_STEP4_OVERRIDE",
        "llm_model": "LLM_MODEL_STEP4",
    },
    "step5": {
        "composer_backend": "COMPOSER_BACKEND",
        "video_size": "VIDEO_SIZE",
        "video_output_fps": "VIDEO_OUTPUT_FPS",
        "video_bitrate_mode": "VIDEO_BITRATE_MODE",
        "video_quality_level": "VIDEO_QUALITY_LEVEL",
        "three_by_four_quality_level": "THREE_BY_FOUR_QUALITY_LEVEL",
        "enable_subtitles": "ENABLE_SUBTITLES",
        "bgm_filename": "DEFAULT_BGM_FILENAME",
        "bgm_default_volume": "BGM_DEFAULT_VOLUME",
        "narration_default_volume": "NARRATION_DEFAULT_VOLUME",
        "narration_speed_factor": "NARRATION_SPEED_FACTOR",
        "image_zoom_in_ratio": "IMAGE_ZOOM_IN_RATIO",
        "bgm_normalize_loudness": "BGM_NORMALIZE_LOUDNESS",
        "bgm_target_loudness": "BGM_TARGET_LOUDNESS",
        "bgm_loudness_range": "BGM_LOUDNESS_RANGE",
        "audio_ducking_enabled": "AUDIO_DUCKING_ENABLED",
        "audio_ducking_strength": "AUDIO_DUCKING_STRENGTH",
        "audio_ducking_smooth_seconds": "AUDIO_DUCKING_SMOOTH_SECONDS",
        "opening_fadein_seconds": "OPENING_FADEIN_SECONDS",
        "ending_fade_seconds": "ENDING_FADE_SECONDS",
        "enable_transitions": "ENABLE_TRANSITIONS",
        "transition_duration": "TRANSITION_DURATION",
        "transition_style": "TRANSITION_STYLE",
        "video_material_remove_audio": "VIDEO_MATERIAL_REMOVE_AUDIO",
        "video_material_longer_than_audio_mode": "VIDEO_MATERIAL_LONGER_THAN_AUDIO_MODE",
    },
    "three_by_four": {
        "enabled": "THREE_BY_FOUR_ENABLED",
        "theme": "THREE_BY_FOUR_THEME",
        "top_share": "THREE_BY_FOUR_TOP_SHARE",
        "top_content": "THREE_BY_FOUR_TOP_CONTENT",
        "title_text": "THREE_BY_FOUR_TITLE_TEXT",
        "subtitle_text": "THREE_BY_FOUR_SUBTITLE_TEXT",
        "bottom_content": "THREE_BY_FOUR_BOTTOM_CONTENT",
        "bottom_text": "THREE_BY_FOUR_BOTTOM_TEXT",
        "accent_color": "THREE_BY_FOUR_ACCENT_COLOR",
    },
    "subtitles": {
        "style": "SUBTITLE_STYLE",
        "font_size": "SUBTITLE_FONT_SIZE",
        "font_family": "SUBTITLE_FONT_FAMILY",
        "font_ttc_index": "SUBTITLE_FONT_TTC_INDEX",
        "color": "SUBTITLE_COLOR",
        "stroke_color": "SUBTITLE_STROKE_COLOR",
        "stroke_width": "SUBTITLE_STROKE_WIDTH",
        "position": "SUBTITLE_POSITION",
        "margin_bottom": "SUBTITLE_MARGIN_BOTTOM",
        "max_chars_per_line": "SUBTITLE_MAX_CHARS_PER_LINE",
        "max_lines": "SUBTITLE_MAX_LINES",
        "line_spacing": "SUBTITLE_LINE_SPACING",
        "letter_spacing": "SUBTITLE_LETTER_SPACING",
        "background_color": "SUBTITLE_BACKGROUND_COLOR",
        "background_opacity": "SUBTITLE_BACKGROUND_OPACITY",
        "background_h_padding": "SUBTITLE_BACKGROUND_H_PADDING",
        "background_v_padding": "SUBTITLE_BACKGROUND_V_PADDING",
        "shadow_enabled": "SUBTITLE_SHADOW_ENABLED",
        "shadow_color": "SUBTITLE_SHADOW_COLOR",
        "shadow_offset": "SUBTITLE_SHADOW_OFFSET",
    },
    "step6": {
        "cover_image_size_presets": "COVER_IMAGE_SIZE_PRESETS",
        "cover_image_size_keys": "COVER_IMAGE_SIZE_KEYS",
        "cover_image_model": "COVER_IMAGE_MODEL",
        "cover_image_server": "COVER_IMAGE_SERVER",
        "cover_image_style": "COVER_IMAGE_STYLE",
        "cover_image_count": "COVER_IMAGE_COUNT",
    },
}

_PARAM_CONSTANTS = {
    "step1_5_split_mode": "STEP1_5_SPLIT_MODE",
    "image_size": "IMAGE_SIZE",
    "video_size": "VIDEO_SIZE",
    "llm_model_step2": "LLM_MODEL_STEP2",
    "llm_server_step2": "LLM_SERVER_STEP2",
    "image_server": "IMAGE_SERVER",
    "image_model": "IMAGE_MODEL",
    "visual_mode": "VISUAL_MODE",
    "motion_style_preset": "MOTION_STYLE_PRESET",
    "motion_max_turns": "MOTION_MAX_TURNS",
    "motion_render_fps": "MOTION_RENDER_FPS",
    "motion_concurrency": "MOTION_CONCURRENCY",
    "llm_server_step4": "LLM_SERVER_STEP4",
    "llm_base_url_step4": "LLM_BASE_URL_STEP4_OVERRIDE",
    "llm_model_step4": "LLM_MODEL_STEP4",
    "voice": "VOICE",
    "resource_id": "RESOURCE_ID",
    "tts_model": "TTS_MODEL",
    # Named as the voice and assembly stages take them: jobs pass each stage only the parameters it names.
    "emotion": "TTS_EMOTION",
    "emotion_scale": "TTS_EMOTION_SCALE",
    "speech_rate": "TTS_SPEECH_RATE",
    "loudness_rate": "TTS_LOUDNESS_RATE",
    "trim_silence": "TRIM_SILENCE",
    "mute_cut_threshold": "MUTE_CUT_THRESHOLD",
    "mute_cut_min_silence_ms": "MUTE_CUT_MIN_SILENCE_MS",
    "mute_cut_remain_ms": "MUTE_CUT_REMAIN_MS",
    "image_style_preset": "IMAGE_STYLE_PRESET",
    "image_prompt_template": "IMAGE_PROMPT_TEMPLATE",
    "enable_subtitles": "ENABLE_SUBTITLES",
    "bgm_filename": "DEFAULT_BGM_FILENAME",
    "opening_quote": "OPENING_QUOTE",
    "cover_image_model": "COVER_IMAGE_MODEL",
    "cover_image_server": "COVER_IMAGE_SERVER",
    "cover_image_style": "COVER_IMAGE_STYLE",
    "cover_image_count": "COVER_IMAGE_COUNT",
}

_KNOWN_CONFIG_CONSTANTS = {
    constant for section in _YAML_SCHEMA.values() for constant in section.values()
}


def _coerce_yaml_value(constant_name: str, value: object) -> object:
    if constant_name in {"SUBTITLE_POSITION", "SUBTITLE_SHADOW_OFFSET", "SUBTITLE_BACKGROUND_COLOR"}:
        if isinstance(value, list):
            return tuple(value)
    if constant_name in {"IMAGE_SIZE", "VIDEO_SIZE"} and isinstance(value, str):
        return value.lower().replace("×", "x").replace("*", "x").replace(" ", "")
    return value


def _load_yaml_overrides(config_path: str | os.PathLike[str]) -> Dict[str, object]:
    path = Path(config_path)
    if not path.exists():
        raise FileNotFoundError(f"配置文件不存在: {path}")
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, Mapping):
        raise ValueError("YAML配置必须是对象")

    # Read existing project configs using the new motion option names.
    data = dict(data)
    if "hyperframes_opening" in data:
        data.setdefault("motion_opening", data.pop("hyperframes_opening"))
    if isinstance(data.get("step4"), Mapping):
        values = dict(data["step4"])
        for suffix in ("style_preset", "max_turns", "render_fps", "concurrency"):
            old = "hyperframes_" + suffix
            if old in values:
                values.setdefault("motion_" + suffix, values.pop(old))
        if values.get("visual_mode") == "hyperframes_agent":
            values["visual_mode"] = "motion_agent"
        data["step4"] = values
    overrides: Dict[str, object] = {}
    for section, values in data.items():
        if section == "VIDEO_CODEC":  # Older configs may still specify HEVC.
            continue
        if isinstance(section, str) and section.isupper():
            if section not in _KNOWN_CONFIG_CONSTANTS:
                raise ValueError(f"未知配置项: {section}")
            overrides[section] = _coerce_yaml_value(section, values)
            continue
        if section not in _YAML_SCHEMA:
            raise ValueError(f"未知配置分组: {section}")
        if not isinstance(values, Mapping):
            raise ValueError(f"配置分组 {section} 必须是对象")
        allowed = _YAML_SCHEMA[section]
        for key, value in values.items():
            if section == "step5" and key == "video_codec":
                continue
            if key not in allowed:
                raise ValueError(f"未知配置项: {section}.{key}")
            constant_name = allowed[key]
            overrides[constant_name] = _coerce_yaml_value(constant_name, value)
    return overrides


LLM_BASE_URL_STEP4_OVERRIDE = ""
_DEFAULT_CONFIG_PATH = Path(__file__).resolve().parents[1] / "config.example.yaml"
globals().update(_load_yaml_overrides(_DEFAULT_CONFIG_PATH))

# .env may override the TTS voice so personal voice IDs do not need to live in YAML.
VOICE = os.getenv("BYTEDANCE_TTS_VOICE_ID", str(globals().get("VOICE", ""))).strip() or globals().get("VOICE", "")
globals()["VOICE"] = VOICE


def _llm_base_url_for(server: str) -> str:
    return Config.LLM_SERVER_URLS.get((server or "").strip().lower(), "")


def _resolve_step4_llm_base_url(params: Mapping[str, object]) -> str:
    override = str(params.get("llm_base_url_step4") or "").strip()
    if override:
        return override
    return _llm_base_url_for(str(params.get("llm_server_step4") or ""))


def _base_generation_params() -> Dict[str, object]:
    values = globals()
    params = {key: values[constant] for key, constant in _PARAM_CONSTANTS.items()}
    params["llm_base_url_step2"] = config.LLM_BASE_URL_STEP2
    params["llm_base_url_step4"] = _resolve_step4_llm_base_url(params)
    params["output_dir"] = "output"
    return params


def _apply_param_overrides(params: Dict[str, object], overrides: Dict[str, object]) -> Dict[str, object]:
    constant_to_param = {constant: key for key, constant in _PARAM_CONSTANTS.items()}
    for constant, value in overrides.items():
        key = constant_to_param.get(constant)
        if key:
            params[key] = value
    params["llm_base_url_step2"] = _llm_base_url_for(str(params.get("llm_server_step2") or ""))
    if "LLM_BASE_URL_STEP4_OVERRIDE" not in overrides:
        params["llm_base_url_step4"] = ""
    params["llm_base_url_step4"] = _resolve_step4_llm_base_url(params)
    return params


def get_generation_params(config_path: Optional[str | os.PathLike[str]] = None) -> Dict[str, object]:
    """返回生成参数字典。"""
    params = _base_generation_params()
    if config_path:
        _apply_param_overrides(params, _load_yaml_overrides(config_path))
    if not params.get("trim_silence", True):
        # Settings turned pause trimming off: recordings keep the pauses the voice made.
        params["mute_cut_threshold"] = 0
    return params


class Config:
    """系统配置类：用户参数由模块常量注入，密钥与校验逻辑定义在类上。"""

    MIMO_API_KEY = os.getenv("MIMO_API_KEY")
    DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY")
    VOLCENGINE_API_KEY = os.getenv("VOLCENGINE_API_KEY") or os.getenv("SEEDREAM_API_KEY")
    SILICONFLOW_KEY = os.getenv("SILICONFLOW_KEY")
    GOOGLE_CLOUD_API_KEY = os.getenv("GOOGLE_CLOUD_API_KEY")
    GOOGLE_CLOUD_PROJECT = os.getenv("GOOGLE_CLOUD_PROJECT") or os.getenv("GOOGLE_PROJECT_ID")
    GOOGLE_CLOUD_LOCATION = os.getenv("GOOGLE_CLOUD_LOCATION", "global")
    BYTEDANCE_TTS_API_KEY = os.getenv("BYTEDANCE_TTS_API_KEY")

    ARK_BASE_URL = "https://ark.cn-beijing.volces.com/api/v3"
    DEFAULT_IMAGE_SIZE = "1664x928"
    DEFAULT_VOICE = VOICE
    DEFAULT_OUTPUT_DIR = "output"

    SUPPORTED_LLM_SERVERS = ["siliconflow", "mimo", "deepseek", "volcengine"]
    SUPPORTED_IMAGE_SERVERS = ["doubao", "google", "google_adc"]
    SUPPORTED_TTS_SERVERS = ["bytedance"]
    RECOMMENDED_MODELS = {
        "llm": {
            "siliconflow": [LLM_MODEL_STEP2],
        },
        "image": {
            "doubao": ["doubao-seedream-5-5-261028"],
            "google": [
                "gemini-nano-banana-3",
                "gemini-3.1-flash-image",
                "gemini-3-pro-image",
                "gemini-3.1-flash-lite-image",
                "gemini-nano-banana-2.1",
            ],
            "google_adc": [
                "gemini-nano-banana-3",
                "gemini-3.1-flash-image",
                "gemini-3-pro-image",
                "gemini-3.1-flash-lite-image",
                "gemini-nano-banana-2.1",
            ],
        },
        "voice": [
            "zh_female_vv_uranus_bigtts",
            "zh_male_yuanboxiaoshu_moon_bigtts",
            "zh_male_haoyuxiaoge_moon_bigtts",
            "zh_female_wenrouxiaoya_moon_bigtts",
            "zh_female_daimengchuanmei_moon_bigtts",
        ],
    }
    SEEDREAM_V5_MIN_PIXELS = 3686400
    # Seedream 5 rejects larger images ("image area must be at most 4624220 pixels"); larger sizes are requested smaller and scaled up.
    SEEDREAM_V5_MAX_PIXELS = 4624220
    SPEECH_SPEED_WPM = 250

    @classmethod
    def validate_image_size(cls, size: str, model: str) -> bool:
        """验证图像尺寸是否符合模型要求"""
        if not size:
            return False
        size = size.lower().replace("×", "x").replace("*", "x")
        if "x" not in size:
            return False
        try:
            width, height = map(int, size.split("x"))
        except ValueError:
            return False
        if "doubao" in model.lower():
            if "seedream-5-5" in model.lower():
                return height > 0 and width * height >= 1280 * 720 and 1 / 16 <= width / height <= 16
            if "seedream-5" in model.lower():
                return width * height >= cls.SEEDREAM_V5_MIN_PIXELS and width <= 4096 and height <= 4096
            if "seedream-4" in model.lower():
                return 1280 <= width <= 4096 and 720 <= height <= 4096
            if "seedream-3" in model.lower():
                return 512 <= width <= 2048 and 512 <= height <= 2048
        return True

    @classmethod
    def validate_model_provider_pair(cls, model_type: str, server: str, model: str) -> None:
        """严格校验模型与供应商组合，不允许自动推断。"""
        server = (server or "").strip().lower()
        model = (model or "").strip()
        lower_model = model.lower()

        if not server:
            raise ValueError(f"{model_type} 的供应商不能为空")
        if not model:
            raise ValueError(f"{model_type} 的模型不能为空")

        if model_type == "image":
            if server == "doubao":
                if "doubao" not in lower_model and "seedream" not in lower_model:
                    raise ValueError(f"图像模型 {model} 与供应商 {server} 不匹配")
                return
            if server in {"google", "google_adc"}:
                if "gemini" not in lower_model and "imagen" not in lower_model:
                    raise ValueError(f"图像模型 {model} 与供应商 {server} 不匹配")
                return
            raise ValueError(f"不支持的图像服务商: {server}，支持的服务商: {cls.SUPPORTED_IMAGE_SERVERS}")

        if model_type == "voice":
            if server not in cls.SUPPORTED_TTS_SERVERS:
                raise ValueError(f"不支持的TTS服务商: {server}，支持的服务商: {cls.SUPPORTED_TTS_SERVERS}")
            return

        raise ValueError(f"不支持的模型类型: {model_type}")

    @classmethod
    def validate_image_parameters(cls, image_server: str, image_model: str, image_size: str) -> None:
        if image_server not in cls.SUPPORTED_IMAGE_SERVERS:
            raise ValueError(f"不支持的图像服务商: {image_server}，支持的服务商: {cls.SUPPORTED_IMAGE_SERVERS}")
        cls.validate_model_provider_pair("image", image_server, image_model)
        if not cls.validate_image_size(image_size, image_model):
            raise ValueError(
                f"图像尺寸 {image_size} 不符合模型 {image_model} 的要求。\n"
                f"Doubao-5模型支持: 总像素不少于 {cls.SEEDREAM_V5_MIN_PIXELS}，宽高不超过 4096\n"
                f"Doubao-4模型支持: 1280x720 到 4096x4096 之间的任意尺寸\n"
                f"Doubao-3模型支持: 512x512 到 2048x2048 之间的任意尺寸"
            )

    # 统一管理 OpenAI SDK 格式的 Base URL 映射
    LLM_SERVER_URLS = {
        "siliconflow": "https://api.siliconflow.cn/v1",
        "mimo": "https://api.xiaomimimo.com/v1",
        "volcengine": "https://ark.cn-beijing.volces.com/api/v3",
        "deepseek": "https://api.deepseek.com/v1",
    }

    @property
    def LLM_BASE_URL_STEP2(self) -> str:
        """根据 LLM_SERVER_STEP2 自动匹配 base URL"""
        return self.LLM_SERVER_URLS.get((getattr(self, "LLM_SERVER_STEP2", "") or "").strip().lower(), "")

# 将用户配置区的模块常量挂到 Config，避免在类体内逐字段复制
for _name, _value in list(globals().items()):
    if _name.isupper() and not hasattr(Config, _name) and not isinstance(_value, type):
        setattr(Config, _name, _value)

config = Config()


def apply_yaml_config(config_path: str | os.PathLike[str]) -> Dict[str, object]:
    """加载 YAML 配置，并写入读取全局 config 的模块。"""
    overrides = _load_yaml_overrides(config_path)
    for name, value in overrides.items():
        globals()[name] = value
        setattr(Config, name, value)
        setattr(config, name, value)
    return overrides




