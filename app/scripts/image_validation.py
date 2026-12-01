"""Read-only decoding, independent of JPEG metadata order or fixed header offsets."""
from __future__ import annotations

import threading
import warnings
from pathlib import Path

from PIL import Image, ImageFile, UnidentifiedImageError

from image_zip import InputError, require

LEGACY_ERROR = '图片内容无法识别，请检查文件是否损坏'
_DECODE_LOCK = threading.RLock()
FORMAT_SUFFIXES = {'JPEG': {'.jpg', '.jpeg'}, 'PNG': {'.png'}, 'BMP': {'.bmp'}}
FORMATS = tuple(FORMAT_SUFFIXES)


def inspect_image(path):
    """Verify structure and decode all pixels without saving or modifying the input."""
    path = Path(path)
    result = {'supported': False, 'preview_error': None, 'image_format': None,
              'image_width': None, 'image_height': None}
    try:
        # Pillow's truncated-image flag is process-wide; never enable tolerant decoding.
        with _DECODE_LOCK:
            previous = ImageFile.LOAD_TRUNCATED_IMAGES
            try:
                ImageFile.LOAD_TRUNCATED_IMAGES = False
                with warnings.catch_warnings():
                    warnings.simplefilter('error', Image.DecompressionBombWarning)
                    with Image.open(path, formats=FORMATS) as image:
                        result.update(image_format=image.format, image_width=image.width, image_height=image.height)
                        suffixes = FORMAT_SUFFIXES.get(image.format)
                        if suffixes is None:
                            result['preview_error'] = f'图片实际格式不受支持：{image.format}'
                            return result
                        if path.suffix.lower() not in suffixes:
                            result['preview_error'] = f'文件扩展名与实际 {image.format} 图片格式不一致'
                            return result
                        image.verify()
                    with Image.open(path, formats=FORMATS) as image:
                        for frame in range(getattr(image, 'n_frames', 1)):
                            image.seek(frame)
                            image.load()
            finally:
                ImageFile.LOAD_TRUNCATED_IMAGES = previous
        result['supported'] = True
    except (Image.DecompressionBombError, Image.DecompressionBombWarning):
        result['preview_error'] = '图片像素尺寸过大，无法完成解码检查'
    except UnidentifiedImageError:
        result['preview_error'] = '图片内容无法识别，或实际格式不受支持'
    except (OSError, EOFError, ValueError, SyntaxError) as exc:
        result['preview_error'] = '图片无法读取或完整解码，可能损坏或内容不完整：' + str(exc)
    return result


def require_image(path):
    result = inspect_image(path)
    require(result['supported'], f"{result['preview_error']}：{Path(path).name}")
    return result
