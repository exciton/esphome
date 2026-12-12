from collections.abc import Callable
import importlib
import pkgutil
from typing import Any

from esphome import automation, pins, preferences
import esphome.codegen as cg
from esphome.components import display, spi
from esphome.components.const import CONF_HOLD_STATE
from esphome.components.display import CONF_SHOW_TEST_CARD, validate_rotation
from esphome.components.esp32.const import (
    VARIANT_ESP32,
    VARIANT_ESP32C3,
    VARIANT_ESP32C5,
    VARIANT_ESP32C6,
    VARIANT_ESP32H2,
    VARIANT_ESP32H21,
    VARIANT_ESP32P4,
    VARIANT_ESP32S2,
    VARIANT_ESP32S3,
    VARIANT_ESP32S31,
)
from esphome.components.mipi import (
    flatten_sequence,
    map_sequence,
    model_schema_extractor,
)
import esphome.config_validation as cv
from esphome.config_validation import update_interval
from esphome.const import (
    CONF_AUTO_CLEAR_ENABLED,
    CONF_BUSY_PIN,
    CONF_CS_PIN,
    CONF_DATA_RATE,
    CONF_DC_PIN,
    CONF_DIMENSIONS,
    CONF_ENABLE_PIN,
    CONF_FULL_UPDATE_EVERY,
    CONF_HEIGHT,
    CONF_ID,
    CONF_INIT_SEQUENCE,
    CONF_LAMBDA,
    CONF_MIRROR_X,
    CONF_MIRROR_Y,
    CONF_MODEL,
    CONF_OFFSET_HEIGHT,
    CONF_PAGES,
    CONF_RESET_DURATION,
    CONF_RESET_PIN,
    CONF_ROTATION,
    CONF_SWAP_XY,
    CONF_TRANSFORM,
    CONF_UPDATE_INTERVAL,
    CONF_WIDTH,
)
from esphome.core import CORE
from esphome.cpp_generator import RawExpression
from esphome.helpers import fnv1a_32bit_hash

from . import claim_rtc_store, models, register_sources

AUTO_LOAD = ["split_buffer"]
DEPENDENCIES = ["spi"]

CONF_INIT_SEQUENCE_ID = "init_sequence_id"
CONF_MINIMUM_UPDATE_INTERVAL = "minimum_update_interval"
CONF_PARTIAL_UPDATE_AFTER_DEEP_SLEEP = "partial_update_after_deep_sleep"
# The display stays powered through the deep sleep and keeps the image itself
PANEL = "panel"
# The image is kept in the ESP32's RTC memory, so the display may lose it, or its power, while asleep
CONF_RTC_MEMORY = "rtc_memory"

# One display per build can keep its image in RTC memory. Each variant's RTC memory is shared with
# the rest of the system, so the store leaves about 1 kB of each segment free. Where a variant has
# separate slow and fast segments the store spans both, so a frame too big for one segment (e.g. the
# 800x480 X4 Pro on an S3) still fits. Variants with a single LP memory put RTC_NOINIT and RTC_FAST
# data in the same place, so only the first segment is used. The original ESP32's fast segment can
# only be reached from the PRO CPU, and the loop runs on the APP CPU, so it is left out there.
IMAGE_STORE_SEGMENTS: dict[str, tuple[int, int]] = {
    VARIANT_ESP32: (7 * 1024, 0),
    VARIANT_ESP32S2: (7 * 1024, 7 * 1024),
    VARIANT_ESP32S3: (7 * 1024, 7 * 1024),
    VARIANT_ESP32C3: (7 * 1024, 0),
    VARIANT_ESP32C5: (15 * 1024, 0),
    VARIANT_ESP32C6: (15 * 1024, 0),
    VARIANT_ESP32H2: (3 * 1024, 0),
    VARIANT_ESP32H21: (3 * 1024, 0),
    VARIANT_ESP32P4: (28 * 1024, 0),
    VARIANT_ESP32S31: (28 * 1024, 0),
}

epaper_spi_ns = cg.esphome_ns.namespace("epaper_spi")
EPaperBase = epaper_spi_ns.class_(
    "EPaperBase", cg.PollingComponent, spi.SPIDevice, display.Display
)
Transform = epaper_spi_ns.enum("Transform")

