"""Regenerate the phase 0 synthetic PNGs with Pillow."""

from pathlib import Path

from PIL import Image, ImageDraw

SIZE = (768, 576)
ROOT = Path(__file__).resolve().parent


def terrain() -> Image.Image:
    image = Image.new("RGB", SIZE, (87, 119, 85))
    draw = ImageDraw.Draw(image)
    draw.polygon([(0, 0), (235, 0), (344, 335), (0, 406)], fill=(124, 145, 91))
    draw.polygon([(0, 435), (768, 273), (768, 335), (0, 497)], fill=(75, 79, 77))
    draw.line([(0, 466), (768, 304)], fill=(174, 166, 142), width=2)
    draw.polygon([(476, 0), (768, 0), (768, 163), (568, 189)], fill=(64, 87, 104))
    return image


def target_a(image: Image.Image, x: int, y: int) -> None:
    draw = ImageDraw.Draw(image)
    draw.rectangle((x, y, x + 13, y + 9), fill=(198, 50, 40))
    draw.line((x + 2, y + 2, x + 11, y + 2), fill=(255, 223, 203), width=2)


def main() -> None:
    clear_negative = terrain()
    single_small_target = clear_negative.copy()
    target_a(single_small_target, 217, 408)

    multiple_targets = single_small_target.copy()
    draw = ImageDraw.Draw(multiple_targets)
    draw.rectangle((537, 350, 554, 362), fill=(36, 74, 189))
    draw.ellipse((637, 415, 652, 430), fill=(239, 171, 44))

    flat_tiny_target = Image.new("RGB", SIZE, (130, 130, 130))
    ImageDraw.Draw(flat_tiny_target).rectangle((202, 143, 210, 151), fill=(14, 14, 14))

    low_light_target = Image.new("RGB", SIZE, (7, 8, 12))
    draw = ImageDraw.Draw(low_light_target)
    draw.polygon([(0, 405), (768, 227), (768, 287), (0, 465)], fill=(11, 12, 14))
    draw.rectangle((198, 374, 209, 385), fill=(101, 78, 69))
    draw.line((200, 376, 207, 376), fill=(135, 117, 96), width=2)

    similar_a = clear_negative.copy()
    target_a(similar_a, 298, 391)
    similar_b = clear_negative.copy()
    target_a(similar_b, 300, 392)

    frames = {
        "single_small_target": single_small_target,
        "multiple_targets": multiple_targets,
        "clear_negative": clear_negative,
        "flat_tiny_target": flat_tiny_target,
        "pure_black": Image.new("RGB", SIZE, (0, 0, 0)),
        "pure_white": Image.new("RGB", SIZE, (255, 255, 255)),
        "solid_gray": Image.new("RGB", SIZE, (110, 110, 110)),
        "solid_blue": Image.new("RGB", SIZE, (22, 60, 185)),
        "low_light_target": low_light_target,
        "similar_a": similar_a,
        "similar_b": similar_b,
    }
    for frame_id, image in frames.items():
        image.save(ROOT / f"{frame_id}.png", optimize=True)


if __name__ == "__main__":
    main()
