"""Validate Telegram profile updates received from the owner panel."""
from io import BytesIO

from PIL import Image, ImageOps, UnidentifiedImageError


MAX_AVATAR_BYTES = 5 * 1024 * 1024


def profile_fields(data):
    first = data.get("first_name")
    last = data.get("last_name")
    if not isinstance(first, str) or not isinstance(last, str):
        raise ValueError("Укажи имя и фамилию текстом.")
    first, last = first.strip(), last.strip()
    if not first or len(first) > 64 or len(last) > 64:
        raise ValueError("Имя обязательно. Имя и фамилия могут содержать до 64 символов каждое.")
    about = data.get("about")
    if about is not None:
        if not isinstance(about, str) or len(about.strip()) > 255:
            raise ValueError("Описание может содержать до 255 символов. Лимит Telegram для аккаунта может быть ниже.")
        about = about.strip()
    return first, last, about


def avatar_jpeg(data):
    try:
        with Image.open(BytesIO(data), formats=("JPEG", "PNG", "WEBP")) as image:
            if image.width * image.height > 24_000_000:
                raise ValueError("Уменьши разрешение изображения до 24 мегапикселей.")
            image = ImageOps.fit(ImageOps.exif_transpose(image).convert("RGB"), (640, 640))
            result = BytesIO()
            image.save(result, format="JPEG", quality=90, optimize=True)
            return result.getvalue()
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, SyntaxError):
        raise ValueError("Выбери исправное изображение JPEG, PNG или WebP.") from None