automation.register_apply_action(
    "epaper_spi.full_update_next",
    automation.maybe_simple_id({cv.Required(CONF_ID): cv.use_id(EPaperBase)}),
    automation.ApplyCall("request_full_update()"),
)

automation.register_apply_condition(
    "epaper_spi.is_updating",
    automation.maybe_simple_id({cv.Required(CONF_ID): cv.use_id(EPaperBase)}),
    "is_updating()",
)

# Import all models dynamically from the models package
for module_info in pkgutil.iter_modules(models.__path__):
    importlib.import_module(f".models.{module_info.name}", package=__package__)

MODELS = models.EpaperModel.models


def dimension_schema(model: models.EpaperModel) -> cv.Schema:
    schema = {
        cv.Required(CONF_WIDTH): cv.int_,
        cv.Required(CONF_HEIGHT): cv.int_,
    }
    # Only models with an offset_height default use it, and the default must survive explicit dimensions
    if (offset_height := model.get_default(CONF_OFFSET_HEIGHT, None)) is not None:
        schema[cv.Optional(CONF_OFFSET_HEIGHT, default=offset_height)] = cv.positive_int
    return cv.Schema(schema)


TRANSFORM_OPTIONS = {CONF_MIRROR_X, CONF_MIRROR_Y, CONF_SWAP_XY}


def _full_update_every_validator(
    model: models.EpaperModel,
) -> Callable[[Any], int]:
    if model.get_default("partial_update"):
        return cv.int_range(1, 255)

    def validate(value: Any) -> int:
        value = cv.int_range(1, 255)(value)
        if value != 1:
            raise cv.Invalid(
                f"{model.name} does not support partial update; full_update_every must be 1"
            )
        return value

    return validate


def _sleep_resume_supported() -> bool:
    if CORE.is_esp8266:
        return True
    if not CORE.is_esp32:
        return False
    from esphome.components.esp32 import get_esp32_variant
    from esphome.components.esp32.const import VARIANT_ESP32C2, VARIANT_ESP32C61

    return get_esp32_variant() not in (VARIANT_ESP32C2, VARIANT_ESP32C61)


def _image_store_segments() -> tuple[int, int] | None:
    """The bytes the image store may use in the slow and fast RTC segments, or None without RTC memory."""
    if not CORE.is_esp32:
        return None
    from esphome.components.esp32 import get_esp32_variant

    return IMAGE_STORE_SEGMENTS.get(get_esp32_variant())


def _validate_image_store(value: Any) -> int:
    if (segments := _image_store_segments()) is None:
        raise cv.Invalid("Only supported on ESP32 variants with RTC memory")
    return cv.All(cv.validate_bytes, cv.int_range(min=1, max=sum(segments)))(value)


IMAGE_STORE_SCHEMA = cv.Schema({cv.Required(CONF_RTC_MEMORY): _validate_image_store})


def _partial_update_after_deep_sleep_validator(
    model: models.EpaperModel,
) -> Callable[[Any], Any]:
    def validate(value: Any) -> Any:
        # The rtc_memory form keeps the image on the ESP32; the panel form leaves it on a powered panel
        if isinstance(value, dict):
            if not model.get_default(models.KEEPS_IMAGE_IN_RTC):
                raise cv.Invalid(f"{model.name} does not support this option")
            return IMAGE_STORE_SCHEMA(value)
        if not model.get_default(models.RESUMES_AFTER_DEEP_SLEEP):
            raise cv.Invalid(f"{model.name} does not support this option")
        if not _sleep_resume_supported():
            raise cv.Invalid(
                "Only supported on ESP8266 and on ESP32 variants with RTC memory"
            )
        return cv.one_of(PANEL, lower=True)(value)

    return validate


