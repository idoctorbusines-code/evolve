"""Обучение по фото: чтение ТЕКСТА с картинок (OCR).

Честно: настоящее «понимание» картинок требует зрительной модели (а она вела бы себя
как внешний ИИ — чего мы не хотим). Поэтому Evolve учится по фото так: читает текст
на изображении (страницы книг, скриншоты, таблички) через Tesseract OCR и запоминает
его как знание. Если Tesseract не установлен — честно сообщает об этом.

Установить OCR (локально, бесплатно):
    winget install UB-Mannheim.TesseractOCR
    pip install pytesseract pillow
"""
import io


def available():
    try:
        import pytesseract  # noqa: F401
        from PIL import Image  # noqa: F401
        pytesseract.get_tesseract_version()
        return True
    except Exception:
        return False


def read_text(image_bytes, lang="rus+eng"):
    """Возвращает распознанный текст, '' если текста нет, None если OCR недоступен."""
    try:
        import pytesseract
        from PIL import Image
    except Exception:
        return None
    try:
        img = Image.open(io.BytesIO(image_bytes))
        if img.mode not in ("RGB", "L"):
            img = img.convert("RGB")
        try:
            txt = pytesseract.image_to_string(img, lang=lang)
        except Exception:
            txt = pytesseract.image_to_string(img)  # если нет рус-данных — хотя бы eng
        return " ".join((txt or "").split())
    except Exception:
        return None