def model_schema(config):
    model = MODELS[config[CONF_MODEL]]
    class_name = epaper_spi_ns.class_(model.class_name, EPaperBase)
    minimum_update_interval = update_interval(
        model.get_default(CONF_MINIMUM_UPDATE_INTERVAL, "1s")
    )
    cv_dimensions = cv.Optional if model.get_default(CONF_WIDTH) else cv.Required
    return display.FULL_DISPLAY_SCHEMA.extend(
        spi.spi_device_schema(
            cs_pin_required=False,
            default_mode="MODE0",
            default_data_rate=model.get_default(CONF_DATA_RATE, 10_000_000),
        )
    ).extend(
        {
            cv.Optional(CONF_ROTATION, default=0): validate_rotation,
            cv.Required(CONF_MODEL): cv.one_of(model.name, upper=True),
            cv.Optional(
                CONF_UPDATE_INTERVAL, default=cv.UNDEFINED
            ): cv.time_period_range(update_interval, min=minimum_update_interval),
            cv.Optional(CONF_TRANSFORM): cv.Schema(
                {
                    cv.Required(CONF_MIRROR_X): cv.boolean,
                    cv.Required(CONF_MIRROR_Y): cv.boolean,
                }
            ),
            cv.Optional(
                CONF_FULL_UPDATE_EVERY, default=1
            ): _full_update_every_validator(model),
            cv.Optional(
                CONF_PARTIAL_UPDATE_AFTER_DEEP_SLEEP
            ): _partial_update_after_deep_sleep_validator(model),
            model.option(CONF_BUSY_PIN): pins.gpio_input_pin_schema,
            model.option(CONF_CS_PIN): pins.gpio_output_pin_schema,
            model.option(CONF_DC_PIN, fallback=None): pins.gpio_output_pin_schema,
            model.option(CONF_RESET_PIN): pins.gpio_output_pin_schema,
            cv.GenerateID(): cv.declare_id(class_name),
            cv.GenerateID(CONF_INIT_SEQUENCE_ID): cv.declare_id(cg.uint8),
            cv_dimensions(CONF_DIMENSIONS): dimension_schema(model),
            **display.enable_pin_schema(model, config),
            model.option(CONF_INIT_SEQUENCE, cv.UNDEFINED): cv.ensure_list(
                map_sequence
            ),
            model.option(CONF_RESET_DURATION, cv.UNDEFINED): cv.time_period_range(
                cv.positive_time_period_milliseconds, max="500ms"
            ),
            **model.get_config_options(),
        }
    )


@model_schema_extractor(MODELS, model_schema)
def customise_schema(config):
    """
    Create a customised config schema for a specific model and validate the configuration.
    :param config: The configuration dictionary to validate
    :return: The validated configuration dictionary
    :raises cv.Invalid: If the configuration is invalid
    """
    config = cv.Schema(
        {
            cv.Required(CONF_MODEL): cv.one_of(*MODELS, upper=True, space="-"),
        },
        extra=cv.ALLOW_EXTRA,
    )(config)
    model = MODELS[config[CONF_MODEL]]
    model.check_requirements()
    config = model_schema(config)(config)
    config = model.validate_config(config)
    if (
        CONF_PARTIAL_UPDATE_AFTER_DEEP_SLEEP in config
        and config[CONF_FULL_UPDATE_EVERY] == 1
    ):
        raise cv.Invalid(
            "Only useful with partial updates; set full_update_every above 1",
            path=[CONF_PARTIAL_UPDATE_AFTER_DEEP_SLEEP],
        )
    if config.get(CONF_PARTIAL_UPDATE_AFTER_DEEP_SLEEP) == PANEL:
        if CORE.is_esp8266 and config.get(CONF_ENABLE_PIN):
            raise cv.Invalid(
                "The ESP8266 cannot hold the enable pins through deep sleep, so the panel would lose its image",
                path=[CONF_PARTIAL_UPDATE_AFTER_DEEP_SLEEP],
            )
        # The display keeps its image only while it stays powered through the deep sleep
        for pin in config.get(CONF_ENABLE_PIN, []):
            if CONF_HOLD_STATE in pin:
                pin[CONF_HOLD_STATE] = True
    # The image store is a single static array, so only one display per build can own it
    if (
        isinstance(config.get(CONF_PARTIAL_UPDATE_AFTER_DEEP_SLEEP), dict)
        and not claim_rtc_store()
    ):
        raise cv.Invalid(
            f"Only one display can keep its image in {CONF_RTC_MEMORY}",
            path=[CONF_PARTIAL_UPDATE_AFTER_DEEP_SLEEP],
        )
    width, height = model.get_dimensions(config)
    if width % (width_multiple := model.get_default("width_multiple", 1)):
        raise cv.Invalid(
            f"{model.name} requires a width that is a multiple of {width_multiple}",
            path=[CONF_DIMENSIONS],
        )
    display.add_metadata(
        config[CONF_ID],
        width,
        height,
        has_hardware_rotation=True,
        byte_order=cv.UNDEFINED,
        has_writer=config.get(CONF_AUTO_CLEAR_ENABLED) is True
        or config.get(CONF_PAGES) is not None
        or config.get(CONF_LAMBDA) is not None
        or config.get(CONF_SHOW_TEST_CARD) is True,
        rotation=config.get(CONF_ROTATION, 0),
        draw_rounding=0,
    )
    return config


CONFIG_SCHEMA = customise_schema


def _final_validate(config) -> None:
    spi.final_validate_device_schema(
        "epaper_spi", require_miso=False, require_mosi=True
    )(config)

    if CONF_LAMBDA not in config and CONF_PAGES not in config:
        if display.has_external_writer(config[CONF_ID]):
            if CONF_UPDATE_INTERVAL not in config:
                config[CONF_UPDATE_INTERVAL] = update_interval("never")
        else:
            config[CONF_SHOW_TEST_CARD] = True
            config[CONF_UPDATE_INTERVAL] = update_interval("1min")
    elif CONF_UPDATE_INTERVAL not in config:
        config[CONF_UPDATE_INTERVAL] = update_interval("1min")


FINAL_VALIDATE_SCHEMA = _final_validate


async def to_code(config):
    model = MODELS[config[CONF_MODEL]]
    register_sources(model.source_files)

    init_sequence = config.get(CONF_INIT_SEQUENCE)
    if init_sequence is None:
        init_sequence = model.get_init_sequence(config)
    init_sequence = flatten_sequence(init_sequence)
    init_sequence_length = len(init_sequence)
    init_sequence_id = cg.static_const_array(
        config[CONF_INIT_SEQUENCE_ID], init_sequence
    )
    width, height = model.get_dimensions(config)
    var = cg.new_Pvariable(
        config[CONF_ID],
        model.name,
        width,
        height,
        init_sequence_id,
        init_sequence_length,
        *model.get_constructor_args(config),
    )

    await display.register_display(var, config)
    config = await model.to_code(var, config)
    await spi.register_spi_device(var, config, write_only=True)

    await cg.add_pin(var.set_dc_pin, config[CONF_DC_PIN])

    await display.add_writer(var, config)
    await cg.add_pin(var.set_reset_pin, config.get(CONF_RESET_PIN))
    await cg.add_pin(var.set_busy_pin, config.get(CONF_BUSY_PIN))
    if enable_pin := config.get(CONF_ENABLE_PIN):
        enable = [await cg.gpio_pin_expression(pin) for pin in enable_pin]
        cg.add(var.set_enable_pins(enable))
    cg.add(var.set_full_update_every(config[CONF_FULL_UPDATE_EVERY]))
    if CONF_PARTIAL_UPDATE_AFTER_DEEP_SLEEP in config:
        # A few bytes in RTC memory let the first update after a deep sleep wake be partial
        preferences.request_rtc_storage()
        cg.add(var.set_sleep_state_hash(fnv1a_32bit_hash(str(config[CONF_ID]))))
        if isinstance(mode := config[CONF_PARTIAL_UPDATE_AFTER_DEEP_SLEEP], dict):
            # The whole image is kept in RTC memory, so the panel may lose it, or its power, while asleep.
            # The slow segment is filled first; only a larger image spills into the fast one.
            total = mode[CONF_RTC_MEMORY]
            slow = min(total, _image_store_segments()[0])
            cg.add_define("EPAPER_SPI_IMAGE_STORE_SLOW", slow)
            cg.add_define("EPAPER_SPI_IMAGE_STORE_FAST", total - slow)
            cg.add_define("EPAPER_SPI_IMAGE_STORE_SIZE", total)
            cg.add(var.set_image_in_rtc_memory(True))
    cg.add_optional(var.set_reset_duration, config.get(CONF_RESET_DURATION))
    if transform := config.get(CONF_TRANSFORM):
        transform[CONF_SWAP_XY] = False
    else:
        transform = {x: model.get_default(x, False) for x in TRANSFORM_OPTIONS}
    transform_str = "|".join(
        {
            str(getattr(Transform, x.upper()))
            for x in TRANSFORM_OPTIONS
            if transform.get(x)
        }
    )
    if transform_str:
        cg.add(var.set_transform(RawExpression(transform_str)))
